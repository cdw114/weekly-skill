"""Normalize reviewed content without changing the archived source evidence."""
import re
import unicodedata
from decimal import Decimal

def meaningful_heading(text, number=None):
    words = re.findall(r"[A-Za-z]{4,}", text)
    prose = [w for w in words if w.lower() not in {"sqrt", "frac", "tanh", "mathrm", "left", "right"}]
    if prose or re.search(r"[一-龥]{2}", text):
        return True
    return bool(number and re.fullmatch(r"[A-Za-z0-9]+(?:[\s-]+[A-Za-z0-9]+)*", text.strip())
                and re.search(r"\b(?:[A-Z]{2,}[0-9]*|[A-Z][a-z]{2})\b", text))

def canonicalize(result):
    body = result.get("result") or {}
    for e in body.get("equations", []):
        if e.get("status") == "verified" and str(e.get("latex") or "").strip():
            e.setdefault("source_text", e.get("text", ""))
            e["text"] = e["latex"].strip()
            e["requires_verification"] = False
    removed = []
    def clean(nodes):
        out = []
        for node in nodes:
            children = clean(node.get("children", []))
            if not meaningful_heading(node.get("title", ""), node.get("number")):
                removed.append(node.get("id"))
                out.extend(children)
            else:
                node["children"] = children
                out.append(node)
        return out
    if isinstance(body.get("sections"), list):
        body["sections"] = clean(body["sections"])
    if removed:
        result.setdefault("changes", []).append({"what":"Removed non-prose heading fragments",
                                                "source_blocks":removed,"why":"No heading words"})
    return removed

def normal(text):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(text))).strip()

def equation_condition_issues(equation, blocks):
    """Compare reviewer-declared source and editable condition fragments."""
    checks = equation.get("condition_checks", [])
    anchor = equation.get("id")
    if not isinstance(checks, list):
        yield "Equation condition_checks must be a list.", anchor
        return
    def normalize_fragment(text):
        return " ".join(unicodedata.normalize("NFC", text).split())

    editable = normalize_fragment(str(equation.get("latex") or equation.get("text") or ""))
    for check in checks:
        fields = ("source_block", "source_quote", "editable_fragment")
        if not isinstance(check, dict) or any(not isinstance(check.get(field), str) or
                                              not check[field].strip() for field in fields):
            yield "Equation condition check needs source_block, source_quote and editable_fragment.", anchor
            continue
        source_id = check["source_block"]
        source = blocks.get(source_id)
        if not source or normalize_fragment(check["source_quote"]) not in normalize_fragment(str(source.get("text") or "")):
            yield "Equation condition quote must occur in its source block.", source_id if source else anchor
        elif normalize_fragment(check["editable_fragment"]) not in editable:
            yield f"Editable equation is missing the declared condition fragment {check['editable_fragment']!r}.", source_id


def numbers(text):
    # Keep scientific powers as paired tokens: 10^9 and 10^10 must differ.
    text = str(text).translate(str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789"))
    return set(re.findall(r"\d+\s*\^\s*\{?[-+]?\d+\}?|\d+(?:[.·]\d+)?", text))

def percentage_difference(check, blocks):
    """Verify a derived percentage-point difference against both source measurements."""
    calc = check.get("calculation")
    if not isinstance(calc, dict) or calc.get("operation") != "difference":
        return False
    operands = calc.get("operands")
    if not isinstance(operands, list) or len(operands) != 2:
        return False
    number = r"[+-]?\d+(?:\.\d+)?"
    result = re.fullmatch(rf"({number})\s*(?:percentage points?|个百分点)", str(calc.get("result", "")), re.I)
    if not result or result[1] not in numbers(check.get("statement", "")):
        return False
    allowed = {result[1]}
    values = []
    for operand in operands:
        if not isinstance(operand, dict):
            return False
        value = re.fullmatch(rf"({number})\s*%", str(operand.get("value", "")))
        quote = normal(operand.get("quote", ""))
        anchor = operand.get("source_block")
        if not value or not quote or not isinstance(anchor, str) or anchor not in check.get("source_blocks", []):
            return False
        if quote not in normal(blocks.get(anchor, {}).get("text", "")) or not re.search(
                rf"(?<![\d.+−-]){re.escape(value[1])}\s*%", quote):
            return False
        allowed.add(value[1])
        values.append(Decimal(value[1]))
    return values[0] - values[1] == Decimal(result[1]) and numbers(check["statement"]) <= allowed


def length_conversion(check, blocks):
    """Bind a metric length and its units to the quoted measurement, then recompute."""
    calc = check.get("calculation")
    if not isinstance(calc, dict) or calc.get("operation") != "unit_conversion":
        return False
    units = {"m": ("1", r"m|met(?:er|re)s?|米"),
             "cm": ("0.01", r"cm|centimet(?:er|re)s?|厘米"),
             "mm": ("0.001", r"mm|millimet(?:er|re)s?|毫米"),
             "μm": ("0.000001", r"μm|um|micromet(?:er|re)s?|微米"),
             "nm": ("0.000000001", r"nm|nanomet(?:er|re)s?|纳米")}
    src = normal(calc.get("from_unit", "")).replace("um", "μm")
    dst = normal(calc.get("to_unit", "")).replace("um", "μm")
    operands = calc.get("operands")
    if src not in units or dst not in units or not isinstance(operands, list) or len(operands) != 1:
        return False
    op = operands[0]
    if not isinstance(op, dict) or not isinstance(op.get("source_block"), str):
        return False
    anchor = op["source_block"]
    quote = normal(op.get("quote", ""))
    if not quote or anchor not in check["source_blocks"] or quote not in normal(blocks.get(anchor, {}).get("text", "")):
        return False
    value, result = str(op.get("value", "")), str(calc.get("result", ""))
    if not all(re.fullmatch(r"\d+(?:\.\d+)?", number) for number in (value, result)):
        return False
    scale = Decimal(units[src][0]) / Decimal(units[dst][0])
    statement = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", normal(check["statement"]))
    def measurement(text, number, unit):
        return re.search(rf"(?<![\d.+−-]){re.escape(number)}\s*(?:{units[unit][1]})(?![a-zA-Z])", text)
    allowed = {Decimal(value), Decimal(result), scale}
    return (Decimal(value) * scale == Decimal(result) and bool(measurement(quote, value, src))
            and bool(measurement(statement, result, dst))
            and all(re.fullmatch(r"\d+(?:\.\d+)?", n) and Decimal(n) in allowed for n in numbers(statement)))


def numeric_errors(result):
    body = result.get("result") or {}
    blocks = {b["id"]:b for b in result.get("evidence",{}).get("block_index",[]) if "id" in b}
    errors = []
    for q in body.get("questions", []):
        if q.get("status") != "verified":
            continue
        checks = q.get("numeric_checks", [])
        if re.search(r"\d", str(q.get("answer", ""))) and not checks:
            errors.append("Numeric answer needs numeric_checks with its source quote or inspected crop.")
        for fact in checks:
            statement = str(fact.get("statement", ""))
            ids = fact.get("source_blocks", [])
            quote = str(fact.get("source_quote", ""))
            if not statement or normal(statement) not in normal(q.get("answer", "")):
                errors.append("numeric_checks.statement is absent from the answer.")
            if not ids or any(i not in blocks for i in ids):
                errors.append("numeric_checks needs existing source_blocks.")
                continue
            source = " ".join(blocks[i].get("text","") for i in ids)
            if fact.get("source_crop"):
                if not fact.get("observed") or not fact.get("review_note"):
                    errors.append("Image-based numeric check needs observed and review_note.")
            elif not quote or normal(quote) not in normal(source):
                errors.append("numeric_checks.source_quote must occur in the selected source blocks.")
            elif fact.get("calculation"):
                if not (percentage_difference(fact, blocks) or length_conversion(fact, blocks)):
                    errors.append("Derived measurement disagrees with its source operands, units or result.")
            elif not numbers(statement) <= numbers(quote):
                errors.append("Numeric check disagrees with quoted numbers or scientific powers.")
    return errors

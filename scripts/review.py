"""Normalize reviewed content without changing the archived source evidence."""
import re
import unicodedata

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

def numbers(text):
    # Keep scientific powers as paired tokens: 10^9 and 10^10 must differ.
    text = str(text).translate(str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789"))
    return set(re.findall(r"\d+\s*\^\s*\{?[-+]?\d+\}?|\d+(?:[.·]\d+)?", text))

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
            elif not numbers(statement) <= numbers(quote):
                errors.append("Numeric check disagrees with quoted numbers or scientific powers.")
    return errors

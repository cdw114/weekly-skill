"""Project parser results into the case contract and check the final deliverables."""
from __future__ import annotations

import json
import math
import re
import unicodedata
from pathlib import Path

from review import equation_condition_issues
from quote_source import OriginalText, opaque_difference


BASE_FIELDS = {"case_id", "status", "result", "evidence", "uncertainty"}
ANSWER_ALIASES = ("answers", "qa")
_METADATA = {"$schema", "$id", "$defs", "definitions", "type", "properties", "required",
             "fields", "description", "title", "additionalProperties", "artifacts"}
_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float),
          "boolean": bool, "null": type(None)}
_FILE_TYPES = {"file", "path", "file-path", "filepath", "artifact"}
_TARGET_RE = re.compile(r"(\btables?\b|\bfig(?:ure)?s?\b\.?|表|图)\s*(S?\d+(?:\.\d+)?[a-z]?)(?![\da-z])", re.I)


def numbered_targets(text):
    return {(("tables" if kind.casefold().startswith("tab") or kind == "表" else "figures"), number.casefold())
            for kind, number in _TARGET_RE.findall(text)}


def _spec(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        name = value.lower()
        if name in _TYPES or name in _FILE_TYPES:
            return {"type": name}
        return {"description": value}
    return {}


def field_specs(case):
    """Accept a name list, field descriptors, or an object schema."""
    contract = case.get("output_contract")
    specs = {name: {} for name in sorted(BASE_FIELDS)}
    if isinstance(contract, list):
        entries = contract
    elif isinstance(contract, dict):
        for name, schema in contract.items():
            if name not in _METADATA:
                specs[name] = _spec(schema)
        fields = contract.get("fields", [])
        properties = contract.get("properties")
        if isinstance(properties, dict):
            required = contract.get("required")
            for name, spec in properties.items():
                if name in BASE_FIELDS or not isinstance(required, list) or name in required:
                    specs[name] = _spec(spec)
        if isinstance(fields, dict):
            specs.update((name, _spec(schema)) for name, schema in fields.items())
        entries = list(fields) if isinstance(fields, list) else []
        required = contract.get("required", [])
        if isinstance(required, list):
            entries += required
    else:
        entries = []
    for entry in entries:
        if isinstance(entry, str):
            specs.setdefault(entry, {})
        elif isinstance(entry, dict):
            name = entry.get("name")
            if isinstance(name, str) and entry.get("required", True):
                specs[name] = {**specs.get(name, {}), **entry}
    return specs


def _is_file(spec):
    return any(isinstance(spec.get(key), str) and spec[key] in _FILE_TYPES for key in ("type", "format"))


def _matches_type(value, name):
    if name in _FILE_TYPES:
        return isinstance(value, str)
    if name in ("integer", "number") and isinstance(value, bool):
        return False
    return name not in _TYPES or isinstance(value, _TYPES[name])


def _field_errors(value, spec, field, out_dir):
    errors = []
    types = spec.get("type")
    if isinstance(types, str):
        types = [types]
    if isinstance(types, list) and types and not any(_matches_type(value, t) for t in types if isinstance(t, str)):
        return [f"{field}: expected {' or '.join(map(str, types))}"]
    if isinstance(spec.get("enum"), list) and value not in spec["enum"]:
        errors.append(f"{field}: value outside the permitted choices")
    if "const" in spec and value != spec["const"]:
        errors.append(f"{field}: value differs from the required constant")
    if _is_file(spec) and value is not None:
        if not isinstance(value, str) or not _artifact_exists(value, out_dir):
            errors.append(f"{field}: expected an existing file under the output directory")
    if isinstance(value, dict):
        fields = spec.get("properties", {})
        required = spec.get("required", [])
        if isinstance(required, list):
            errors.extend(f"{field}.{key}: missing" for key in required if isinstance(key, str) and key not in value)
        if isinstance(fields, dict):
            for key, sub in fields.items():
                if key in value:
                    errors.extend(_field_errors(value[key], _spec(sub), f"{field}.{key}", out_dir))
    if isinstance(value, list) and isinstance(spec.get("items"), dict):
        for i, item in enumerate(value):
            errors.extend(_field_errors(item, spec["items"], f"{field}[{i}]", out_dir))
    if isinstance(value, (str, list)):
        unit = "Length" if isinstance(value, str) else "Items"
        for key, violates in ((f"min{unit}", lambda n: len(value) < n), (f"max{unit}", lambda n: len(value) > n)):
            if isinstance(spec.get(key), int) and violates(spec[key]):
                errors.append(f"{field}: violates {key}={spec[key]}")
    return errors


def _artifact_exists(value, out_dir, directory=False):
    try:
        root = Path(out_dir).resolve()
        path = (root / value).resolve()
        return path != root and path.is_relative_to(root) and (path.is_dir() if directory else path.is_file())
    except (OSError, ValueError, RuntimeError):
        return False


def _artifact_object(path, out_dir, errors):
    try:
        with (Path(out_dir)/path).open(encoding="utf-8-sig") as handle:
            value = json.load(handle)
    except (ValueError, OSError):
        value = None
    if not isinstance(value, dict):
        errors.append(f"{path}: expected a readable JSON object")
        return {}
    return value


def _table_file_errors(tables, out_dir, expected_hash):
    if not isinstance(tables, list):
        return []
    errors = []
    used = set()
    for table in tables:
        files = table.get("files") if isinstance(table, dict) else None
        if not files:
            continue
        name = f"Table {table.get('id', '?')}"
        if not isinstance(files, dict):
            errors.append(f"{name}: files must be an object")
            continue
        for kind in ("json", "markdown", "html"):
            path = files.get(kind)
            if not isinstance(path, str) or not _artifact_exists(path, out_dir):
                errors.append(f"{name}: missing {kind} export ({path!r})")
                continue
            resolved = (Path(out_dir)/path).resolve()
            if resolved in used:
                errors.append(f"{name}: export path is shared ({path!r})")
            used.add(resolved)
            if kind == "json":
                data = _artifact_object(path, out_dir, errors)
                fields = (("id", "id"), ("page", "page"), ("rows", "row_count"), ("cols", "col_count"))
                if data and any(key in table and table[key] != data.get(source) for key, source in fields):
                    errors.append(f"{name}: {path!r} describes a different table or grid size")
                if data and expected_hash and data.get("input_sha256") != expected_hash:
                    errors.append(f"{name}: {path!r} has a different input PDF checksum")
    return errors


def contract_errors(case, result, out_dir):
    errors = []
    specs = field_specs(case)
    for name, spec in specs.items():
        if name not in result:
            errors.append(f"{name}: missing")
        elif result[name] is None and "type" not in spec and name not in BASE_FIELDS:
            errors.append(f"{name}: unresolved")
        else:
            errors.extend(_field_errors(result[name], spec, name, out_dir))
    contract = case.get("output_contract")
    if isinstance(contract, dict) and isinstance(contract.get("properties"), dict):
        for name, spec in contract["properties"].items():
            if name in result and name not in specs:
                errors.extend(_field_errors(result[name], _spec(spec), name, out_dir))
    if isinstance(contract, dict) and isinstance(contract.get("artifacts"), list):
        for item in contract["artifacts"]:
            path = item.get("path") if isinstance(item, dict) and item.get("required", True) else item
            if isinstance(path, str) and not _artifact_exists(path, out_dir):
                errors.append(f"artifact {path!r}: missing or outside the output directory")
    return errors


def content_review(case, result):
    """Check structural consistency and surface source-backed items requiring review."""
    body = result.get("result")
    if not isinstance(body, dict):
        return []
    evidence = result.get("evidence", {})
    pages = evidence.get("pages", []) if isinstance(evidence, dict) else []
    blocks = {b["id"]: b for b in evidence.get("block_index", []) if isinstance(b, dict)
              and isinstance(b.get("id"), str)} if isinstance(evidence, dict) else {}
    doc = body.get("document")
    doc = doc if isinstance(doc, dict) else {}
    specs = field_specs(case)
    review = []

    def flag(field, message, anchor=None, page=None):
        anchor = anchor if isinstance(anchor, str) else None
        review.append({"field": field, "message": message, "block": anchor,
                       "page": blocks.get(anchor, {}).get("page") if anchor in blocks else page})

    def required(path):
        spec = specs.get(path[0])
        for name in path[1:]:
            if not isinstance(spec, dict) or not isinstance(spec.get("required"), list) or name not in spec["required"]:
                return False
            properties = spec.get("properties")
            spec = _spec(properties.get(name, {})) if isinstance(properties, dict) else {}
        if spec is None:
            return False
        types = spec.get("type")
        return types != "null" and not (isinstance(types, list) and "null" in types)

    first_page = any(p.get("page") == 1 for p in pages if isinstance(p, dict))
    for field, kind in (("title", "title"), ("authors", "authors"), ("abstract", "abstract")):
        anchor = next((key for key, b in blocks.items() if b.get("type") in (kind, f"{kind}_label")), None)
        explicit = any(required(path) for path in ((field,), ("result", "document", field),
                                                   ("document", field), ("metadata", field)))
        value = doc.get(field, result.get(field))
        if not str(value or "").strip() and (explicit or anchor or (field == "title" and first_page and doc.get("abstract"))):
            flag(f"document.{field}", f"Missing {field}; verify the source or document why it is unavailable.",
                 anchor, 1 if first_page else None)
    if re.match(r"^\s*(?:ar\s*xiv\s*:|doi\s*:|https?://|www\.)", str(doc.get("title") or ""), re.I):
        anchor = next((key for key, b in blocks.items() if b.get("type") == "title"), None)
        flag("document.title", "Title resembles a publication identifier; check the first page.", anchor, 1)

    refs = body.get("references")
    if isinstance(refs, list) and (refs or doc.get("reference_count") is not None):
        if doc.get("reference_count") != len(refs):
            flag("document.reference_count", "Reference count differs from the reference list.")
        for ref in refs:
            if isinstance(ref, dict) and re.fullmatch(r"\s*(?:references|bibliography|literature cited|参考文献)[:：.]?\s*",
                                                      str(ref.get("text", "")), re.I):
                flag("references", "Bibliography heading is listed as an entry.", ref.get("id"), ref.get("page"))

    seen = set()
    numbers = set()

    def visit(nodes, parent=None):
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, dict):
                continue
            anchor = node.get("id") or node.get("block_id")
            level = node.get("level")
            number = node.get("number")
            if isinstance(anchor, str):
                if anchor in seen:
                    flag("sections", "A heading appears more than once in the outline.", anchor, node.get("page"))
                seen.add(anchor)
            if isinstance(number, str):
                numbers.add(number)
            if parent and type(level) is int and type(parent.get("level")) is int and level <= parent["level"]:
                flag("sections", "A child heading has the same or higher rank than its parent.", anchor, node.get("page"))
            if isinstance(number, str) and re.fullmatch(r"\d+(?:\.\d+)+", number):
                prefix = number.rsplit(".", 1)[0]
                if parent is None or parent.get("number") != prefix:
                    flag("sections", f"Check the parent of section {number} (expected {prefix}).", anchor, node.get("page"))
            visit(node.get("children"), node)

    visit(body.get("sections"))
    for anchor, block in blocks.items():
        text = str(block.get("text") or "").strip()
        match = re.fullmatch(r"(\d{1,2}(?:\.\d{1,2})+)\.?\s+([^.!?。！？]{3,85})", text)
        if (match and match[2].isupper() and match[1].rsplit(".", 1)[0] in numbers
                and match[1] not in numbers and block.get("type") in ("paragraph", "heading", "small_text")):
            flag("sections", f"Possible heading {match[1]} is missing from the outline.", anchor)

    figures = body.get("figures", [])
    if isinstance(figures, list):
        regions = [(f.get("page"), f["figure_region"]) for f in figures
                   if isinstance(f, dict) and _valid_box(f.get("figure_region"))]
        for field in ("tables", "footnotes"):
            items = body.get(field, [])
            for item in items if isinstance(items, list) else ():
                if not isinstance(item, dict) or not _valid_box(item.get("bbox")):
                    continue
                a, b, c, d = item["bbox"]
                if any(page == item.get("page") and
                       max(0, min(c, x1) - max(a, x0)) * max(0, min(d, y1) - max(b, y0)) > 0.65 * (c-a) * (d-b)
                       for page, (x0, y0, x1, y1) in regions):
                    flag(field, f"{field[:-1].capitalize()} overlaps a figure; check its classification.", item.get("id"), item.get("page"))

    tables = body.get("tables")
    mapped_captions = {t["caption_block"] for t in tables if isinstance(t, dict)
                       and isinstance(t.get("caption_block"), str)} if isinstance(tables, list) else set()
    uncertainty = result.get("uncertainty")
    unmatched = uncertainty.get("unresolved_table_captions", ()) if isinstance(uncertainty, dict) else ()
    for anchor in unmatched if isinstance(unmatched, list) else ():
        if isinstance(anchor, str) and anchor not in mapped_captions:
            flag("tables", "Table caption has no verified grid; inspect the original page.", anchor)
    text = " ".join(q.get("question", "") for q in body.get("questions", []) if isinstance(q, dict))
    requested = set(str(x) for x in case.get("required_equations", []))
    if re.search(r"equations?|公式|式\s*\(", text, re.I):
        requested.update(re.findall(r"\((\d+\.\d+)\)", text))
        for a, b, c, d in re.findall(r"\((\d+)\.(\d+)\)\s*[-–—]\s*\((\d+)\.(\d+)\)", text):
            if a == c and int(b) <= int(d) <= int(b) + 30:
                requested.update(f"{a}.{i}" for i in range(int(b), int(d)+1))
    equations = {str(e.get("tag")): e for e in body.get("equations", []) if isinstance(e, dict)}
    for equation in body.get("equations", []):
        if isinstance(equation, dict) and "condition_checks" in equation:
            for message, anchor in equation_condition_issues(equation, blocks):
                flag("equations", message, anchor, equation.get("page"))
    for number in sorted(requested):
        eq = equations.get(number)
        if not eq:
            flag("equations", f"Requested equation {number} is missing from the formula index.")
        elif eq.get("requires_verification") and eq.get("status") != "verified":
            flag("equations", f"Verify equation {number} against its source crop, then set status to verified.",
                 eq.get("id"), eq.get("page"))
    for kind in ("figures", "tables"):
        indexed = {str(item.get("number")): item for item in body.get(kind, []) if isinstance(item, dict)}
        for number in case.get("required_"+kind, []):
            item = indexed.get(str(number))
            if item is None:
                flag(kind, f"Requested {kind[:-1]} {number} is missing.")
            elif kind == "figures" and not _valid_box(item.get("figure_region")):
                flag(kind, f"Locate the image region for figure {number}.", item.get("id"), item.get("page"))
    return review


def project_case_fields(case, result, parsed, out_dir, *, refresh=False):
    """Expose supported fields using real parser data. Flag fields that require Agent work."""
    specs = field_specs(case)
    body = result.get("result") or {}
    doc = body.get("document") or {}
    sections = body.get("sections", [])
    refs = body.get("references", [])
    qa = body.get("questions", [])
    notes = result["uncertainty"]
    aliases = {
        **doc,
        "reading_order": body.get("reading_order", []),
        "outline": sections, "sections": sections, "structure": sections,
        "metadata": doc, "document": doc, "tables": body.get("tables", []),
        "figures": body.get("figures", []), "equations": body.get("equations", []),
        "footnotes": body.get("footnotes", []), "citations": refs, "references": refs,
        "answers": qa, "qa": qa, "pages": result.get("evidence", {}).get("pages", []),
        "blocks": parsed.get("blocks", []),
    }
    markdown = Path(out_dir)/"document.md"
    if markdown.is_file() and body and any(name in specs and not _is_file(specs[name]) for name in ("markdown", "content_markdown")):
        content = markdown.read_text(encoding="utf-8")
        aliases.update(markdown=content, content_markdown=content)
    known_files = {"document": "document.json", "markdown": "document.md", "content_markdown": "document.md"}
    projected = notes.setdefault("projected_structure_fields", []) if body else []
    for name, spec in specs.items():
        if not body or (name in result and not (refresh and name in projected)):
            continue
        value = known_files.get(name) if _is_file(spec) else aliases.get(name)
        if value is not None and not _field_errors(value, spec, name, out_dir):
            result[name] = value
            if name in ANSWER_ALIASES and value is qa and name not in notes.get("projected_answer_fields", []):
                notes.setdefault("projected_answer_fields", []).append(name)
            if name in aliases and name not in ("answers", "qa", "blocks", "pages", "markdown", "content_markdown") and not _is_file(spec):
                if name not in projected:
                    projected.append(name)
        elif refresh and name in projected:
            result.pop(name, None)
    issues = contract_errors(case, result, out_dir)
    notes["contract_errors"] = issues
    if issues:
        result["status"]["notes"].append("Output contract needs completion: " + "; ".join(issues))
        if result["status"]["state"] == "success":
            result["status"]["state"] = "partial"
            result["status"]["reason"] = "output contract requires review"
    return result


def unfinished_questions(questions):
    return [q for q in questions if isinstance(q, dict) and (
        q.get("requires_verification") or q.get("status") not in ("found", "verified", "not_found")
    )]


def _valid_box(box):
    return (isinstance(box, list) and len(box) == 4
            and all(type(v) in (int, float) and math.isfinite(v) for v in box)
            and box[0] < box[2] and box[1] < box[3])


def _selected_sources(question, anchors):
    extra = question.get("supporting_blocks", [])
    if not isinstance(extra, list):
        return []
    ids = [question.get("answer_block"), *extra]
    if not all(isinstance(i, str) and i in anchors for i in ids):
        return []
    sources = [anchors[i] for i in dict.fromkeys(ids)]
    if any(not _valid_box(b.get("bbox")) or type(b.get("page")) is not int or b["page"] < 1 for b in sources):
        return []
    return sources


def _quote_text(text):
    # Normalize layout spacing and typographic ligatures, preserving mathematical symbols.
    ligatures = str.maketrans({"ﬀ":"ff","ﬁ":"fi","ﬂ":"fl","ﬃ":"ffi","ﬄ":"ffl"})
    return " ".join(unicodedata.normalize("NFC", text).translate(ligatures).split())


def _quote_errors(question, blocks, sources, original, review_queue):
    if "source_quotes" not in question:
        return []
    field = f"Question {question.get('question', '')!r}: source_quotes"
    quotes = question["source_quotes"]
    if not isinstance(quotes, list) or not quotes:
        return [f"{field} must be a nonempty list of physical-page quotations"]
    selected = {b["id"] for b in sources}
    errors = []
    for index, item in enumerate(quotes, 1):
        label = f"{field}[{index}]"
        if not isinstance(item, dict) or type(item.get("page")) is not int or item["page"] < 1 or not isinstance(item.get("quote"), str) or not item["quote"].strip():
            errors.append(f"{label}: supply physical page and original quote")
            continue
        phrase = _quote_text(item["quote"])
        page = item["page"]
        matches = [(p,b) for p,b,t in blocks if phrase in t]
        raw_blocks = []
        if not any(p == page and b in selected for p,b in matches):
            words = phrase.split()
            head,tail = " ".join(words[:3])," ".join(words[-3:])
            raw_blocks = [(b,_quote_text(original.text(b))) for p,b,t in blocks if p == page
                          and (b in selected or head in t or tail in t)]
            matches.extend((page,b) for b,raw in raw_blocks if phrase in raw and (page,b) not in matches)
        if any(p == page and b in selected for p,b in matches):
            continue
        if matches:
            locations = ", ".join(f"p.{p} {b}" for p,b in matches[:6])
            kind = "unique exact match" if len(matches) == 1 else f"{len(matches)} possible blocks"
            errors.append(f"{label}: no match in selected blocks on p.{page}; {kind}: {locations}")
            continue
        words = phrase.split()
        hints = set()
        if len(words) >= 6:
            heads = [(p,b,t) for p,b,t in blocks if " ".join(words[:3]) in t]
            tails = [(p,b,t) for p,b,t in blocks if " ".join(words[-3:]) in t]
            for p,b,t in heads:
                for q,c,u in tails:
                    if q == p+1 and any(t.endswith(" ".join(words[:i])) and u.startswith(" ".join(words[i:])) for i in range(3,len(words)-2)):
                        hints.add(f"p.{p} {b} + p.{q} {c}")
        message = "no exact match in the parsed source blocks"
        if hints:
            message += "; possible page break: " + ", ".join(sorted(hints)[:6]) + "; cite each part separately"
        else:
            uncertain = [b for b,raw in raw_blocks if opaque_difference(phrase,raw)]
            if uncertain:
                review_queue.append({"field":label,"page":page,"blocks":uncertain,
                                     "reason":"Original PDF text layer uses opaque font glyphs here. Compare the rendered source and record the physical-page evidence."})
                continue
        errors.append(f"{label}: {message}")
    return errors


def complete_verified_answers(result, questions):
    """Resolve a reviewer-selected block to a verifiable source and synchronize projected answers."""
    evidence = result.get("evidence")
    blocks = evidence.get("block_index", []) if isinstance(evidence, dict) else []
    anchors = {b["id"]: b for b in blocks if isinstance(b, dict) and isinstance(b.get("id"), str)}
    for q in questions:
        if not isinstance(q, dict) or q.get("status") != "verified":
            continue
        anchor = q.get("answer_block")
        sources = _selected_sources(q, anchors)
        if not sources or not str(q.get("answer") or "").strip():
            continue
        context = q.get("table_context")
        if isinstance(context, dict):
            context_anchor = context.get("block_id")
            if context_anchor is None:
                hits = q.get("evidence", [])
                hits = hits if isinstance(hits, list) else []
                context_anchor = next((hit.get("id") for hit in hits
                                       if isinstance(hit, dict) and hit.get("contains_answer")), None)
            if context_anchor != anchor:
                q.pop("table_context", None)
        if q.get("requires_verification"):
            result.setdefault("changes", []).append({"what": f"Verified answer: {q.get('question', '')}",
                                                     "why": "Reviewer selected original PDF source blocks",
                                                     "source_blocks": [b["id"] for b in sources], "file": "result.json"})
        q.update(requires_verification=False, confidence="high", evidence=[{**b, "contains_answer": True} for b in sources],
                 evidence_text=[b.get("text", "") for b in sources])
    for name in result["uncertainty"].get("projected_answer_fields", []):
        if name in ANSWER_ALIASES:
            result[name] = questions


def evidence_errors(case, result, out_dir, quote_review=None):
    expected = next((case[key] for key in ("case_id", "id", "name") if case.get(key) is not None), None)
    errors = []
    if expected is not None and result.get("case_id") != expected:
        errors.append("case_id differs from the input")
    status = result.get("status")
    if not isinstance(status, dict) or status.get("state") not in ("success", "partial", "failed", "uncertain", "refused"):
        errors.append("status.state is missing or invalid")
        return errors
    body = result.get("result")
    evidence = result.get("evidence")
    uncertainty = result.get("uncertainty")
    if not isinstance(evidence, dict) or not isinstance(uncertainty, dict):
        return errors + ["evidence and uncertainty must be objects"]
    if body is None and status["state"] in ("failed", "partial", "refused"):
        body = {}
    if not isinstance(body, dict):
        return errors + ["result must be an object for a completed parse"]
    artifacts = evidence.get("artifacts", {})
    if not isinstance(artifacts, dict):
        return errors + ["evidence.artifacts must be an object"]
    for name, path in artifacts.items():
        if path is not None and (not isinstance(path, str) or not _artifact_exists(path, out_dir, name.endswith("_dir"))):
            errors.append(f"evidence.artifacts.{name}: missing or outside the output directory ({path!r})")
    document_json = artifacts.get("document_json")
    extracted = {}
    input_info = result.get("input")
    expected_hash = input_info.get("sha256") if isinstance(input_info, dict) else None
    if expected_hash and isinstance(document_json, str) and _artifact_exists(document_json, out_dir):
        extracted = _artifact_object(document_json, out_dir, errors)
        source = extracted.get("input")
        if not isinstance(source, dict) or source.get("sha256") != expected_hash:
            errors.append(f"{document_json}: input PDF checksum differs from result.json")
    errors.extend(_table_file_errors(body.get("tables"), out_dir, expected_hash))
    for equation in body.get("equations", []):
        if isinstance(equation, dict) and equation.get("source_crop"):
            if not _artifact_exists(equation["source_crop"], out_dir):
                errors.append(f"Equation {equation.get('id')}: source crop is missing or outside the output directory")
    pages_dir = artifacts.get("pages_dir")
    pages = evidence.get("pages", [])
    if isinstance(pages_dir, str) and isinstance(pages, list) and _artifact_exists(pages_dir, out_dir, directory=True):
        for page in pages:
            number = page.get("page") if isinstance(page, dict) else None
            if type(number) is int and not _artifact_exists(str(Path(pages_dir)/f"page_{number:03d}.txt"), out_dir):
                errors.append(f"evidence.pages: missing page_{number:03d}.txt in {pages_dir}")
    blocks = evidence.get("block_index", [])
    questions = body.get("questions", [])
    if not isinstance(blocks, list) or not isinstance(questions, list):
        return errors + ["evidence.block_index and result.questions must be arrays"]
    anchors = {b["id"]: b for b in blocks if isinstance(b, dict) and isinstance(b.get("id"), str)}
    quote_blocks = []
    if any(isinstance(q, dict) and "source_quotes" in q for q in questions):
        if not extracted and isinstance(document_json, str) and _artifact_exists(document_json, out_dir):
            extracted = _artifact_object(document_json, out_dir, errors)
        # The compact result index truncates text. Read full blocks from the document artifact.
        extracted_blocks = extracted.get("blocks")
        if not isinstance(extracted_blocks,list):
            extracted_blocks = []
        quote_blocks = [(b["page"], b["id"], _quote_text(b["text"])) for b in extracted_blocks
                        if isinstance(b, dict) and isinstance(b.get("id"),str) and b["id"] in anchors
                        and type(b.get("page")) is int and b["page"] == anchors[b["id"]].get("page")
                        and _valid_box(b.get("bbox")) and b["bbox"] == anchors[b["id"]].get("bbox")
                        and isinstance(b.get("text"), str)]
        queue = [] if quote_review is None else quote_review
        with OriginalText(extracted.get("input"),extracted_blocks) as original:
            for q in questions:
                if isinstance(q,dict) and q.get("status") in ("found","verified") and "source_quotes" in q:
                    errors.extend(_quote_errors(q,quote_blocks,_selected_sources(q,anchors),original,queue))
        if quote_review is None:
            errors.extend(f"{entry['field']}: {entry['reason']}" for entry in queue)
    specs = field_specs(case)
    targets = set()
    for name in ANSWER_ALIASES:
        alias = result.get(name)
        if isinstance(alias, list) and (name in uncertainty.get("projected_answer_fields", [])
                                       or not _field_errors(questions, specs.get(name, {}), name, out_dir)):
            if alias != questions and (name in specs or name in uncertainty.get("projected_answer_fields", [])):
                errors.append(f"{name}: differs from result.questions (use --finalize to refresh a projected answer list)")
    for q in questions:
        if not isinstance(q, dict) or not isinstance(q.get("question"), str):
            errors.append("result.questions: each answer needs its question text")
            continue
        targets.update(numbered_targets(q["question"]))
        if q.get("status") not in ("found", "verified"):
            continue
        candidates = q.get("evidence", [])
        sources = _selected_sources(q, anchors)
        if (q.get("requires_verification") or not str(q.get("answer") or "").strip() or not sources
            or not isinstance(candidates, list) or not all(any(
                isinstance(hit, dict) and hit.get("id") == source["id"] and hit.get("page") == source["page"]
                and type(hit.get("page")) is int and hit.get("bbox") == source["bbox"] for hit in candidates
            ) for source in sources)):
            errors.append(f"Question {q.get('question', '')!r}: confirm the answer and its source block")
    for kind in ("tables", "figures"):
        nested = specs["result"].get("required", [])
        if kind not in specs and (not isinstance(nested, list) or kind not in nested):
            continue
        exported = body.get(kind, [])
        numbers = {str(item.get("number") or "").casefold() for item in exported if isinstance(item, dict)} \
            if isinstance(exported, list) else set()
        for target, number in sorted(targets):
            if target == kind and number not in numbers:
                errors.append(f"result.{kind}: explicitly requested {kind[:-1]} {number} is missing")
    if status["state"] == "success":
        total, parsed = status.get("pages_total"), status.get("pages_parsed")
        if type(total) is not int or total < 1 or type(parsed) is not int or parsed != total:
            errors.append("status: success requires pages_parsed == pages_total > 0")
        elif "pages" in evidence:
            numbers = [p.get("page") for p in pages if isinstance(p, dict)] if isinstance(pages, list) else []
            if len(numbers) != total or any(type(n) is not int for n in numbers) or sorted(numbers) != list(range(1, total + 1)):
                errors.append("evidence.pages: success requires one evidence record per input page")
        if uncertainty.get("not_done") or status.get("pages_unreadable") or uncertainty.get("unreadable_pages"):
            errors.append("status: success cannot have unreadable or unfinished pages")
        if unfinished_questions(questions):
            errors.append("result.questions: unfinished answers still need source checks")
    return errors

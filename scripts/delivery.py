"""Synchronize reviewed structures with the rendered document and table exports."""
import hashlib
import json
import shutil
from pathlib import Path


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def synchronize(result, out_dir):
    import pdfparse

    root = Path(out_dir)
    source = root/"document.json"
    if not source.is_file():
        return
    doc = json.loads(source.read_text(encoding="utf-8"))
    for name in ("document.json", "document.md"):
        original = root/name
        backup = root/("initial-"+name)
        if original.is_file() and not backup.exists():
            shutil.copy2(original, backup)
    body = result["result"]
    for key in ("document", "sections", "figures", "equations", "references", "footnotes"):
        if key in body:
            doc[key] = body[key]
    indexed = {t["id"]: t for t in doc["tables"]}
    tables = []
    for reviewed in body.get("tables", []):
        full = {**indexed.get(reviewed["id"], {}), **reviewed}
        if "grid" in reviewed:
            full.update(row_count=len(full["grid"]), col_count=max(map(len, full["grid"]), default=0))
            full["markdown"] = pdfparse.table_to_markdown(full)
            full["html"] = pdfparse.table_to_html(full)
        tables.append(full)
    doc["tables"] = tables
    pdfparse.write_tables(doc, str(root/"tables"))
    by_id = {b["id"]: b for b in doc["blocks"]}
    heading_ids = set()
    def headings(nodes, parent=None):
        for node in nodes:
            heading_ids.add(node["id"])
            block = by_id.get(node["id"])
            if block:
                title = node.get("title") or ""
                number = node.get("number")
                block.update(type="title" if block["type"] == "title" else "heading",
                             number=number, level=node.get("level", 1),
                             text=(str(number)+" " if number else "")+title, parent=parent)
            headings(node.get("children", []), node["id"])
    headings(doc.get("sections", []))
    for block in doc["blocks"]:
        if block["type"] == "heading" and block["id"] not in heading_ids:
            block.update(type="paragraph", number=None, level=0)
    for table in tables:
        if table["id"] in by_id:
            by_id[table["id"]]["meta"].update(markdown=table["markdown"], html=table["html"])
    for equation in doc["equations"]:
        if equation["id"] in by_id:
            by_id[equation["id"]]["text"] = equation["text"]
    doc["status"] = {**doc["status"], **result["status"]}
    doc["answers"] = body.get("questions", [])
    source.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    pdfparse.write_markdown(doc, str(root/"document.md"))
    for reviewed, table in zip(body.get("tables", []), tables):
        reviewed.update(files=table["files"], markdown=table["markdown"],
                        rows=table["row_count"], cols=table["col_count"])
    page_dir = root/"pages"
    if page_dir.is_dir():
        for path in page_dir.glob("page_*.txt"):
            try:
                page = int(path.stem.split("_")[-1])
            except ValueError:
                continue
            parts = [b["text"] for b in doc["blocks"] if b["page"] == page and b["text"]
                     and b["type"] not in ("header", "footer", "page_number")]
            path.write_text("\n\n".join(parts)+"\n", encoding="utf-8")
    exports = ["document.json", "document.md"]
    exports += [p.relative_to(root).as_posix() for folder in ("tables", "pages")
                for p in (root/folder).glob("*") if p.is_file()]
    result["delivery"] = {
        "body_sha256": hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
        "files": {name: digest(root/name) for name in exports},
    }


def errors(result, out_dir):
    record = result.get("delivery")
    if not isinstance(record, dict):
        return []
    body_hash = hashlib.sha256(json.dumps(result["result"], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    issues = ["Reviewed result differs from exported document; run --finalize."] if body_hash != record.get("body_sha256") else []
    for name, expected in record.get("files", {}).items():
        path = Path(out_dir)/name
        allowed = (name in ("document.json", "document.md") or
                   (len(Path(name).parts) == 2 and Path(name).parts[0] in ("tables", "pages")))
        safe = path.resolve().is_relative_to(Path(out_dir).resolve())
        if not allowed or not safe or not path.is_file() or digest(path) != expected:
            issues.append(f"{name}: exported document changed after finalization.")
    return issues

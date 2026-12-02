"""Render source pages and validate the provenance of manually inspected figures."""
import hashlib
from pathlib import Path
from review import normal, numbers


def render(pdf, pages, folder, password=None):
    import fitz
    folder.mkdir(parents=True,exist_ok=True)
    images=[]
    with fitz.open(pdf) as doc:
        if doc.needs_pass and not doc.authenticate(password or ""):
            raise ValueError("Could not authenticate PDF for visual evidence")
        for page in pages:
            path=folder/f"page_{page:03}.png"
            doc[page-1].get_pixmap(dpi=144,alpha=False).save(path)
            images.append({"page":page,"file":"page-images/"+path.name,
                           "sha256":hashlib.sha256(path.read_bytes()).hexdigest()})
    return images


def inspect(result, out_dir):
    errors, pending = [], []
    evidence=result.get("evidence")
    body=result.get("result")
    if not isinstance(evidence,dict) or not isinstance(body,dict) or not isinstance(body.get("questions"),list):
        return errors,pending
    images=evidence.get("page_images",[])
    if not isinstance(images,list):
        return ["evidence.page_images must be an array"],pending
    by_page={r["page"]:r for r in images if isinstance(r,dict) and type(r.get("page")) is int}
    checked=set()
    for question in body["questions"]:
        if not isinstance(question,dict) or "visual_evidence" not in question:
            continue
        rows=question["visual_evidence"]
        if not isinstance(rows,list):
            errors.append("visual_evidence must be an array")
            continue
        for row in rows:
            if not isinstance(row,dict) or type(row.get("page")) is not int or row["page"] not in by_page:
                errors.append("visual_evidence needs an exported physical page; parse it with --page-images")
                continue
            page=row["page"]
            image=by_page[page]
            name=f"page-images/page_{page:03}.png"
            path=Path(out_dir)/name
            if page not in checked:
                if image.get("file")!=name or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=image.get("sha256"):
                    errors.append(f"visual_evidence page {page} image missing or checksum changed")
                checked.add(page)
            if row.get("status") in ("uncertain","needs_review"):
                pending.append({"question":question.get("question"),"page":page,"image":name,
                                "reason":row.get("reason") or "Object or value needs visual confirmation"})
                continue
            if row.get("status") not in ("reviewed","verified") or any(
                not isinstance(row.get(k),str) or not row[k].strip() for k in ("object","mark","value","location","statement")):
                errors.append(f"visual_evidence page {page}: record object, graphical mark, value, location, answer statement and review status")
            elif normal(row["statement"]) not in normal(question.get("answer","")) or not numbers(row["value"])<=numbers(row["statement"]):
                errors.append(f"visual_evidence page {page}: recorded value and selected answer statement disagree")
    return errors,pending

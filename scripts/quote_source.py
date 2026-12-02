"""Original PDF text-layer evidence for a parser block, with its original bounds."""
from difflib import SequenceMatcher
import hashlib
import math
from pathlib import Path
import unicodedata


class OriginalText:
    def __init__(self, input_info, blocks):
        self.input = input_info if isinstance(input_info, dict) else {}
        self.blocks = {b["id"]: b for b in blocks if isinstance(b,dict) and isinstance(b.get("id"),str)}
        self.doc = None
        self.attempted = False
        self.pages = {}
        self.cache = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.doc is not None:
            self.doc.close()

    def text(self, block_id):
        if not self.attempted:
            self.attempted = True
            path = self.input.get("path")
            digest = self.input.get("sha256")
            if isinstance(path,str) and isinstance(digest,str):
                try:
                    import fitz
                    if not Path(path).is_file():
                        return ""
                    with Path(path).open("rb") as f:
                        source = f.read()
                    if hashlib.sha256(source).hexdigest() == digest:
                        self.doc = fitz.open(stream=source,filetype="pdf")
                except (ImportError,OSError,ValueError,RuntimeError):
                    self.doc = None
        if self.doc is None or block_id not in self.blocks:
            return ""
        if block_id not in self.cache:
            import fitz
            b = self.blocks[block_id]
            page, box = b.get("page"), b.get("bbox")
            if (type(page) is not int or not 1 <= page <= len(self.doc) or not isinstance(box,list)
                or len(box)!=4 or not all(type(x) in (int,float) and math.isfinite(x) for x in box)
                or box[0]>=box[2] or box[1]>=box[3]):
                return ""
            try:
                if page not in self.pages:
                    self.pages[page] = self.doc[page-1].get_textpage()
                self.cache[block_id] = self.pages[page].extractTextbox(fitz.Rect(box))
            except (TypeError,ValueError,RuntimeError,OverflowError):
                return ""
        return self.cache[block_id]


def opaque_difference(phrase, text):
    """Only suggest human review if unmatched source characters are opaque glyphs."""
    def opaque(c):
        return unicodedata.category(c) in ("Co","Cc") and not c.isspace()
    if len(phrase) < 12 or not any(opaque(c) for c in text):
        return False
    match = SequenceMatcher(None,phrase,text,autojunk=False).find_longest_match()
    if match.size < 8:
        return False
    start = match.b-match.a
    for shift in range(-4,5):
        a = start+shift
        if a < 0:
            continue
        for extra in range(-4,9):
            sub = text[a:a+len(phrase)+extra]
            differences = [(phrase[i:j],sub[k:l]) for tag,i,j,k,l in
                           SequenceMatcher(None,phrase,sub,autojunk=False).get_opcodes() if tag!="equal"]
            if differences and all(any(opaque(c) for c in old) and all(opaque(c) or c.isspace() for c in old)
                                   and len(new) <= len(old)+1 for new,old in differences):
                return True
    return False

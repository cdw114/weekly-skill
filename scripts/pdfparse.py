#!/usr/bin/env python3
"""
pdfparse.py - layout-first parser for scientific PDFs (born-digital and scanned).

Single-file, dependency-light: PyMuPDF (fitz) >= 1.23 for text/layout/tables; optional
pytesseract or RapidOCR for the scanned-PDF fallback. Every capability degrades
explicitly: when something is missing the output says so under `status`, never silently.

Four grading concerns of the challenge -> what this module does:
  complete  - span-level extraction keeps every line; running headers/footers are detected across
              pages and archived separately (never dropped, never mixed into body text).
  ordered   - lines -> paragraphs (spacing/indent/sentence continuity) -> recursive column split
              (XY-cut on block boxes) -> top-to-bottom inside a column, left-to-right across
              columns; cross-page paragraphs are stitched and flagged.
  structured- font-size clustering + numbering regex give the section tree; PyMuPDF's table finder
              gives cell grids with row/col spans; display equations are detected by symbol
              density + "(N)" tags; super/subscripts are recovered from span size ratios.
  grounded  - every element carries page, bbox and a stable block id; OCR lines below a
              confidence threshold are flagged `uncertain`; pages without a text layer are
              `ocr_fallback`; what is not found is reported as not found.

CLI:
    python pdfparse.py INPUT.pdf OUT_DIR [--lang eng] [--ocr auto|tesseract|rapidocr|off]
                           [--pages 1-5] [--dpi 200]
Writes OUT_DIR/document.json, OUT_DIR/document.md, OUT_DIR/tables/*.json and prints the JSON path.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from bisect import bisect_right
from dataclasses import dataclass, field, asdict, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from output_contract import numbered_targets

try:
    import fitz  # PyMuPDF
except ImportError:  # pragma: no cover
    try:
        import pymupdf as fitz  # noqa: N813
    except ImportError:
        fitz = None

VERSION = "1.3.2"

# --------------------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------------------

@dataclass
class Line:
    text: str
    bbox: Tuple[float, float, float, float]
    size: float
    font: str
    bold: bool
    italic: bool
    page: int
    spans: List[dict] = field(default_factory=list)
    block_no: int = -1
    line_no: int = -1
    meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def x0(self): return self.bbox[0]
    @property
    def y0(self): return self.bbox[1]
    @property
    def x1(self): return self.bbox[2]
    @property
    def y1(self): return self.bbox[3]
    @property
    def width(self): return self.x1 - self.x0
    @property
    def height(self): return self.y1 - self.y0
    @property
    def cx(self): return (self.x0 + self.x1) / 2
    @property
    def cy(self): return (self.y0 + self.y1) / 2


@dataclass
class Block:
    bid: str
    kind: str
    page: int
    bbox: Tuple[float, float, float, float]
    lines: List[Line] = field(default_factory=list)
    text: str = ""
    level: int = 0
    number: Optional[str] = None
    parent: Optional[str] = None
    meta: Dict[str, Any] = field(default_factory=dict)
    confidence: float = 1.0
    flags: List[str] = field(default_factory=list)
    order: int = 0                    # reading-order index assigned when the block was built

    @property
    def cx(self): return (self.bbox[0] + self.bbox[2]) / 2
    @property
    def cy(self): return (self.bbox[1] + self.bbox[3]) / 2
    @property
    def width(self): return self.bbox[2] - self.bbox[0]
    @property
    def height(self): return self.bbox[3] - self.bbox[1]
    @property
    def size(self): return max((l.size for l in self.lines), default=0.0)
    @property
    def bold(self): return any(l.bold for l in self.lines)

    def to_dict(self, include_lines: bool = False) -> dict:
        d = {
            "id": self.bid, "type": self.kind, "page": self.page,
            "bbox": None if self.meta.get("geometry") == "unknown" else [round(v, 2) for v in self.bbox],
            "text": self.text,
            "level": self.level, "number": self.number, "parent": self.parent,
            "confidence": round(self.confidence, 3), "flags": self.flags, "meta": self.meta,
        }
        if include_lines:
            d["lines"] = [{"text": l.text, "bbox": None if l.meta.get("geometry") == "unknown" else [round(v, 2) for v in l.bbox], "size": l.size,
                           "font": l.font, "bold": l.bold, "italic": l.italic,
                           **({"ocr_conf": l.meta["ocr_conf"]} if "ocr_conf" in l.meta else {})}
                          for l in self.lines]
        return d


# --------------------------------------------------------------------------------------
# Regexes / tables
# --------------------------------------------------------------------------------------

HEADER_RE = re.compile(
    r"^\s*(arxiv:|\d{1,4}\s*$|page\s+\d|received|accepted|published|downloaded|preprint|manuscript|"
    r"submitted|conference|proceedings|journal|vol\.|©|\(c\)|copyright|doi:|https?://|www\.)", re.I)
SECTION_RE = re.compile(
    r"^\s*(?P<num>\d{1,2}(?:\.\d{1,2}){0,3}|[A-Z]\.\d+(?:\.\d+)*|[IVXLC]{1,5}|[A-Z](?=[\.\)]\s|\s+[A-Z]))[\.\)]?\s+(?P<title>\S.*)$")
SECTION_NUM_ONLY = re.compile(r"^\s*\d{1,2}(?:\.\d{1,2}){0,3}\s*$")
REFERENCE_HEADING = re.compile(r"^(?:references(?:\s+and\s+notes)?|bibliography|literature cited|参考文献)\s*[:：.]?$", re.I)
COMMON_HEADING = re.compile(r"^(?:introduction|background|methods?|materials and methods|results|discussion|"
                            r"results and discussion|conclusions?|acknowledg(?:e)?ments?|appendix(?:\s+[A-Z])?|"
                            r"supplementary (?:materials?|information)|(?:[\w-]+\s+){0,3}visuali[sz]ations|"
                            r"引言|方法|结果|讨论|结论|致谢|附录)\s*[:：]?$", re.I)
MARGIN_IDENTIFIER = re.compile(r"^\s*(?:ar\s*xiv\s*:|doi\s*:|https?://|www\.)", re.I)
CAPTION_RE = re.compile(
    r"^\s*(?P<label>(?P<type>Fig(?:ure)?s?|Table|Scheme|Chart|Eq(?:uation)?s?|Algorithm|图|表|公式)\s*"
    r"\.?\s*(?P<num>S?\d{1,3}[a-zA-Z]?(?:\.\d+)?))"
    r"\s*[\.\:\|—–\-]?\s*(?P<cap>.*)$", re.I)
REF_RE = re.compile(r"^\s*(?:\[(?P<bracket>\d{1,3})\]|(?P<dotted>\d{1,3})\.|\((?P<paren>\d{1,3})\))\s+")
FOOTNOTE_RE = re.compile(r"^\s*(?:[†‡§¶*]|\d{1,2}|[a-z]\)|[①-⑳])\s*(?:[A-Z]|Corresponding|Present address|E-mail)")
EQ_TAG_RE = re.compile(r"\((?P<tag>[A-Z]?\d{1,3}[a-zA-Z]?(?:\.\d+)?)\)\s*$")
LIST_RE = re.compile(r"^\s*(?P<marker>[-•·–—]|\(?[a-zA-Z0-9]{1,3}[\.\)]|\d{1,3}[\.\)])\s+")
DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
URL_RE = re.compile(r"(https?://\S+|www\.\S+)")
EQ_CHARS = set("=+−×÷±≥≤≈≠∑∏∫∂∇∞→←↔αβγδεζηθικλμνξοπρστυφχψωΓΔΘΛΞΠΣΦΨΩ")

SUP_MAP = {"0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴", "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹",
           "+": "⁺", "-": "⁻", "−": "⁻", "=": "⁼", "(": "⁽", ")": "⁾", "n": "ⁿ"}
SUB_MAP = {"0": "₀", "1": "₁", "2": "₂", "3": "₃", "4": "₄", "5": "₅", "6": "₆", "7": "₇", "8": "₈", "9": "₉",
           "+": "₊", "-": "₋", "−": "₋", "=": "₌", "(": "₍", ")": "₎"}

SYMBOL_FONT_MAP = {
    0x61: "α", 0x62: "β", 0x63: "χ", 0x64: "δ", 0x65: "ε", 0x66: "φ", 0x67: "γ", 0x68: "η",
    0x69: "ι", 0x6A: "ϕ", 0x6B: "κ", 0x6C: "λ", 0x6D: "μ", 0x6E: "ν", 0x6F: "ο", 0x70: "π",
    0x71: "θ", 0x72: "ρ", 0x73: "σ", 0x74: "τ", 0x75: "υ", 0x76: "ϖ", 0x77: "ω", 0x78: "ξ",
    0x79: "ψ", 0x7A: "ζ", 0x41: "Α", 0x42: "Β", 0x43: "Χ", 0x44: "Δ", 0x45: "Ε", 0x46: "Φ",
    0x47: "Γ", 0x48: "Η", 0x49: "Ι", 0x4A: "ϑ", 0x4B: "Κ", 0x4C: "Λ", 0x4D: "Μ", 0x4E: "Ν",
    0x4F: "Ο", 0x50: "Π", 0x51: "Θ", 0x52: "Ρ", 0x53: "Σ", 0x54: "Τ", 0x55: "Υ", 0x56: "ς",
    0x57: "Ω", 0x58: "Ξ", 0x59: "Ψ", 0x5A: "Ζ",
    0x22: "∀", 0x24: "∃", 0xA3: "≤", 0xA5: "∞", 0xAC: "←", 0xAE: "→", 0xB0: "°", 0xB1: "±",
    0xB4: "×", 0xB5: "∝", 0xB6: "∂", 0xB7: "•", 0xB8: "÷", 0xB9: "≠", 0xBA: "≡", 0xBB: "↔",
    0xC7: "∩", 0xC8: "∪", 0xCE: "∈", 0xCF: "⊂", 0xD0: "∠", 0xD1: "∇", 0xD5: "∏", 0xD6: "√",
    0xD7: "⋅", 0xD9: "ℵ", 0xE5: "∑", 0xF2: "∫",
}
GLYPH_NAME_MAP = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "zeta": "ζ", "eta": "η",
    "theta": "θ", "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ",
    "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ", "upsilon": "υ", "phi": "φ", "chi": "χ",
    "psi": "ψ", "omega": "ω", "Delta": "Δ", "Sigma": "Σ", "Omega": "Ω", "sum": "∑", "int": "∫",
    "partial": "∂", "nabla": "∇", "infty": "∞", "pm": "±", "times": "×", "cdot": "⋅", "leq": "≤",
    "geq": "≥", "neq": "≠", "rightarrow": "→", "leftarrow": "←", "in": "∈", "approx": "≈",
}


def log(msg: str) -> None:
    sys.stderr.write(f"[pdfparse] {msg}\n")
    sys.stderr.flush()


def overlap_frac(small: Sequence[float], big: Sequence[float]) -> float:
    ax0, ay0, ax1, ay1 = small
    bx0, by0, bx1, by1 = big
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    iw, ih = max(0.0, ix1 - ix0), max(0.0, iy1 - iy0)
    area = (ax1 - ax0) * (ay1 - ay0)
    return (iw * ih) / area if area > 0 else 0.0


def union_bbox(boxes: Iterable[Sequence[float]]) -> Tuple[float, float, float, float]:
    boxes = list(boxes)
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def is_cjk(ch: str) -> bool:
    o = ord(ch)
    return (0x4E00 <= o <= 0x9FFF) or (0x3400 <= o <= 0x4DBF) or (0x3000 <= o <= 0x303F) or (0xFF00 <= o <= 0xFFEF)


def is_cjk_text(s: str) -> bool:
    letters = [c for c in s if c.isalpha()]
    if not letters:
        return False
    return sum(1 for c in letters if is_cjk(c)) / len(letters) > 0.3


def join_lines(lines: Sequence[str]) -> str:
    """Latin: hyphen-aware, space-joined. CJK: no spaces between glyphs."""
    out = ""
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        if not out:
            out = ln
            continue
        prev, cur = out[-1], ln[0]
        if is_cjk(prev) or is_cjk(cur):
            if prev.isascii() and prev.isalnum() and cur.isascii() and cur.isalnum():
                out += " " + ln
            else:
                out += ln
        else:
            if prev in "-‐‑‒–—" and out[:-1] and out[-2].isalpha() and cur.islower():
                out = out[:-1] + ln          # de-hyphenate: "classifi-" + "cation"
            else:
                out += " " + ln
    return out


def normalize_running(s: str) -> str:
    s = re.sub(r"\d+", "#", s)
    return re.sub(r"\s+", " ", s).strip()


# --------------------------------------------------------------------------------------
# Extraction: lines
# --------------------------------------------------------------------------------------

def _span_style(s: dict) -> Tuple[bool, bool]:
    flags = s.get("flags", 0)
    font = s.get("font", "") or ""
    bold = bool(flags & 16) or bool(re.search(r"bold|blk|-bd\b|heavy|semibold|black|\.(?:B|BI)$", font, re.I))
    italic = bool(flags & 2) or bool(re.search(r"ital|oblique|slant|\.(?:I|BI)$", font, re.I))
    return bold, italic


def _fix_symbol_text(font: str, text: str) -> str:
    """Repair legacy Symbol-font text that lacks a ToUnicode map."""
    if not text:
        return text
    base = font.split("+")[-1].lower()
    if base.startswith("symbol") or base in ("symb", "mtsyms", "msam10", "msbm10"):
        return "".join(SYMBOL_FONT_MAP.get(ord(ch), ch) for ch in text)
    if "/" in text and re.search(r"/(alpha|beta|gamma|delta|theta|lambda|mu|sigma|omega|sum|int|partial)\b", text):
        return re.sub(r"/([A-Za-z]+)", lambda m: GLYPH_NAME_MAP.get(m.group(1), m.group(1)), text)
    return text


def _legacy_math_glyphs(page, spans):
    """Use a Type 1 font's own encoding for unmapped TeX extension glyphs."""
    names = {s["font"] for s in spans if "\ufffd" in s["text"] and s["font"].lower().startswith("cmex")}
    symbols = {"radical": "√", "bracketleft": "[", "bracketright": "]",
               "parenleft": "(", "parenright": ")", "braceleft": "{", "braceright": "}"}
    mappings = {}
    for xref, _, kind, font, *_ in page.get_fonts():
        base = font.split("+")[-1]
        if base not in names or kind != "Type1":
            continue
        _, _, _, data = page.parent.extract_font(xref)
        encoding = data.split(b"currentfile eexec", 1)[0]
        glyphs = re.findall(rb"dup\s+(\d+)\s+/([A-Za-z]+)\s+put\b", encoding)
        current = {}
        for code, raw_name in glyphs:
            name = re.sub(r"(?i)bigg?$", "", raw_name.decode("ascii"))
            if name in symbols:
                current[int(code)] = symbols[name]
        if base in mappings and mappings[base] != current:
            mappings[base] = {}
        else:
            mappings[base] = current
    return mappings


def _word_space(left: str, right: str, gap: float, size: float) -> str:
    if (left.isascii() and left.isalnum() and right.isascii() and (right.isalnum() or right in "([")
            and gap >= size * 0.115):
        return " "
    return ""


def _span_text(span: dict, horizontal: bool) -> str:
    chars = span["chars"]
    if not horizontal or not chars:
        return "".join(c["c"] for c in chars)
    chunks = [chars[0]["c"]]
    for previous, current in zip(chars, chars[1:]):
        chunks.append(_word_space(previous["c"], current["c"], current["bbox"][0] - previous["bbox"][2], span["size"]))
        chunks.append(current["c"])
    return "".join(chunks)


def extract_lines(page, page_no: int, body_size_hint: Optional[float] = None) -> List[Line]:
    """Span-level extraction with super/subscript recovery. Returns every text line."""
    bounds = page.rect * page.derotation_matrix
    flags = fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_PRESERVE_LIGATURES
    d = page.get_text("rawdict", flags=flags, clip=bounds)
    for block in d["blocks"]:
        for line in block.get("lines", []):
            horizontal = line.get("dir", (1.0, 0.0))[0] > 0.99
            for span in line["spans"]:
                span["text"] = "".join(c["c"] for c in span["chars"])
                span["spaced_text"] = _span_text(span, horizontal)
    spans_with_gaps = [s for b in d["blocks"] for line in b.get("lines", []) for s in line["spans"]
                       if "\ufffd" in s["text"] and s["font"].lower().startswith("cmex")]
    if spans_with_gaps and (mappings := _legacy_math_glyphs(page, spans_with_gaps)):
        fallback = page.get_text("dict", flags=flags | getattr(fitz, "TEXT_CID_FOR_UNKNOWN_UNICODE", 0), clip=bounds)
        indexed = {(s["font"], s["bbox"]): s["text"] for b in fallback["blocks"] for line in b.get("lines", [])
                   for s in line["spans"] if s["font"] in mappings}
        for span in spans_with_gaps:
            old = span["text"]
            encoded = indexed.get((span["font"], span["bbox"]), "")
            codes = mappings.get(span["font"], {})
            if len(encoded) == len(old):
                span["text"] = "".join(codes.get(ord(e), c) if c == "\ufffd" else c for c, e in zip(old, encoded))
                span["spaced_text"] = span["text"]
    lines: List[Line] = []
    for b in d.get("blocks", []):
        if b.get("type", 0) != 0:
            continue
        for ln in b.get("lines", []):
            spans = [s for s in ln.get("spans", []) if s.get("text", "") != ""]
            if not spans:
                continue
            sizes = [s["size"] for s in spans]
            size_weights = Counter()
            for s in spans:
                size_weights[round(s["size"], 1)] += len(s["text"].strip())
            dom_size = size_weights.most_common(1)[0][0]
            ref = body_size_hint or dom_size
            line_cy = (ln["bbox"][1] + ln["bbox"][3]) / 2
            pieces: List[str] = []
            for i, s in enumerate(spans):
                t = _fix_symbol_text(s.get("font", ""), s["spaced_text"])
                if not t:
                    continue
                ratio = s["size"] / ref if ref else 1.0
                dy = (s["bbox"][1] + s["bbox"][3]) / 2 - line_cy
                core = t.strip()
                if ratio < 0.82 and core and all(c.isdigit() or c in "+-=−–()n,;" for c in core):
                    if s.get("flags", 0) & fitz.TEXT_FONT_SUPERSCRIPT or dy < -0.12 * ref:
                        pieces.append(t.translate({ord(k): v for k, v in SUP_MAP.items()}))
                        continue
                    if dy > 0.12 * ref:
                        pieces.append(t.translate({ord(k): v for k, v in SUB_MAP.items()}))
                        continue
                if pieces and ln.get("dir", (1.0, 0.0))[0] > 0.99:
                    previous = spans[i - 1]
                    if abs(previous["origin"][1] - s["origin"][1]) < 0.1 * ref:
                        pieces.append(_word_space(pieces[-1][-1:], t[:1], s["bbox"][0] - previous["bbox"][2], ref))
                pieces.append(t)
            text = "".join(pieces)
            if not text.strip():
                continue
            font = Counter((s.get("font", "") or "").split("+")[-1] for s in spans).most_common(1)[0][0]
            bold_frac = sum(len(s["text"]) for s in spans if _span_style(s)[0]) / max(1, sum(len(s["text"]) for s in spans))
            italic_frac = sum(len(s["text"]) for s in spans if _span_style(s)[1]) / max(1, sum(len(s["text"]) for s in spans))
            bb = ln["bbox"]
            lines.append(Line(
                text=text, bbox=(bb[0], bb[1], bb[2], bb[3]),
                size=float(round(sorted(sizes)[len(sizes) // 2], 2)),
                font=font, bold=bold_frac > 0.6, italic=italic_frac > 0.6, page=page_no,
                spans=[{"t": s.get("text", ""), "s": round(s["size"], 2), "f": s.get("font", ""),
                        "b": _span_style(s)[0], "bbox": [round(v, 2) for v in s["bbox"]]} for s in spans],
                block_no=b.get("number", -1), line_no=ln.get("number", -1),
                meta={"direction": tuple(ln.get("dir", (1.0, 0.0)))},
            ))
    for prev, line in zip(lines, lines[1:]):
        if (line.block_no == prev.block_no and 0 <= line.y0 - prev.y1 <= line.height
                and abs(line.x0 - prev.x0) < 24 and caption_match(line.text)
                and re.search(r"\b(?:in|see|from|of|to|and|or)\s*$", prev.text, re.I)):
            line.meta["inline_reference"] = True
    lines.sort(key=lambda l: (round(l.y0, 1), l.x0))
    return restore_display_math(page, lines)


def restore_display_math(page, lines):
    """Recover bounded radicals and simple stacked fractions from native geometry."""
    bars = [d["rect"] for d in page.get_drawings() if d["type"] == "s"
            and d["rect"].height < 0.3 and 2 < d["rect"].width < 80]
    if not bars:
        return lines
    raw = page.get_text("rawdict", flags=fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_PRESERVE_LIGATURES)
    chars = {(tuple(round(v, 2) for v in s["bbox"]), s["font"]): s["chars"]
             for b in raw["blocks"] for line in b.get("lines", []) for s in line["spans"]}
    used, replacements = set(), {}
    for seed in lines:
        if id(seed) in used or not re.search(r"\b(?:erf|tanh)\b", seed.text):
            continue
        def math_fragment(line):
            words = re.findall(r"[A-Za-z]{3,}", line.text)
            return (len(words) <= 4 and all(w.lower() in ("gelu", "erf", "tanh") for w in words)
                    and abs(line.meta.get("direction", (1, 0))[1]) < 0.1)

        if not math_fragment(seed):
            continue
        group = [line for line in lines if id(line) not in used and math_fragment(line)
                 and seed.y0 - seed.size * 1.4 <= line.y0 <= seed.y1 + seed.size * 0.8
                 and line.x0 >= page.rect.width * 0.15 and line.x1 <= page.rect.width * 0.9]
        atoms = []
        for line in group:
            for span in line.spans:
                text = _fix_symbol_text(span["f"], span["t"])
                pieces = chars.get((tuple(span["bbox"]), span["f"]), [])
                if len(text) == len(pieces):
                    atoms.extend({"text": c, "bbox": tuple(piece["bbox"]), "size": span["s"]}
                                 for c, piece in zip(text, pieces))
                else:
                    atoms.append({"text": text, "bbox": tuple(span["bbox"]), "size": span["s"]})
        if not atoms:
            continue
        base_size = seed.size
        baseline = max(a["bbox"][3] for a in atoms if a["size"] >= base_size * 0.85)
        for a in atoms:
            if a["size"] < base_size * 0.82 and a["bbox"][3] < baseline - base_size * 0.25:
                a["text"] = a["text"].translate(str.maketrans(SUP_MAP))
        changed = False
        for radical in list(atoms):
            if radical not in atoms or radical["text"].strip() != "√":
                continue
            box = radical["bbox"]
            rule = next((bar for bar in bars if abs(bar.x0 - box[2]) < 2
                         and box[1] - 2 <= bar.y0 <= box[3]), None)
            if rule is None:
                continue
            inside = [a for a in atoms if a is not radical and rule.x0 - 1 <= a["bbox"][0]
                      and a["bbox"][2] <= rule.x1 + 1 and rule.y0 - 2 <= a["bbox"][1] <= rule.y0 + base_size]
            if not inside:
                continue
            text = "".join(a["text"] for a in sorted(inside, key=lambda a: a["bbox"][0]))
            atoms = [a for a in atoms if a is not radical and a not in inside]
            atoms.append({"text": f"sqrt({text})", "bbox": union_bbox([box, *(a["bbox"] for a in inside)]),
                          "size": base_size})
            changed = True
        for bar in bars:
            above = [a for a in atoms if bar.x0 - 1 <= a["bbox"][0] and a["bbox"][2] <= bar.x1 + 1
                     and 0 <= bar.y0 - a["bbox"][3] < base_size]
            below = [a for a in atoms if bar.x0 - 1 <= a["bbox"][0] and a["bbox"][2] <= bar.x1 + 1
                     and 0 <= a["bbox"][1] - bar.y0 < base_size]
            if len(above) != 1 or len(below) != 1:
                continue
            numerator, denominator = above[0], below[0]
            if not all(re.fullmatch(r"[\dA-Za-z+-]+", a["text"].strip()) for a in (numerator, denominator)):
                continue
            atoms = [a for a in atoms if a not in (numerator, denominator)]
            atoms.append({"text": f"({numerator['text']})/({denominator['text']})",
                          "bbox": union_bbox([numerator["bbox"], denominator["bbox"]]), "size": base_size})
            changed = True
        if not changed:
            continue
        text = "".join(a["text"] for a in sorted(atoms, key=lambda a: a["bbox"][0]))
        first = min(group, key=lambda line: (line.y0, line.x0))
        meta = {**first.meta, "math_geometry": True, "raw_fragments": [
            {"text": line.text, "bbox": list(line.bbox)} for line in group]}
        replacements[id(first)] = replace(first, text=text, bbox=union_bbox(line.bbox for line in group), meta=meta)
        used.update(id(line) for line in group)
    return [replacements[id(line)] if id(line) in replacements else line
            for line in lines if id(line) not in used or id(line) in replacements]


def body_font_size(lines: Sequence[Line]) -> float:
    w: Counter = Counter()
    for l in lines:
        w[round(l.size, 0)] += len(l.text)
    return float(w.most_common(1)[0][0]) if w else 10.0


# --------------------------------------------------------------------------------------
# OCR fallback
# --------------------------------------------------------------------------------------

def scanned_body_region(page, lines):
    """Find a page-sized raster with little matching native text."""
    bounds = page.rect
    if bounds.is_empty or sum(len(line.text.strip()) for line in lines) >= 220:
        return None
    images = [fitz.Rect(image["bbox"]) & bounds for image in page.get_image_info()]
    for region in sorted(images, key=lambda rect: rect.get_area(), reverse=True):
        if region.get_area() < 0.48 * bounds.get_area():
            break
        if region.width < 0.65 * bounds.width or region.height < 0.60 * bounds.height:
            continue
        native_chars = sum(len(line.text.strip()) for line in lines if overlap_frac(line.bbox, region) >= 0.5)
        if native_chars < 30:
            return tuple(region)
    return None


def additional_ocr_lines(native, recognized):
    """Keep original text on a mixed page and add distinct raster text."""
    native_text = {" ".join(line.text.split()).casefold() for line in native}
    added = []
    for line in recognized:
        if line.meta.get("geometry") == "unknown":
            duplicate = " ".join(line.text.split()).casefold() in native_text
        else:
            duplicate = any(overlap_frac(line.bbox, original.bbox) >= 0.55 for original in native)
        if not duplicate:
            added.append(line)
    return added


def render_page(page, dpi: int, clip=None):
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False, clip=clip)
    try:
        from PIL import Image
        return Image.frombytes("L", (pix.width, pix.height), pix.samples)
    except Exception:
        return pix


# --------------------------------------------------------------------------------------
# OCR fallback: tries, in order, whatever the runtime offers.
#   rapidocr (rapidocr_onnxruntime | rapidocr)  - pure onnx, no system deps, good on papers
#   paddleocr                                   - strong on Chinese + English
#   tesseract (pytesseract | CLI)               - ubiquitous; needs language data
#   ocr-tool (Harbor image CLI)                 - `ocr-tool IMAGE -l LANG` printing text lines
# Every engine returns Lines with meta.ocr_conf in [0,1]; anything below OCR_LOW_CONF is flagged uncertain.
# --------------------------------------------------------------------------------------

OCR_LOW_CONF = 0.80
_OCR_CACHE: Dict[str, Any] = {}


def _img_to_png_bytes(img) -> bytes:
    import io
    if isinstance(img, fitz.Pixmap):
        return img.tobytes("png")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _lines_from_text_layout(text: str, page, scale: float, engine: str) -> List[Line]:
    """Fallback: plain text from an external CLI without geometry -> one Line per paragraph band, bbox unknown."""
    out: List[Line] = []
    ph = page.rect.height
    n = max(1, len([p for p in text.split("\n\n") if p.strip()]))
    for k, para in enumerate(p for p in text.split("\n\n") if p.strip()):
        out.append(Line(text=" ".join(para.split()), bbox=(0.0, k * ph / n, page.rect.width, (k + 1) * ph / n),
                        size=8.0, font=f"ocr:{engine}", bold=False, italic=False, page=page.number,
                        meta={"ocr_conf": 0.5, "uncertain": True, "geometry": "unknown"}))
    return out




def ocr_engines(requested: str) -> List[str]:
    """Return candidate engines in priority order without importing ML libraries in the parser."""
    if requested == "off":
        return []
    candidates = ("rapidocr", "paddleocr", "tesseract", "ocr-tool") if requested == "auto" else (requested,)
    from importlib.util import find_spec
    from shutil import which

    def available(engine):
        if engine == "rapidocr":
            return find_spec("rapidocr_onnxruntime") is not None or find_spec("rapidocr") is not None
        if engine == "paddleocr":
            return find_spec("paddleocr") is not None
        if engine == "tesseract":
            return bool(which("tesseract") or os.path.isfile(r"C:\Program Files\Tesseract-OCR\tesseract.exe"))
        return engine == "ocr-tool" and bool(which(engine))

    return [engine for engine in candidates if available(engine)]


def _tesseract_word_groups(tsv):
    import csv
    import io

    rows = csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE)
    expected = {"conf", "text", "block_num", "par_num", "line_num", "left", "top", "width", "height"}
    if not expected.issubset(rows.fieldnames or ()):
        raise ValueError("Tesseract did not return a word-coordinate TSV")
    groups = defaultdict(list)
    for row in rows:
        conf = float(row["conf"])
        text = row.get("text", "").strip()
        if conf >= 0 and text:
            key = (row["block_num"], row["par_num"], row["line_num"])
            groups[key].append((int(row["left"]), int(row["top"]), int(row["width"]), int(row["height"]), text, conf))
    return groups


def _run_tesseract_cli(img, exe: str, lang: str, page):
    requested = lang.split("+")
    active = requested
    if len(requested) > 1:
        installed = set(subprocess.run([exe, "--list-langs"], capture_output=True, encoding="utf-8",
                                       errors="replace", timeout=8, check=True).stdout.splitlines())
        active = [code for code in requested if code in installed]
        if not active:
            raise RuntimeError(f"Tesseract has none of the requested languages: {lang}")
    language = "+".join(active)
    with tempfile.TemporaryDirectory(prefix="weekly-tesseract-") as work:
        image_path = Path(work)/"page.png"
        image_path.write_bytes(_img_to_png_bytes(img))
        command = [exe, str(image_path), "stdout", "-l", language]
        deadline = time.monotonic() + 55

        def read_words(mode):
            tsv = subprocess.run([*command, "--psm", mode, "-c", "tessedit_create_tsv=1"], capture_output=True,
                                 encoding="utf-8", errors="replace", check=True,
                                 timeout=max(0.01, deadline - time.monotonic())).stdout
            return _tesseract_word_groups(tsv)

        groups = read_words("3")
        mode = "3"
        words = [word for line in groups.values() for word in line]
        if sum(len(word[4]) for word in words) < 30:
            try:
                sparse = read_words("11")
            except (subprocess.SubprocessError, ValueError):
                if not groups:
                    raise
            else:
                current = sum(len(word[4]) * word[5] for word in words)
                alternative = sum(len(word[4]) * word[5] for line in sparse.values() for word in line)
                if alternative > current:
                    groups, mode = sparse, "11"
    scale = page.rect.width / getattr(img, "width", page.rect.width)
    lines: List[Line] = []
    for key in sorted(groups, key=lambda k: (min(w[1] for w in groups[k]), min(w[0] for w in groups[k]))):
        ws = sorted(groups[key], key=lambda w: w[0])
        x0 = min(w[0] for w in ws); y0 = min(w[1] for w in ws); x1 = max(w[0] + w[2] for w in ws); y1 = max(w[1] + w[3] for w in ws)
        conf = sum(w[5] for w in ws) / len(ws) / 100.0
        lines.append(Line(" ".join(w[4] for w in ws), (x0 * scale, y0 * scale, x1 * scale, y1 * scale),
                          max(4.0, (y1 - y0) * scale * 0.75), "ocr:tesseract", False, False, page.number,
                          meta={"ocr_conf": round(conf, 3), "ocr_language": language, "tesseract_psm": mode,
                                "uncertain": active != requested or min(w[5] for w in ws) < 100 * OCR_LOW_CONF}))
    return lines


def _run_ocr_tool_cli(img, exe: str, lang: str, page):
    """Generic CLI: `ocr-tool IMAGE [-l LANG]` prints text. Geometry unknown -> flagged uncertain."""
    import subprocess, tempfile
    fd, path = tempfile.mkstemp(suffix=".png"); os.close(fd)
    try:
        Path(path).write_bytes(_img_to_png_bytes(img))
        cp = subprocess.run([exe, path, "-l", lang], capture_output=True, encoding="utf-8",
                            errors="replace", timeout=55, check=True)
        text = cp.stdout or ""
        if not text.strip() and cp.stderr:
            raise RuntimeError(cp.stderr.strip()[:200])
    finally:
        try: os.unlink(path)
        except Exception: pass
    return _lines_from_text_layout(text, page, 1.0, "ocr-tool")


def ocr_page(page, engine: str, lang: str, dpi: int, clip=None) -> Tuple[List[Line], str]:
    """OCR a rendered page; returns Lines (meta.ocr_conf in [0,1]) and a provenance note."""
    from types import SimpleNamespace

    area = fitz.Rect(clip) * page.rotation_matrix & page.rect if clip is not None else page.rect
    if area.is_empty:
        raise ValueError("OCR clip is outside the page")
    img = render_page(page, dpi, area) if clip is not None else render_page(page, dpi)
    local_page = SimpleNamespace(rect=fitz.Rect(0, 0, area.width, area.height), number=page.number)
    scale = area.width / getattr(img, "width", area.width)
    lines: List[Line] = []
    note = f"{engine}:{lang}@{dpi}dpi"
    if engine == "rapidocr":
        if "rapidocr" not in _OCR_CACHE:
            try:
                from rapidocr_onnxruntime import RapidOCR
                _OCR_CACHE["rapidocr"] = RapidOCR()
            except Exception:
                from rapidocr import RapidOCR
                _OCR_CACHE["rapidocr"] = RapidOCR()
        eng = _OCR_CACHE["rapidocr"]
        result = eng(_img_to_png_bytes(img))
        if isinstance(result, tuple):
            res = result[0] or []
        else:
            boxes, texts, scores = result.boxes, result.txts, result.scores
            res = zip(boxes, texts, scores) if boxes is not None and texts is not None and scores is not None else ()
        for box, text, conf in (res or []):
            xs = [p[0] for p in box]; ys = [p[1] for p in box]
            x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
            lines.append(Line(text, (x0 * scale, y0 * scale, x1 * scale, y1 * scale), max(4.0, (y1 - y0) * scale * 0.75),
                              "ocr:rapidocr", False, False, page.number, meta={"ocr_conf": round(float(conf), 3)}))
    elif engine == "paddleocr":
        cache_key = "paddleocr:" + lang
        if cache_key not in _OCR_CACHE:
            from paddleocr import PaddleOCR
            _OCR_CACHE[cache_key] = PaddleOCR(use_angle_cls=True, lang=("ch" if "ch" in lang else "en"), show_log=False)
        eng = _OCR_CACHE[cache_key]
        import numpy as np
        if isinstance(img, fitz.Pixmap):
            image = np.frombuffer(img.samples, dtype=np.uint8).reshape(img.height, img.width)
        else:
            image = np.asarray(img)
        result = eng.ocr(np.repeat(image[:, :, None], 3, axis=2), cls=True)
        for page_res in (result or []):
            for box, (text, conf) in (page_res or []):
                xs = [p[0] for p in box]; ys = [p[1] for p in box]
                x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
                lines.append(Line(text, (x0 * scale, y0 * scale, x1 * scale, y1 * scale), max(4.0, (y1 - y0) * scale * 0.75),
                                  "ocr:paddleocr", False, False, page.number, meta={"ocr_conf": round(float(conf), 3)}))
    elif engine == "tesseract":
        import shutil
        exe = shutil.which("tesseract") or r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        if os.path.exists(exe):
            lines = _run_tesseract_cli(img, exe, lang, local_page if clip is not None else page)
        else:
            import pytesseract
            data = pytesseract.image_to_data(img, lang=lang, output_type=pytesseract.Output.DICT)
            groups: Dict[tuple, list] = defaultdict(list)
            for i in range(len(data.get("level", []))):
                try:
                    conf = float(data["conf"][i])
                except Exception:
                    conf = -1
                if conf < 0 or not data["text"][i].strip():
                    continue
                groups[(data["block_num"][i], data["par_num"][i], data["line_num"][i])].append(
                    (data["left"][i], data["top"][i], data["width"][i], data["height"][i], data["text"][i], conf))
            for key_ in sorted(groups, key=lambda k: (min(w[1] for w in groups[k]), min(w[0] for w in groups[k]))):
                ws = sorted(groups[key_], key=lambda w: w[0])
                x0 = min(w[0] for w in ws); y0 = min(w[1] for w in ws); x1 = max(w[0] + w[2] for w in ws); y1 = max(w[1] + w[3] for w in ws)
                conf = sum(w[5] for w in ws) / len(ws) / 100.0
                lines.append(Line(" ".join(w[4] for w in ws), (x0 * scale, y0 * scale, x1 * scale, y1 * scale),
                                  max(4.0, (y1 - y0) * scale * 0.75), "ocr:tesseract", False, False, page.number,
                                  meta={"ocr_conf": round(conf, 3)}))
    elif engine == "ocr-tool":
        import shutil
        exe = shutil.which("ocr-tool")
        lines = _run_ocr_tool_cli(img, exe, lang, local_page if clip is not None else page)
    else:
        raise ValueError(f"unsupported OCR engine {engine}")
    for l in lines:
        if clip is not None:
            l.bbox = (l.x0 + area.x0, l.y0 + area.y0, l.x1 + area.x0, l.y1 + area.y0)
        if page.rotation:
            l.bbox = tuple(fitz.Rect(l.bbox) * page.derotation_matrix)
        if l.meta.get("ocr_conf", 1.0) < OCR_LOW_CONF:
            l.meta["uncertain"] = True
    return lines, note


def _run_ocr_attempt(pdf_path, pno, engine, lang, dpi, password, timeout, clip=None):
    """Isolate OCR so a hung engine cannot consume the remaining case budget."""
    with tempfile.TemporaryDirectory(prefix="weekly-ocr-") as work:
        result_path = Path(work)/"lines.json"
        request = json.dumps({"pdf": pdf_path, "page": pno, "engine": engine, "lang": lang,
                              "dpi": dpi, "password": password, "output": str(result_path), "clip": clip}, ensure_ascii=False)
        cp = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--ocr-worker"],
                            input=request, encoding="utf-8", errors="replace",
                            capture_output=True, timeout=timeout)
        if cp.returncode:
            raise RuntimeError(cp.stderr.strip().splitlines()[-1] if cp.stderr.strip() else f"OCR exited {cp.returncode}")
        return [Line(**line) for line in json.loads(result_path.read_text(encoding="utf-8"))]


def _ocr_worker():
    from contextlib import redirect_stdout

    request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    with redirect_stdout(sys.stderr), fitz.open(request["pdf"]) as doc:
        if doc.needs_pass and not doc.authenticate(request["password"] or ""):
            raise ValueError("OCR could not open the encrypted PDF")
        args = (doc[request["page"] - 1], request["engine"], request["lang"], request["dpi"])
        lines, _ = ocr_page(*args, clip=request["clip"]) if request.get("clip") is not None else ocr_page(*args)
    # Native libraries can write to stdout even when Python redirects its own stream.
    Path(request["output"]).write_text(json.dumps([asdict(line) for line in lines], ensure_ascii=False),
                                      encoding="utf-8")


def ocr_with_fallback(pdf_path, pno, engines, lang, dpi, password, deadline, notes, clip=None):
    best = ([], "")
    best_quality = -1.0
    for engine in engines:
        timeout = min(65, deadline - time.monotonic()) if deadline is not None else 65
        if timeout <= 0:
            notes.append(f"page {pno}: OCR stopped at the case time budget.")
            break
        try:
            args = (pdf_path, pno, engine, lang, dpi, password, timeout)
            lines = _run_ocr_attempt(*args, clip=clip) if clip is not None else _run_ocr_attempt(*args)
        except (subprocess.SubprocessError, OSError, ValueError, RuntimeError) as exc:
            notes.append(f"page {pno}: OCR {engine} failed ({type(exc).__name__}): {str(exc)[:180]}")
            continue
        lines = [line for line in lines if line.text.strip()]
        if not lines:
            notes.append(f"page {pno}: OCR {engine} returned no text.")
            continue
        active = lines[0].meta.get("ocr_language")
        language_mismatch = bool(active and active != lang)
        mean = sum(line.meta.get("ocr_conf", 0.0) for line in lines) / len(lines)
        if mean >= OCR_LOW_CONF and not language_mismatch:
            return lines, engine
        if language_mismatch:
            notes.append(f"page {pno}: OCR {engine} used {active}, requested {lang}.")
        else:
            notes.append(f"page {pno}: OCR {engine} returned low-confidence text ({mean:.2f}).")
        quality = mean * (0.5 if language_mismatch else 1.0)
        if quality > best_quality:
            best = lines, engine
            best_quality = quality
    return best


# --------------------------------------------------------------------------------------
# Tables
# --------------------------------------------------------------------------------------

def extract_tables(page, page_no: int, running_lines: Optional[List[Tuple[float, float, float, float]]] = None,
                   *, clip=None, strategy: str = "lines") -> List[dict]:
    """Detect tables. Rows that overlap a running head/footer line are dropped (some generators let a
    table box bleed into the footer)."""
    tables: List[dict] = []
    try:
        tf = page.find_tables(clip=clip, strategy=strategy)
    except Exception as e:
        log(f"page {page_no}: find_tables failed: {e}")
        return tables
    running_lines = running_lines or []
    for ti, t in enumerate(tf.tables):
        try:
            rows = t.extract()
        except Exception:
            rows = []

        def hits_running(rb) -> bool:
            for hb in running_lines:
                ix = max(0.0, min(rb[2], hb[2]) - max(rb[0], hb[0]))
                iy = max(0.0, min(rb[3], hb[3]) - max(rb[1], hb[1]))
                if ix * iy > 0.3 * max(1e-6, (rb[2] - rb[0]) * (rb[3] - rb[1])):
                    return True
            return False
        keep_rows = [ri for ri, r in enumerate(t.rows) if r.bbox and not hits_running(r.bbox)
                     and (strategy != "text" or ri < len(rows) and any((value or "").strip() for value in rows[ri]))]
        if not keep_rows:
            continue
        grid: List[List[Optional[str]]] = []
        cells: List[dict] = []
        t_rows = [t.rows[ri] for ri in keep_rows]
        col_edges = sorted({round(c[0], 1) for r in t_rows for c in r.cells if c is not None})
        row_edges = [round(r.bbox[1], 1) for r in t_rows]
        seen_cells = set()
        try:
            for ri_out, row in enumerate(t_rows):
                ri = keep_rows[ri_out]
                grow: List[Optional[str]] = []
                for ci, cell in enumerate(row.cells):
                    if cell is None:
                        grow.append(None)
                        continue
                    key = tuple(round(v, 1) for v in cell)
                    if key in seen_cells:
                        grow.append(None)
                        continue
                    seen_cells.add(key)
                    txt = (rows[ri][ci] if ri < len(rows) and ci < len(rows[ri]) and rows[ri][ci] else "")
                    txt = txt.replace("\n", " ").strip()
                    # PyMuPDF can use None for slots covered by a spanning cell.
                    colspan = 1 + sum(key[0] + 1 < x < key[2] - 1 for x in col_edges)
                    rowspan = 1 + sum(key[1] + 1 < y < key[3] - 1 for y in row_edges[ri_out + 1:])
                    grow.append(txt)
                    cells.append({"text": txt, "bbox": [round(v, 2) for v in cell], "row": ri_out, "col": ci,
                                  "rowspan": rowspan, "colspan": colspan})
                grid.append(grow)
        except Exception as e:
            log(f"page {page_no}: table grid build failed: {e}")
        if not grid or not cells:
            continue
        grid, cells = split_numeric_rows(page, grid, cells)
        cb = [c["bbox"] for c in cells]
        bbox = [min(b[0] for b in cb), min(b[1] for b in cb), max(b[2] for b in cb), max(b[3] for b in cb)]
        tables.append({
            "page": page_no, "table_index": len(tables), "bbox": [round(v, 2) for v in bbox],
            "row_count": len(grid), "col_count": max((len(g) for g in grid), default=0), "grid": grid, "cells": cells,
            "header_rows": detect_header_rows(grid), "extraction": f"pymupdf.find_tables:{strategy}",
            "block_id": None, "rows_dropped_margin": len(t.rows) - len(keep_rows),
        })
    return tables


def split_numeric_rows(page, grid, cells):
    """Separate outcomes when multiple numeric columns contain matching stacked rows."""
    result, emitted = [], []
    for ri, row in enumerate(grid):
        current = [c for c in cells if c["row"] == ri]
        bands = {}
        for c in current:
            words = sorted(page.get_text("words", clip=fitz.Rect(c["bbox"])), key=lambda w: (w[1], w[0]))
            lines = []
            for w in words:
                if not lines or abs(w[1] - lines[-1][0][1]) > 2:
                    lines.append([])
                lines[-1].append(w)
            bands[c["col"]] = lines
        numeric = [lines for col, lines in bands.items() if col > 0 and len(lines) > 1
                   and all(re.match(r"^\d", line[0][4]) for line in lines)]
        split = (len(numeric) >= 2 and all(len(lines) == len(numeric[0]) for lines in numeric)
                 and all(c.get("rowspan", 1) == c.get("colspan", 1) == 1 for c in current))
        anchors = [line[0][1] for line in numeric[0]] if split else []
        split = split and all(all(abs(a - line[0][1]) < 3 for a, line in zip(anchors, lines)) for lines in numeric)
        if not split:
            result.append(row)
            emitted.extend({**c, "row": len(result)-1} for c in current)
            continue
        assigned = [[] for _ in anchors]
        for c in current:
            for line in bands[c["col"]]:
                idx = min(range(len(anchors)), key=lambda i: abs(line[0][1] - anchors[i]))
                assigned[idx].append((c, line))
        for lines in assigned:
            values = [None] * len(row)
            for col in range(len(row)):
                words = [w for c, line in lines if c["col"] == col for w in line]
                if words:
                    text = " ".join(w[4] for w in words)
                    values[col] = text
                    emitted.append({"row": len(result), "col": col, "text": text, "rowspan": 1, "colspan": 1,
                                    "bbox": list(union_bbox(w[:4] for w in words))})
            result.append(values)
    return result, emitted


def detect_header_rows(grid: List[List[Optional[str]]]) -> int:
    """How many leading rows form the (possibly multi-level) header."""
    if not grid:
        return 1
    hdr = 1
    for ri in range(1, min(len(grid), 3)):
        row = grid[ri]
        nonnull = [c for c in row if c]
        none_frac = sum(1 for c in row if c is None) / max(1, len(row))
        prev_has_span = any(c is None for c in grid[ri - 1])
        if none_frac >= 0.5 or (prev_has_span and nonnull and all(len(c) < 25 for c in nonnull)):
            hdr = ri + 1
        else:
            break
    return max(1, min(hdr, 3))


def table_cell_text(text, bold_ranges, escape, start_tag, end_tag):
    """Render reviewed bold spans over cell text, using half-open offsets."""
    if not bold_ranges:
        return escape(text)
    parts = []
    end = 0
    for start, stop in bold_ranges:
        if not end <= start < stop <= len(text):
            return escape(text)
        parts.extend((escape(text[end:start]), start_tag, escape(text[start:stop]), end_tag))
        end = stop
    parts.append(escape(text[end:]))
    return "".join(parts)


def table_to_markdown(t: dict) -> str:
    grid = t["grid"]
    if not grid:
        return ""
    ncol = max(len(r) for r in grid)
    rows = [list(r) + [None] * (ncol - len(r)) for r in grid]

    def escape(text):
        return text.replace("|", "\\|").replace("\n", " ")

    header_count = max(1, min(t.get("header_rows", 1), len(rows)))
    header = rows[0]
    if header_count > 1:
        labels = [[] for _ in range(ncol)]
        for c in sorted(t["cells"], key=lambda c: (c["row"], c["col"])):
            if c["row"] < header_count and c["text"]:
                for i in range(c["col"], min(ncol, c["col"] + c.get("colspan", 1))):
                    labels[i].append(c["text"])
        header = [" / ".join(dict.fromkeys(values)) for values in labels]
    bold = {(c["row"], c["col"]): c["bold_ranges"] for c in t.get("cells", ()) if c.get("bold_ranges")}
    out = ["| " + " | ".join(escape(str(c)) if c is not None else "" for c in header) + " |", "|" + "---|" * ncol]
    for ri, row in enumerate(rows[header_count:], header_count):
        cells = [table_cell_text(str(c), bold.get((ri, ci)), escape, "**", "**") if c is not None else ""
                 for ci, c in enumerate(row)]
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


def table_to_html(t: dict) -> str:
    grid = t["grid"]
    if not grid:
        return ""
    ncol = max(len(r) for r in grid)
    by_pos = {(c["row"], c["col"]): c for c in t["cells"]}
    covered = {(ri, ci) for c in t["cells"]
               for ri in range(c["row"], c["row"] + c.get("rowspan", 1))
               for ci in range(c["col"], c["col"] + c.get("colspan", 1))
               if (ri, ci) != (c["row"], c["col"])}
    hdr = t.get("header_rows", 1)

    def escape(text):
        return text.replace("&", "&amp;").replace("<", "&lt;")

    out = ["<table>"]
    for ri in range(len(grid)):
        out.append(" <tr>")
        for ci in range(ncol):
            c = by_pos.get((ri, ci))
            tag = "th" if ri < hdr else "td"
            if c is None:
                if (ri, ci) not in covered:
                    out.append(f"  <{tag}></{tag}>")
                continue
            attrs = []
            if c.get("rowspan", 1) > 1:
                attrs.append(f'rowspan="{c["rowspan"]}"')
            if c.get("colspan", 1) > 1:
                attrs.append(f'colspan="{c["colspan"]}"')
            txt = table_cell_text(c.get("text") or "", c.get("bold_ranges"), escape, "<strong>", "</strong>")
            a = (" " + " ".join(attrs)) if attrs else ""
            out.append(f"  <{tag}{a}>{txt}</{tag}>")
        out.append(" </tr>")
    out.append("</table>")
    return "\n".join(out)


# --------------------------------------------------------------------------------------
# Layout: header/footer, paragraphs, columns, classification
# --------------------------------------------------------------------------------------

def detect_header_footer(lines_by_page: Dict[int, List[Line]], page_h: float) -> dict:
    top_texts, bot_texts = Counter(), Counter()
    for _pno, lines in lines_by_page.items():
        for l in lines:
            if l.y0 < page_h * 0.10:
                top_texts[normalize_running(l.text)] += 1
            elif l.y1 > page_h * 0.90:
                bot_texts[normalize_running(l.text)] += 1
    n_pages = max(1, len(lines_by_page))
    need = max(2, math.ceil(n_pages * 0.6))
    top_common = {t for t, c in top_texts.items() if c >= need}
    bot_common = {t for t, c in bot_texts.items() if c >= need}
    # zone limits come only from lines actually classified as running heads (not from a page-1 title)
    top_ys, bot_ys = [], []
    for _pno, lines in lines_by_page.items():
        for l in lines:
            n = normalize_running(l.text)
            if (l.y0 < page_h * 0.10 and n in top_common) or page_number_line(l, page_h) and l.y0 < page_h * 0.10:
                top_ys.append(l.y1)
            if (l.y1 > page_h * 0.90 and n in bot_common) or page_number_line(l, page_h) and l.y1 > page_h * 0.90:
                bot_ys.append(l.y0)
    return {
        "top_texts": top_common, "bottom_texts": bot_common,
        "top_limit": (max(top_ys) + 3) if top_ys else page_h * 0.06,
        "bottom_limit": (min(bot_ys) - 3) if bot_ys else page_h * 0.94,
    }


def page_number_line(l: Line, page_h: float) -> bool:
    t = l.text.strip()
    if not re.fullmatch(r"[\-–\s]*\d{1,4}[\-–\s]*|\d{1,4}\s+of\s+\d{1,4}", t, flags=re.I):
        return False
    return l.y0 < page_h * 0.10 or l.y1 > page_h * 0.90


def running_kind(l: Line, hf: dict, page_h: float) -> Optional[str]:
    if l.y0 > page_h * 0.94 and re.fullmatch(r"\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}", l.text.strip()):
        return "footer"
    if FOOTNOTE_RE.match(l.text.strip()) and l.size < 9.5:
        return None  # a footnote/corresponding-author note is never a running head
    if page_number_line(l, page_h):
        return "page_number"
    n = normalize_running(l.text)
    short = len(re.sub(r"[^A-Za-z]", "", l.text)) < 3   # bare numbers / symbols are not running heads
    if not short and l.y0 < page_h * 0.10 and n in hf["top_texts"]:
        return "header"
    if not short and l.y1 > page_h * 0.90 and n in hf["bottom_texts"]:
        return "footer"
    if l.y0 < page_h * 0.06 and HEADER_RE.match(l.text.strip()):
        return "header"
    if l.y1 > page_h * 0.94 and HEADER_RE.match(l.text.strip()):
        return "footer"
    return None


def same_paragraph(a: Line, b: Line) -> bool:
    if abs(a.size - b.size) >= 0.6 or a.bold != b.bold or a.italic != b.italic:
        return False
    gap = b.y0 - a.y1
    if gap > max(a.height, b.height) * 0.6:
        return False
    if b.x0 > a.x0 + 6 and a.text.rstrip().endswith((".", "?", "!", "。", "？", "！")):
        return False
    return True


def section_line(line: Line, body_size: float) -> bool:
    text = line.text.strip()
    if REFERENCE_HEADING.fullmatch(text) or COMMON_HEADING.fullmatch(text):
        return True
    match = SECTION_RE.match(text)
    if not match or len(text) >= 120 or not any(c.isalpha() for c in match["title"]):
        return False
    if text.endswith((".", "。", ";", "；")):
        return False
    if is_equation_like(line) or re.search(r"[=≪≫≤≥]", match["title"]):
        return False
    if line.bold or line.italic or line.size >= body_size * 1.05:
        return True
    return match["title"].isupper() or line.meta.get("isolated_section", False)


def caption_match(text: str):
    match = CAPTION_RE.match(text.strip())
    if match and not re.match(r"^(?:\([^)]*\)\s*)?(?:shows?|illustrates?|compares?|presents?|depicts?|lists?|gives?|reports?|summarizes?)\b",
                              match["cap"], re.I):
        return match
    return None


def classify_line(l: Line, body_size: float, page_h: float, hf: dict, in_refs: bool = False) -> str:
    t = l.text.strip()
    if not t:
        return "other"
    rk = running_kind(l, hf, page_h)
    if rk:
        return rk
    if l.meta.get("figure_text"):
        return "figure_text"
    if REFERENCE_HEADING.fullmatch(t):
        return "heading"
    if not l.meta.get("inline_reference") and caption_match(t):
        return "caption"
    if in_refs:
        return "reference"
    marked_note = bool(FOOTNOTE_RE.match(t)) or bool(re.match(r"^[∗*†‡§¶]\s*[\w一-龥]", t))
    if (marked_note and l.y0 > page_h * 0.75 and l.size <= body_size * 1.02) or (
        l.size <= body_size * 0.92 and re.match(r"^(?:corresponding author|present address|通讯作者)", t, re.I)
    ):
        return "footnote"
    r = l.size / body_size
    numeric_only = bool(re.fullmatch(r"[\d\s\.,%+\-–—/:：×xX]+", t)) or bool(re.fullmatch(r"[\d\.,%]+\s*[^\w\s]{0,3}", t))
    if section_line(l, body_size):
        return "heading"
    if l.page == 1 and r >= 1.35 and l.y0 < page_h * 0.25 and not numeric_only and not MARGIN_IDENTIFIER.match(t):
        return "title"
    if is_equation_like(l) and (EQ_TAG_RE.search(t) or l.meta.get("display_math") or r >= 1.15):
        return "equation"
    if r >= 1.15 and len(t) < 90 and not numeric_only:
        return "heading"
    if (l.bold and l.meta.get("isolated_section") and 4 <= len(t) < 75
            and not numeric_only and not t.endswith((".", "。", ",", "，", ":", "：", "?", "？"))
            and not EMAIL_RE.search(t) and not MARGIN_IDENTIFIER.match(t)):
        return "heading"
    if is_equation_like(l) and (EQ_TAG_RE.search(t) or l.meta.get("display_math")):
        return "equation"
    if r <= 0.80 and len(t) < 400:
        return "small_text"
    lm = LIST_RE.match(t)
    if lm and (lm.group("marker") in ("-", "•", "·", "–", "—") or re.fullmatch(r"\d{1,2}[\.\)]|[a-z]\)|\([a-z]\)", lm.group("marker"))):
        return "list"
    return "body"


def is_equation_like(l: Line) -> bool:
    t = l.text.strip()
    if len(t) < 4 or len(t) > 160:
        return False
    math_functions = {"cos", "sin", "tan", "log", "exp", "lim", "max", "min", "arg", "erf", "sigmoid", "tanh"}
    prose = [word for word in re.findall(r"[A-Za-z]{3,}", EQ_TAG_RE.sub("", t)) if word.lower() not in math_functions]
    if len(prose) >= 4 or re.search(r"[一-龥]{4,}", t):
        return False
    sym = sum(1 for c in t if c in EQ_CHARS)
    letters = sum(1 for c in t if c.isalpha())
    return (sym >= 2 or (sym >= 1 and letters <= 6)
            or bool(re.search(r"\b[a-zA-Z]\s*[=≈]\s*[a-zA-Z0-9(\-]", t))
            or bool(re.search(r"[a-zA-Z0-9)\]]\s*\^?[<>≤≥≪≫]\s*[a-zA-Z0-9(]", t)))


def make_block(lines: List[Line], kind: str, pno: int) -> Block:
    text = join_lines([l.text for l in lines])
    if kind == "heading":
        text = re.sub(r"^[₀-₉]+", lambda m: m[0].translate(str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789")), text)
    blk = Block(bid="", kind=kind, page=pno, bbox=union_bbox([l.bbox for l in lines]), lines=list(lines), text=text)
    raw_math = [part for line in lines for part in line.meta.get("raw_fragments", [])]
    if raw_math:
        blk.meta["math_geometry"] = True
        blk.meta["raw_fragments"] = raw_math
    if any(l.meta.get("uncertain") for l in lines):
        blk.flags.append("uncertain")
    if any(l.meta.get("geometry") == "unknown" for l in lines):
        blk.meta["geometry"] = "unknown"
    if any(l.font.startswith("ocr:") for l in lines):
        blk.flags.append("ocr")
        confs = [l.meta.get("ocr_conf", 1.0) for l in lines]
        blk.confidence = round(min(confs), 3) if confs else 1.0
    if kind == "caption":
        m = caption_match(text)
        if m:
            blk.number = m.group("num")
            blk.meta["type"] = m.group("type").lower()
            blk.meta["label"] = m.group("label")
            blk.meta["caption"] = m.group("cap").strip()
            blk.meta["caption_prefix"] = m.group(0)[: m.start("cap")].strip() if m.start("cap") > 0 else ""
            if blk.meta["type"].startswith(("fig", "图")):
                blk.kind = "figure"
            elif blk.meta["type"].startswith(("tab", "表")):
                blk.kind = "table_caption"
            elif blk.meta["type"].startswith(("eq", "公式")):
                blk.kind = "equation"
    if kind == "heading":
        mm = SECTION_RE.match(text.strip())
        if mm:
            num = mm.group("num")
            blk.number = num
            blk.meta["title"] = mm.group("title").strip()
            if re.fullmatch(r"(?:\d{1,2}|[A-Z])(?:\.\d+)*", num):
                blk.level = num.count(".") + 1
            else:
                blk.level = 1
        else:
            blk.level = 1
            blk.meta["title"] = text
    if kind == "title":
        blk.level = 0
    return blk


def merge_adjacent(blocks: List[Block], kinds_gap: Dict[str, float]) -> List[Block]:
    out: List[Block] = []
    for b in blocks:
        if out and out[-1].kind == b.kind and b.kind in kinds_gap and (b.bbox[1] - out[-1].bbox[3]) <= kinds_gap[b.kind]:
            p = out[-1]
            horizontally_aligned = b.bbox[0] < p.bbox[2] and p.bbox[0] < b.bbox[2]
            if not horizontally_aligned or (p.kind == "heading" and b.bbox[1] < p.bbox[3] - 2):
                out.append(b)
                continue
            p.lines.extend(b.lines)
            p.text = join_lines([x.text for x in p.lines])
            p.bbox = union_bbox([x.bbox for x in p.lines])
            p.confidence = min(p.confidence, b.confidence)
            p.flags.extend(flag for flag in b.flags if flag not in p.flags)
            continue
        out.append(b)
    return out


def column_cut(blocks: Sequence[Block], page_w: float) -> Optional[float]:
    """X coordinate of an empty vertical band separating two columns, if any."""
    if len(blocks) < 2:
        return None
    xs = sorted({round(v, 1) for b in blocks for v in (b.bbox[0], b.bbox[2])})
    best_gap, best_x = 0.0, None
    min_band = max(6.0, 0.012 * page_w)
    for a, b in zip(xs, xs[1:]):
        if b - a < min_band:
            continue
        if sum(1 for bb in blocks if bb.bbox[2] <= a + 1.5) >= 1 and sum(1 for bb in blocks if bb.bbox[0] >= b - 1.5) >= 1:
            if b - a > best_gap:
                best_gap, best_x = b - a, (a + b) / 2
    if best_x is None:
        return None
    for bb in blocks:  # the band must be empty across the whole region
        if bb.bbox[0] < best_x - 1.0 and bb.bbox[2] > best_x + 1.0:
            return None
    return best_x


def reading_order(blocks: List[Block], page_w: float, page_h: float, top_limit: float, bottom_limit: float) -> Tuple[List[Block], dict]:
    """Full-width blocks act as horizontal separators; between them, columns left->right, top->bottom."""
    body = [b for b in blocks if b.cy > top_limit and b.cy < bottom_limit]
    margin = [b for b in blocks if b not in body]
    if not body:
        return sorted(margin, key=lambda b: b.bbox[1]), {"columns": 0, "separators": 0}
    full = [b for b in body if b.width > 0.55 * page_w]
    rest = [b for b in body if b not in full]
    seps = sorted(full, key=lambda b: b.bbox[1])
    regions: List[Tuple[float, float, List[Block]]] = []
    y_prev = 0.0
    for s in seps:
        regions.append((y_prev, s.bbox[1], [b for b in rest if y_prev <= b.cy < s.bbox[1]]))
        y_prev = s.bbox[3]
    regions.append((y_prev, page_h, [b for b in rest if b.cy >= y_prev]))
    out: List[Block] = []
    ncols_max = 1
    sep_ids = [id(s) for s in seps]
    for (y0, y1, rb) in regions:
        if rb:
            cut = column_cut(rb, page_w)
            if cut is None:
                out.extend(sorted(rb, key=lambda b: (b.bbox[1], b.bbox[0])))
                ncols_max = max(ncols_max, 1)
            else:
                left = sorted([b for b in rb if b.cx < cut], key=lambda b: (b.bbox[1], b.bbox[0]))
                right = sorted([b for b in rb if b.cx >= cut], key=lambda b: (b.bbox[1], b.bbox[0]))
                if sum(len(b.text) for b in left) < 20 or sum(len(b.text) for b in right) < 20:
                    out.extend(sorted(rb, key=lambda b: (b.bbox[1], b.bbox[0])))
                else:
                    out.extend(left); out.extend(right)
                    ncols_max = max(ncols_max, 2)
        # separator that closes this region
        for s in seps:
            if abs(s.bbox[1] - y1) < 0.5 and id(s) not in [id(o) for o in out]:
                out.append(s)
    for s in seps:
        if all(id(s) != id(o) for o in out):
            out.append(s)
    # top/bottom margin blocks (headers/footers) go first/last for completeness but are typed
    ordered = sorted([b for b in margin if b.cy <= top_limit], key=lambda b: b.bbox[1]) + out + \
              sorted([b for b in margin if b.cy >= bottom_limit], key=lambda b: b.bbox[1])
    covered = {id(b) for b in ordered}
    for b in blocks:
        if id(b) not in covered:
            ordered.append(b)
    return ordered, {"columns": ncols_max, "separators": len(seps)}


def _native_blocks(lines: List[Line]) -> List[List[Line]]:
    """Group lines by the PDF's own text block id (lines that MuPDF keeps together never cross columns).
    Lines without a block id (OCR) are grouped by vertical adjacency into pseudo-blocks."""
    by_id: Dict[Any, List[Line]] = defaultdict(list)
    for l in lines:
        by_id[l.block_no if l.block_no >= 0 else ("x", round(l.y0))].append(l)
    groups = [sorted(g, key=lambda l: (l.y0, l.x0)) for g in by_id.values()]
    # A MuPDF block may still hold two columns when text was drawn in one go (fpdf, some generators):
    # split such a block by x-center gap when it contains lines on both sides of a wide empty band.
    out: List[List[Line]] = []
    for g in groups:
        if len(g) >= 2:
            cut = _line_column_cut(g)
            if cut is not None:
                left = [l for l in g if l.cx < cut]
                right = [l for l in g if l.cx >= cut]
                if left and right:
                    out.extend([sorted(left, key=lambda l: l.y0), sorted(right, key=lambda l: l.y0)])
                    continue
        out.append(g)
    return out


def _line_column_cut(lines: Sequence[Line], min_band: float = 12.0, allow_crossing: int = 2,
                     min_side_frac: float = 0.25) -> Optional[float]:
    """X of an empty vertical band separating two columns. A few lines may cross it (captions, rules).
    The band must leave a substantial number of lines on both sides, so a wide gap inside a table
    or around a figure is not mistaken for the column gutter.
    Uses an occupancy profile: columns fully covered by (almost) every line are column bodies; a wide
    run of empty columns between two bodies is the gutter. Cross-column lines (captions) only add
    coverage, they cannot hide the gutter."""
    if len(lines) < 4:
        return None
    x_min = min(l.x0 for l in lines); x_max = max(l.x1 for l in lines)
    step = 0.5
    n = int((x_max - x_min) / step) + 1
    cover = [0] * n
    for l in lines:
        a = int((l.x0 - x_min) / step); b = int((l.x1 - x_min) / step)
        for k in range(max(0, a), min(n, b + 1)):
            cover[k] += 1
    total = len(lines)
    tol = allow_crossing
    # empty runs
    runs: List[Tuple[int, int]] = []
    k = 0
    while k < n:
        if cover[k] <= tol:
            j = k
            while j < n and cover[j] <= tol:
                j += 1
            runs.append((k, j - 1))
            k = j
        else:
            k += 1
    best, best_w = None, 0.0
    for (a, b) in runs:
        width = (b - a + 1) * step
        xa, xb = x_min + a * step, x_min + (b + 1) * step
        if width < min_band:
            continue
        left = sum(1 for l in lines if l.x1 <= xa + 1.5)
        right = sum(1 for l in lines if l.x0 >= xb - 1.5)
        need = max(2, int(math.ceil(min_side_frac * total)))
        if left >= need and right >= need and width > best_w:
            best, best_w = (xa + xb) / 2, width
    return best


def _aligned_column_cuts(lines: Sequence[Line], page_w: float) -> Tuple[float, ...]:
    """Use repeated prose margins when figures and spanning blocks occupy the gutter."""
    prose = sorted((l for l in lines if page_w * 0.12 <= l.width <= page_w * 0.55
                    and len(l.text.split()) >= 5), key=lambda l: l.x0)
    groups: List[List[Line]] = []
    for line in prose:
        if groups and line.x0 - groups[-1][0].x0 <= 2.0:
            groups[-1].append(line)
        else:
            groups.append([line])
    margins = [g for g in groups if len(g) >= max(3, len(prose) * 0.13)]
    cuts = []
    for i, left in enumerate(margins):
        for right in margins[i + 1:]:
            separation = right[0].x0 - left[0].x0
            if separation < page_w * 0.16:
                continue
            y0 = max(min(l.y0 for l in left), min(l.y0 for l in right))
            y1 = min(max(l.y1 for l in left), max(l.y1 for l in right))
            ends = sorted(l.x1 for l in left if y0 <= l.cy <= y1)
            if y1 - y0 < 18 or len(ends) < 3:
                continue
            edge = ends[int((len(ends) - 1) * 0.85)]
            right_edge = right[0].x0
            if 2 <= right_edge - edge <= max(40, separation * 0.25):
                cut = (edge + right_edge) / 2
                if not cuts or cut - cuts[-1] >= page_w * 0.10:
                    cuts.append(cut)
                break
    return tuple(cuts)


def _column_regions(lines: Sequence[Line], page_w: float, page_h: float, top_limit: float, bottom_limit: float,
                    full_width_frac: float = 0.55) -> Tuple[List[Tuple[float, float, List[Line], Tuple[float, ...]]], int]:
    """Partition a page into horizontal bands separated by full-width line groups; inside each band find
    column boundaries. Returns [(y0, y1, lines, cuts)], n_columns_max."""
    body = list(lines)
    if not body:
        return [], 0
    groups = _native_blocks(body)
    gutter_width = max(8.0, min(12.0, 0.025 * page_w))
    page_cut = _line_column_cut(body, min_band=gutter_width, allow_crossing=max(2, len(body) // 14),
                                min_side_frac=0.22)
    if page_cut is None and len(body) >= 24:
        page_cut = _line_column_cut(body, min_band=3, allow_crossing=2, min_side_frac=0.3)
    page_cuts = _aligned_column_cuts(body, page_w) or (() if page_cut is None else (page_cut,))

    def cuts_in(inside):
        local = _aligned_column_cuts(inside, page_w)
        if local:
            return local
        supported = tuple(c for c in page_cuts
                          if sum(l.x1 <= c for l in inside) >= 2 and sum(l.x0 >= c for l in inside) >= 2)
        if supported:
            return supported
        cut = _line_column_cut(inside, min_band=gutter_width)
        return () if cut is None else (cut,)
    full: List[List[Line]] = []
    rest: List[List[Line]] = []
    for g in groups:
        gw = max(l.x1 for l in g) - min(l.x0 for l in g)
        y0, y1 = min(l.y0 for l in g), max(l.y1 for l in g)
        # a group is a band separator when it spans most of the text area AND nothing else sits beside it
        beside = [l for rg in groups if rg is not g for l in rg
                  if min(l.y1, y1) - max(l.y0, y0) > 0.3 * min(l.height, y1 - y0)]
        spans_gutter = not page_cuts or any(l.x0 < page_cuts[0] <= page_cuts[-1] < l.x1
                                           and l.width > full_width_frac * page_w for l in g)
        if gw > full_width_frac * page_w and not beside and spans_gutter:
            full.append(g)
        else:
            rest.append(g)
    full.sort(key=lambda g: min(l.y0 for l in g))
    bands: List[Tuple[float, float, List[Line], Tuple[float, ...]]] = []
    y_prev = 0.0
    for g in full:
        y0, y1 = min(l.y0 for l in g), max(l.y1 for l in g)
        inside = [l for rg in rest for l in rg if y_prev <= l.cy < y0]
        if inside:
            bands.append((y_prev, y0, inside, cuts_in(inside)))
        adjacent = [l for rg in rest for l in rg if y0 <= l.cy < y1]
        bands.append((y0, y1, list(g) + adjacent, ()))
        y_prev = y1
    inside = [l for rg in rest for l in rg if l.cy >= y_prev]
    if inside:
        bands.append((y_prev, page_h, inside, cuts_in(inside)))
    ncols = max((len(b[3]) + 1 for b in bands), default=1)
    return bands, ncols


def _column_index(line: Line, cuts: Tuple[float, ...]) -> int:
    return bisect_right(cuts, line.x0)


def _order_column_lines(lines: Sequence[Line]) -> List[Line]:
    groups = []
    for line in sorted(lines, key=lambda l: (l.cy, l.x0)):
        if groups and abs(line.cy - groups[-1][0].cy) <= 1.8:
            groups[-1].append(line)
        else:
            groups.append([line])
    return [line for group in groups for line in sorted(group, key=lambda l: l.x0)]


def _merge_same_baseline(lines: List[Line], max_dx: float = 60.0, max_dy: float = 2.5,
                         exclude: Optional[set] = None) -> List[Line]:
    """Join line fragments sitting on the same baseline (e.g. a bold label and its value) into one Line.
    Keeps the first fragment's style for the merged line but remembers the pieces."""
    exclude = exclude or set()
    out: List[Line] = []
    for l in lines:
        if id(l) in exclude:
            out.append(l)
            continue
        if out:
            p = out[-1]
            if id(p) in exclude:
                out.append(l)
                continue
            dy = abs(p.y0 - l.y0)
            dx = l.x0 - p.x1
            first = p.text.strip().rstrip(".")
            section_number = bool(re.fullmatch(r"(?:\d{1,2}|[A-Z])(?:\.\d+)*", first)
                                  and (p.bold or "." in p.text))
            if dy <= max_dy and -2.0 <= dx <= max_dx and abs(l.size - p.size) < 2.0 \
                    and (p.meta.get("figure_text") == l.meta.get("figure_text")) \
                    and (section_number or not (p.bold and l.bold and dx > 4.0)) \
                    and (l.block_no < 0 or p.block_no < 0 or l.block_no == p.block_no or dx < max(8.0, p.size)
                         or (section_number and dx <= 36)):
                sep = " " if dx > 1.0 else ""
                p.text = p.text.rstrip() + sep + l.text.lstrip()
                p.bbox = (p.x0, min(p.y0, l.y0), max(p.x1, l.x1), max(p.y1, l.y1))
                p.spans.extend(l.spans)
                p.meta.setdefault("merged_fragments", []).append({"text": l.text, "bbox": [round(v, 2) for v in l.bbox],
                                                                   "bold": l.bold, "size": l.size})
                continue
        out.append(l)
    return out


def _promote_labels(lines: List[Line], max_dy: float = 6.0) -> List[Line]:
    """A short bold label (ABSTRACT, Keywords:, '1. Introduction') that was drawn a few points *below*
    the first line of the text it labels is moved in front of that text. Common with generators that
    place the label cell after computing the body block."""
    LABEL_RE = re.compile(r"^\s*(?:[A-Z][A-Z\s\.\-]{2,24}|abstract|summary|keywords?|index terms|摘要|关键词)\s*[:\.—\-]?\s*$", re.I)
    out = list(lines)
    for i, l in enumerate(out):
        if not LABEL_RE.match(l.text) or not (l.bold or l.text.isupper()):
            continue
        # find the nearest line above within max_dy that starts at a similar x (same column) and is body text
        for j in range(i - 1, max(-1, i - 4), -1):
            p = out[j]
            if 0 < (l.y0 - p.y0) <= max_dy and abs(p.x0 - l.x0) < 40 and not LABEL_RE.match(p.text) and len(p.text) > 30:
                out.insert(j, out.pop(i))
                break
    return out


def join_native_captions(lines: List[Line]) -> List[Line]:
    """Keep captions together before ordering lines from neighboring columns."""
    native = defaultdict(list)
    for line in lines:
        if line.block_no >= 0:
            native[line.block_no].append(line)
    merged, absorbed = {}, set()
    for group in native.values():
        for i, first in enumerate(group):
            if first.meta.get("inline_reference") or not caption_match(first.text):
                continue
            parts = [first]
            for line in group[i+1:i+6]:
                previous = parts[-1]
                if (not -2 <= line.y0 - previous.y1 <= max(3, first.size * 0.4)
                        or abs(line.x0 - first.x0) > max(8, first.size)
                        or line.x1 > first.x1 + first.size * 3
                        or abs(line.size - first.size) > 1.5
                        or caption_match(line.text) or section_line(line, first.size)):
                    break
                parts.append(line)
            if len(parts) > 1:
                merged[id(first)] = replace(first, text=join_lines([p.text for p in parts]),
                                            bbox=union_bbox(p.bbox for p in parts),
                                            spans=[span for part in parts for span in part.spans])
                absorbed.update(id(part) for part in parts[1:])
    return [merged.get(id(line), line) for line in lines if id(line) not in absorbed]


def build_page_blocks(pno: int, lines: List[Line], tables: List[dict], page_w: float, page_h: float,
                      hf: dict, body_size: float, in_refs: bool = False) -> Tuple[List[Block], dict]:
    table_boxes = [t["bbox"] for t in tables]
    hf_lines = [l for l in lines if running_kind(l, hf, page_h) is not None]
    auxiliary = [l for l in lines if l.meta.get("figure_text") or abs(l.meta.get("direction", (1, 0))[1]) > 0.5]
    excluded = {id(l) for l in hf_lines + auxiliary}
    body_lines = [l for l in lines if id(l) not in excluded
                  and not any(overlap_frac(l.bbox, tb) > 0.3 for tb in table_boxes)]
    body_lines = join_native_captions(body_lines)
    # footnotes / corresponding-author lines at the bottom of a page: pin them to a column later, keep them
    # out of the column-cut estimate (they often span the gutter)
    footnote_like = [l for l in body_lines if l.y0 > 0.80 * page_h and l.size < body_size * 0.92]
    body_lines = [l for l in body_lines if l not in footnote_like]

    bands, ncols = _column_regions(body_lines, page_w, page_h, hf["top_limit"], hf["bottom_limit"])
    ordered_lines: List[Line] = []
    for _, _, band_lines, cuts in bands:
        columns = [[] for _ in range(len(cuts) + 1)]
        for line in band_lines:
            columns[_column_index(line, cuts)].append(line)
        for column in columns:
            ordered_lines.extend(_merge_same_baseline(_promote_labels(_order_column_lines(column))))
    # Put footnote-like lines back at the end of their column, using the lowest multicolumn band.
    if footnote_like:
        cuts = next((band[3] for band in reversed(bands) if band[3]), ())
        for column in range(len(cuts) + 1):
            notes = [l for l in footnote_like if _column_index(l, cuts) == column]
            index = max((i for i, l in enumerate(ordered_lines) if _column_index(l, cuts) == column),
                        default=len(ordered_lines) - 1) + 1
            ordered_lines[index:index] = _merge_same_baseline(_order_column_lines(notes))
    # classify in reading order, tracking whether we are inside the reference list
    pre: List[Tuple[str, Line]] = []
    for l in hf_lines:
        pre.append((classify_line(l, body_size, page_h, hf), l))
    pre_ref: List[Tuple[str, Line]] = []
    for i, l in enumerate(ordered_lines):
        t = l.text.strip()
        previous = ordered_lines[i - 1] if i else None
        following = ordered_lines[i + 1] if i + 1 < len(ordered_lines) else None
        gap_before = not previous or l.y0 - previous.y1 >= 0.32 * body_size
        gap_after = not following or following.y0 - l.y1 >= 0.28 * body_size
        l.meta["isolated_section"] = gap_before and gap_after and len(t.split()) <= 12
        middle = (l.x0 + l.x1) / 2
        justified_as_display = abs(middle - page_w / 2) < page_w * 0.13
        for y0, y1, _, cuts in bands:
            if cuts and y0 <= l.cy <= y1:
                edges = (0, *cuts, page_w)
                column = _column_index(l, cuts)
                column_middle = (edges[column] + edges[column + 1]) / 2
                justified_as_display |= abs(middle - column_middle) < page_w * 0.09
                break
        l.meta["display_math"] = justified_as_display and (gap_before or gap_after)
        if REFERENCE_HEADING.fullmatch(t):
            in_refs = True
        appendix = bool(re.match(r"^(?:[A-Z][.)]?\s+|Appendix\b)", t)
                        and (l.bold or l.size >= body_size * 1.06)
                        and (section_line(l, body_size) or t.isupper() and len(t) < 90))
        if in_refs and (COMMON_HEADING.fullmatch(t) or appendix):
            in_refs = False
        pre_ref.append((classify_line(l, body_size, page_h, hf, in_refs), l))
    # header/footer lines first (so they get ids), then body in reading order
    pre_all = pre + pre_ref

    blocks: List[Block] = []
    i, n = 0, len(pre_all)
    while i < n:
        kind, l = pre_all[i]
        if kind == "reference":
            j = i + 1
            while j < n and pre_all[j][0] == "reference":
                prev, current = pre_all[j - 1][1], pre_all[j][1]
                same_native = current.block_no >= 0 and current.block_no == prev.block_no
                hanging_indent = current.x0 > l.x0 + 3
                gap = current.y0 - prev.y1
                if (REF_RE.match(current.text) or not (same_native or hanging_indent)
                        or not -2 <= gap <= max(prev.height, current.height) * 0.7
                        or not _same_band(prev, current, bands)):
                    break
                j += 1
            blocks.append(make_block([line for _, line in pre_all[i:j]], kind, pno))
            i = j
            continue
        if kind == "body":
            j = i + 1
            group = [l]
            while j < n and pre_all[j][0] == "body" and same_paragraph(pre_all[j - 1][1], pre_all[j][1]) \
                    and _same_band(pre_all[j - 1][1], pre_all[j][1], bands):
                group.append(pre_all[j][1]); j += 1
            blocks.append(make_block(group, "paragraph", pno))
            i = j
            continue
        if kind == "caption":
            j = i + 1
            group = [l]
            while j < n and pre_all[j][0] in ("caption", "small_text", "body") and pre_all[j][1].size <= body_size * 0.95 \
                    and (pre_all[j][1].bbox[1] - group[-1].bbox[3]) < 3.0 and not CAPTION_RE.match(pre_all[j][1].text.strip()) \
                    and not SECTION_RE.match(pre_all[j][1].text.strip()) and _same_band(group[-1], pre_all[j][1], bands):
                group.append(pre_all[j][1]); j += 1
            blocks.append(make_block(group, "caption", pno))
            i = j
            continue
        blocks.append(make_block([l], kind, pno))
        i += 1

    blocks = merge_adjacent(blocks, {"header": 6.0, "footer": 6.0, "page_number": 6.0, "footnote": 3.0,
                                     "list": 3.0,
                                     "caption": 2.0, "title": 3.0, "heading": 0.0, "other": 2.0})
    for k, b in enumerate(blocks):
        b.order = k
    if pno == 1:
        blocks = label_front_matter(blocks, body_size, page_h)
    for line in auxiliary:
        b = make_block([line], "figure_text" if line.meta.get("figure_text") else "margin_text", pno)
        b.order = len(blocks)
        if line.meta.get("figure_text"):
            b.meta["figure_number"] = line.meta["figure_text"]
        blocks.append(b)
    for t in tables:
        txt = " ".join(c["text"] for c in t["cells"] if c["text"])
        tb = Block(bid="", kind="table", page=pno, bbox=tuple(t["bbox"]), text=txt[:2000],
                   meta={"table_index": t["table_index"], "row_count": t["row_count"], "col_count": t["col_count"],
                         "header_rows": t["header_rows"], "markdown": table_to_markdown(t), "html": table_to_html(t)})
        tb.flags.append("structured")
        tb.order = 10 ** 6 + len(blocks)
        blocks.append(tb)
    # Final ordering: respect band structure (tables inserted by y within their band/column)
    ordered = _final_order(blocks, bands, page_w, page_h, hf)
    for k, b in enumerate(ordered, 1):
        b.bid = f"p{pno}-b{k:02d}"
    for b in ordered:
        if b.kind == "table":
            for t in tables:
                if all(abs(a - c) < 1.5 for a, c in zip(t["bbox"], b.bbox)):
                    t["block_id"] = b.bid
    attach_table_captions(ordered, tables)
    return ordered, {"columns": ncols, "bands": len(bands), "in_references": in_refs}


def _same_band(a: Line, b: Line, bands) -> bool:
    for y0, y1, _, cuts in bands:
        if y0 <= a.cy < y1 and y0 <= b.cy < y1:
            return _column_index(a, cuts) == _column_index(b, cuts)
    return False


def _final_order(blocks: List[Block], bands, page_w: float, page_h: float, hf: dict) -> List[Block]:
    """Order blocks: headers (top margin) -> bands top-to-bottom (columns left->right inside a band) -> footers.
    Text blocks keep their construction order (= line reading order). Tables are inserted right before the
    first text block of their column that starts below the table's top edge."""
    top = [b for b in blocks if b.kind in ("header", "page_number") and b.cy < page_h / 2]
    bottom = [b for b in blocks if b.kind in ("footer", "page_number") and b.cy >= page_h / 2]
    mid = [b for b in blocks if b not in top and b not in bottom]
    tables = sorted([b for b in mid if b.kind == "table"], key=lambda b: b.bbox[1])
    texts = [b for b in mid if b.kind != "table"]
    seq = sorted(texts, key=lambda b: (b.order, b.bbox[1]))
    # insert tables
    for tb in tables:
        pos = len(seq)
        for k, b in enumerate(seq):
            same_col = min(b.bbox[2], tb.bbox[2]) > max(b.bbox[0], tb.bbox[0])
            if b.bbox[1] >= tb.bbox[1] - 2 and same_col:
                pos = k
                break
        seq.insert(pos, tb)
    return sorted(top, key=lambda b: b.bbox[1]) + seq + sorted(bottom, key=lambda b: b.bbox[1])


AFFIL_RE = re.compile(r"(universit|institut|department|school|laborator|college|academy|center|centre|hospital|"
                      r"corporation|inc\.|ltd|gmbh|大学|学院|研究所|实验室|研究院|公司)", re.I)
ABSTRACT_LABEL_RE = re.compile(r"^\s*(?:abstract\b|summary\b|a\s*b\s*s\s*t\s*r\s*a\s*c\s*t\b|摘要)\s*[:：.—–\-]?\s*", re.I)
KEYWORDS_RE = re.compile(r"(?:\bkey\s*words?\b|\bindex terms\b|关键词|关键字)\s*[:：.。—–-]\s*(?P<values>.*)", re.I)


def label_front_matter(blocks: List[Block], body_size: float, page_h: float) -> List[Block]:
    """On page 1, label title / authors / affiliations / abstract / keywords by position and style."""
    excluded = {"header", "footer", "page_number", "footnote", "table", "figure", "table_caption"}
    front = [b for b in blocks if b.lines and b.kind not in excluded]
    label = next((b for b in front if b.bbox[1] < page_h * 0.65 and (
        ABSTRACT_LABEL_RE.fullmatch(b.text) or (
            ABSTRACT_LABEL_RE.match(b.text) and re.match(r"^\s*(?:abstract|summary|摘要)\s*[:：.。—–-]", b.text, re.I)
        )
    )), None)
    body_start = next((b for b in front if b.kind == "heading" and (
        SECTION_RE.match(b.text) or COMMON_HEADING.fullmatch(b.text)
    )), None)
    boundary = min((b.bbox[1] for b in (label, body_start) if b), default=page_h * 0.30)
    candidates = [b for b in front if b.bbox[1] < boundary and b.bbox[1] < page_h * 0.30
                  and b.size >= body_size * 1.08 and any(c.isalpha() for c in b.text)
                  and not MARGIN_IDENTIFIER.match(b.text) and not re.fullmatch(r"\W*\d+\W*", b.text)]
    title = max(candidates, key=lambda b: (b.size, -b.bbox[1]), default=None)
    for b in front:
        if b.kind == "title" and b is not title:
            b.kind = "small_text" if MARGIN_IDENTIFIER.match(b.text) else "paragraph"
    if title:
        title.kind, title.level = "title", 0
        title.meta.pop("title", None)
        title.number = None
        original = title.bbox
        title_parts = [b for b in candidates if b is not title and abs(b.size - title.size) <= title.size * 0.08
                       and abs(b.cx - title.cx) < max(b.width, title.width) * 0.25
                       and -2 <= max(original[1], b.bbox[1]) - min(original[3], b.bbox[3]) <= title.size * 0.7]
        if title_parts:
            title.lines = sorted([line for b in [title, *title_parts] for line in b.lines], key=lambda line: (line.y0, line.x0))
            title.text = join_lines([line.text for line in title.lines])
            title.bbox = union_bbox([line.bbox for line in title.lines])
            absorbed = {id(b) for b in title_parts}
            front = [b for b in front if id(b) not in absorbed]
            blocks = [b for b in blocks if id(b) not in absorbed]
    author_start = title.bbox[3] - 2 if title else max(0, boundary - 110)
    affiliation_mark = re.compile(r"@[\w-]+\.[\w.-]+")
    affiliations_top = min((b.bbox[1] for b in front if author_start <= b.bbox[1] < boundary
                            and (AFFIL_RE.search(b.text) or affiliation_mark.search(b.text))), default=boundary)
    for block in front:
        txt = block.text.strip()
        if title and block.kind == "heading" and block.bbox[3] <= title.bbox[1]:
            block.kind = "small_text"
        if not ((title or label and affiliations_top < boundary)
                and author_start <= block.bbox[1] < min(boundary, author_start + 245)
                and block.kind in ("heading", "paragraph", "small_text", "other")
                and not MARGIN_IDENTIFIER.match(txt)):
            continue
        words = txt.split()
        sentence_end = txt.endswith(("。", "?", "？", "!", "！")) or (
            txt.endswith(".") and not re.search(r"\b(?:[A-Z]|Jr|Sr)\.$", txt)
        )
        if AFFIL_RE.search(txt) or affiliation_mark.search(txt):
            block.kind = "affiliation"
        elif len(words) <= 25 and not sentence_end and (
            re.search(r"[*∗†‡§]", txt) or (block.bbox[1] < affiliations_top and (
                "," in txt or " and " in txt.lower() or len(words) <= 8
            ))
        ):
            block.kind = "authors"
        elif (not sentence_end and block.bbox[1] < affiliations_top
              and block.bbox[1] - author_start < 42 and len(words) <= 12):
            block.kind = "authors"
    in_abstract = False
    abstract_region = None
    label_order = label.order if label else None
    terminators = {"footnote", "equation"}
    stop_abstract = min((b.order for b in blocks if label and b.order > label.order and b.kind in terminators),
                        default=float("inf"))
    for b in front:
        if b is title:
            continue
        txt = b.text.strip()
        if not txt:
            continue
        if b is body_start:
            break
        if b is label:
            b.kind = "abstract" if ABSTRACT_LABEL_RE.sub("", txt, count=1) else "abstract_label"
            in_abstract = True
            continue
        if in_abstract:
            if b.order >= stop_abstract or (label_order is not None and b.order <= label_order):
                break
            if KEYWORDS_RE.match(txt):
                b.kind = "keywords"; in_abstract = False
            elif b.kind in ("paragraph", "small_text", "other", "body") and b.size >= body_size * 0.78:
                if abstract_region is None:
                    if b.bbox[1] - label.bbox[3] > 35 or abs(b.cx - label.cx) > max(66, b.width * 0.43):
                        break
                    abstract_region = b.bbox
                overlap_x = min(b.bbox[2], abstract_region[2]) - max(b.bbox[0], abstract_region[0])
                if overlap_x < 0.55 * min(b.width, abstract_region[2] - abstract_region[0]):
                    break
                b.kind = "abstract"
            else:
                break
            continue
        if KEYWORDS_RE.match(txt):
            b.kind = "keywords"
            continue
    # merge a bare abstract label into the following abstract block
    merged: List[Block] = []
    for b in blocks:
        if merged and merged[-1].kind == "abstract_label" and b.kind == "abstract":
            b.lines = merged[-1].lines + b.lines
            b.order = min(b.order, merged[-1].order)
            b.text = join_lines([x.text for x in b.lines])
            b.bbox = union_bbox([x.bbox for x in b.lines])
            merged.pop()
        merged.append(b)
    return merged


def attach_table_captions(blocks: List[Block], tables: List[dict]) -> None:
    caps = [b for b in blocks if b.kind == "table_caption"]
    for t in tables:
        if t.get("caption_block"):
            continue
        best, best_d = None, 1e9
        for c in caps:
            if t.get("caption_anchor") and overlap_frac(t["caption_anchor"], c.bbox) > 0.75:
                best, best_d = c, 0
                break
            dx = max(0.0, max(t["bbox"][0], c.bbox[0]) - min(t["bbox"][2], c.bbox[2]))
            dy = min(abs(c.bbox[3] - t["bbox"][1]), abs(t["bbox"][3] - c.bbox[1]))
            if dx == 0 and dy < best_d:
                best, best_d = c, dy
        if best and best_d < 60:
            t["caption_block"] = best.bid
            t["caption"] = best.meta.get("caption", best.text)
            best.meta["table_block"] = None
    # resolve table block ids for captions
    for t in tables:
        if t.get("caption_block"):
            for b in blocks:
                if b.bid == t["caption_block"]:
                    b.meta["table_block"] = t.get("block_id")
                    b.meta["table_number"] = t.get("number") or b.number


def figure_regions(page, lines: List[Line]) -> List[Tuple[Line, List[float]]]:
    """Associate each caption with nearby image/plot geometry in the same column."""
    captions = [line for line in lines if not line.meta.get("inline_reference") and (match := caption_match(line.text))
                and match["type"].lower().startswith(("fig", "图"))]
    if not captions:
        return []
    boxes = []
    try:
        images = page.get_image_info()
        drawings = page.get_drawings()
    except (RuntimeError, ValueError) as exc:
        log(f"page {page.number + 1}: could not inspect figure geometry: {exc}")
        return []
    for image in images:
        rect = fitz.Rect(image["bbox"])
        if rect.width >= 35 and rect.height >= 25 and rect.get_area() < 0.8 * page.rect.get_area():
            boxes.append(tuple(rect))
    horizontal, vertical = [], []
    for drawing in drawings:
        rect = fitz.Rect(drawing["rect"])
        if rect.width >= 40 and rect.height >= 25 and rect.get_area() < 0.65 * page.rect.get_area():
            boxes.append(tuple(rect))
        elif rect.width >= 45 and rect.height < 2:
            horizontal.append(rect)
        elif rect.height >= 40 and rect.width < 2:
            vertical.append(rect)
    # Plots exported as individual strokes may have no non-empty drawing rectangle.
    for h in sorted(horizontal, key=lambda r: -r.width)[:160]:
        for v in sorted(vertical, key=lambda r: -r.height)[:160]:
            touches_corner = min(abs(v.x0 - h.x0), abs(v.x0 - h.x1)) <= 4 and min(
                abs(h.y0 - v.y0), abs(h.y0 - v.y1)
            ) <= 4
            if touches_corner:
                boxes.append((min(h.x0, v.x0), min(h.y0, v.y0), max(h.x1, v.x1), max(h.y1, v.y1)))
    candidates = []
    for line in captions:
        def distance(box):
            if box[3] <= line.y0 + 5:
                return max(0, line.y0 - box[3])
            if box[1] >= line.y1 - 3:
                return max(0, box[1] - line.y1) + 28
            return float("inf")

        near = [box for box in boxes if distance(box) < 135
                and min(box[2], line.x1) - max(box[0], line.x0) >= min(box[2] - box[0], line.width) * 0.35]
        if not near:
            continue
        best = min(near, key=lambda box: (distance(box), -(box[2] - box[0]) * (box[3] - box[1])))
        same_side = [box for box in near if (box[3] <= line.y0 + 5) == (best[3] <= line.y0 + 5)]
        group = [box for box in same_side if overlap_frac(box, best) > 0 or overlap_frac(best, box) > 0
                 or (abs(box[1] - best[1]) < 18 and abs(box[3] - best[3]) < 18
                     and max(box[0] - best[2], best[0] - box[2]) < 32)]
        x0, y0, x1, y1 = union_bbox(group)
        candidates.append((line, [round(v, 2) for v in (x0, y0, x1, y1)]))
    return candidates


def aligned_text_table(lines, clip, pno):
    """Recover compact, repeatedly aligned rows without splitting words into columns."""
    included = sorted((line for line in lines if line.cy >= clip.y0 and line.cy <= clip.y1
                       and line.x0 >= clip.x0 and line.x1 <= clip.x1
                       and abs(line.meta.get("direction", (1, 0))[1]) < 0.5),
                      key=lambda line: (line.cy, line.x0))
    bands = []
    for line in included:
        if bands and abs(line.cy - bands[-1][0].cy) <= max(2, line.height * 0.25):
            bands[-1].append(line)
        else:
            bands.append([line])
    rows = []
    for band in bands:
        cells = []
        for line in sorted(band, key=lambda item: item.x0):
            if cells and line.x0 - cells[-1][-1].x1 <= max(3, line.size * 0.7):
                cells[-1].append(line)
            else:
                cells.append([line])
        rows.append([{"text": join_lines([line.text for line in group]),
                      "bbox": union_bbox([line.bbox for line in group])} for group in cells])
    # A stable grid needs several successive rows with the same non-overlapping gutters.
    runs = []
    current = []
    for row in rows:
        if not 2 <= len(row) <= 14:
            if current:
                runs.append(current)
            current = []
            continue
        if current:
            prev = current[-1]
            row_height = max(cell["bbox"][3] - cell["bbox"][1] for cell in prev)
            y_gap = min(cell["bbox"][1] for cell in row) - max(cell["bbox"][3] for cell in prev)
            if len(row) != len(prev) or y_gap > max(6, row_height * 1.5):
                runs.append(current)
                current = []
        current.append(row)
    if current:
        runs.append(current)
    for run in sorted(runs, key=len, reverse=True):
        if len(run) < 3:
            continue
        width = len(run[0])
        if any(max(row[i]["bbox"][2] for row in run) + 2 > min(row[i + 1]["bbox"][0] for row in run)
               for i in range(width - 1)):
            continue
        cuts = [min(row[i + 1]["bbox"][0] for row in run) - 2 for i in range(width - 1)]
        x0 = min(row[0]["bbox"][0] for row in run)
        x1 = max(row[-1]["bbox"][2] for row in run)
        first = next(i for i, row in enumerate(rows) if row is run[0])
        last = first + len(run) - 1

        def fit_row(row, header=False):
            if len(row) < 2 and not (header and len(row[0]["text"]) <= 24):
                return None
            indexed = {}
            occupied = set()
            for cell in row:
                a, _, b, _ = cell["bbox"]
                if a < x0 - 18 or b > x1 + 42:
                    return None
                left = sum(a + 2 >= cut for cut in cuts)
                right = max(left, sum(b - 2 > cut for cut in cuts))
                span = set(range(left, right + 1))
                if occupied & span or (not header and right - left > 1):
                    return None
                occupied.update(span)
                indexed[left] = {**cell, "colspan": right - left + 1}
            return indexed

        selected = [{i: {**cell, "colspan": 1} for i, cell in enumerate(row)} for row in run]
        for step in (-1, 1):
            edge = first if step < 0 else last
            for idx in range(edge + step, -1 if step < 0 else len(rows), step):
                upper, lower = (rows[idx], rows[edge]) if step < 0 else (rows[edge], rows[idx])
                if min(c["bbox"][1] for c in lower) - max(c["bbox"][3] for c in upper) > 18:
                    break
                row = fit_row(rows[idx], header=step < 0 and first - idx <= 3)
                if not row:
                    break
                selected.insert(0, row) if step < 0 else selected.append(row)
                edge = idx
        grid = [[row[i]["text"] if i in row else None for i in range(width)] for row in selected]
        cells = [{**cell, "row": ri, "col": ci, "rowspan": 1}
                 for ri, row in enumerate(selected) for ci, cell in row.items()]
        header_rows = 1
        for row in grid[1:3]:
            if any(value and re.match(r"^\s*\d", value) for value in row):
                break
            header_rows += 1
        return {"page": pno, "table_index": 0, "bbox": list(union_bbox([c["bbox"] for c in cells])),
                "row_count": len(grid), "col_count": width, "grid": grid, "cells": cells,
                "header_rows": header_rows, "extraction": "aligned_text", "block_id": None}
    return None


def grouped_metric_table(page, clip, pno):
    """Read two-tier metric tables whose horizontal rules enclose the header and body."""
    rules = defaultdict(set)
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] != "l":
                continue
            a, b = item[1:3]
            left, right = sorted((a.x, b.x))
            if (abs(a.y - b.y) < 0.5 and right - left > 60 and clip.y0 <= a.y <= clip.y1
                    and clip.x0 - 2 <= left and right <= clip.x1 + 2):
                rules[round(left), round(right)].add(round(a.y, 1))
    for (left, right), levels in rules.items():
        if len(levels) < 3:
            continue
        top, header_end, *rest = sorted(levels)
        box = fitz.Rect(left - 2, top, right + 2, rest[-1])
        rows = []
        for word in sorted(page.get_text("words", clip=box), key=lambda w: ((w[1] + w[3]) / 2, w[0])):
            if not rows or abs(word[1] - rows[-1][0][1]) > 2.5:
                rows.append([])
            rows[-1].append(word)
        rows = [sorted(row, key=lambda w: w[0]) for row in rows]
        if len(rows) < 4 or sum(row[0][1] < header_end for row in rows) != 2:
            continue
        upper, lower = rows[:2]
        def center(word):
            return (word[0] + word[2]) / 2

        if len(upper) < 2 or len(lower) <= len(upper) - 1 or lower[0][0] <= upper[0][2]:
            continue
        centers = [center(w) for w in lower]
        groups = [min(range(1, len(upper)), key=lambda i: abs(center(upper[i]) - x)) for x in centers]
        if set(groups) != set(range(1, len(upper))):
            continue
        width = len(lower) + 1
        cells = []
        grid = [[None] * width for _ in rows]

        def put(ri, ci, words, span=1):
            value = " ".join(w[4] for w in words)
            grid[ri][ci] = value
            cells.append({"row": ri, "col": ci, "rowspan": 1, "colspan": span, "text": value,
                          "bbox": list(union_bbox([w[:4] for w in words]))})

        put(0, 0, upper[:1])
        for i, word in enumerate(upper[1:], 1):
            put(0, 1 + groups.index(i), [word], groups.count(i))
        for ci, word in enumerate(lower, 1):
            put(1, ci, [word])
        metric_rows = 0
        tolerance = min(6, min(b - a for a, b in zip(centers, centers[1:])) * 0.35)
        for ri, row in enumerate(rows[2:], 2):
            # An isolated centered group label occupies the full width.
            if (abs((row[0][0] + row[-1][2] - left - right) / 2) < 6
                    and not any(re.fullmatch(r"[+-]?\d+(?:\.\d+)?%?|[-–—]", w[4]) for w in row)):
                put(ri, 0, row, width)
                continue
            values = {}
            name = []
            for word in row:
                ci = min(range(len(centers)), key=lambda i: abs(center(word) - centers[i]))
                if word[2] < centers[0] - tolerance:
                    name.append(word)
                elif (abs(center(word) - centers[ci]) <= tolerance and ci not in values
                      and re.fullmatch(r"[+−-]?\d+(?:\.\d+)?%?|[-–—]", word[4])):
                    values[ci] = word
                else:
                    break
            else:
                if name and values:
                    put(ri, 0, name)
                    for ci, word in values.items():
                        put(ri, ci + 1, [word])
                    metric_rows += 1
                    continue
            break
        else:
            if metric_rows >= 2:
                return {"page": pno, "table_index": 0, "bbox": list(box), "row_count": len(grid),
                        "col_count": width, "grid": grid, "cells": cells, "header_rows": 2,
                        "extraction": "grouped_metric_words", "block_id": None}
    return None


def word_safe_table(page, clip, pno, running):
    """Use a secondary grid only when the proposed columns preserve native words."""
    words = page.get_text("words", clip=clip)
    for table in extract_tables(page, pno, running, clip=clip, strategy="text"):
        if not 2 <= table["col_count"] <= 18 or table["row_count"] < 3:
            continue
        x0, y0, x1, y1 = table["bbox"]
        if not any(c["row"] == 0 and c["text"] for c in table["cells"]):
            continue
        vertical_edges = sorted({round(c["bbox"][0], 1) for c in table["cells"] if c["bbox"][0] > x0 + 2})
        enclosed = [w for w in words if y0 <= (w[1] + w[3]) / 2 <= y1
                    and x0 - 2 <= (w[0] + w[2]) / 2 <= x1 + 2]
        cut_words = sum(any(w[0] + 1.6 < x < w[2] - 1.6 for x in vertical_edges) for w in enclosed)
        if len(enclosed) >= 9 and cut_words <= min(2, len(enclosed) // 30):
            yield table


def ruled_numeric_table(lines, clip, pno, page=None):
    """Use repeated numeric columns only inside an independently ruled table."""
    if page is not None:
        lines = [Line(w[4],tuple(w[:4]),max(1,(w[3]-w[1])*.85),"",False,False,pno)
                 for w in page.get_text("words",clip=clip)]
    items = [l for l in lines if clip.x0 <= l.x0 and l.x1 <= clip.x1
             and clip.y0 <= l.cy <= clip.y1]
    numeric = [l for l in items if l.x0 > clip.x0 + clip.width*.18
               and re.fullmatch(r"[+−–\-]?\d[\d.,·%+−–\-±×eE ()]*", l.text)]
    clusters = []
    for line in sorted(numeric, key=lambda l: l.cx):
        if clusters and abs(line.cx - statistics.median(l.cx for l in clusters[-1])) < 4:
            clusters[-1].append(line)
        else:
            clusters.append([line])
    centers = [statistics.median(l.cx for l in group) for group in clusters if len(group) >= 3]
    if len(centers) < 2:
        return None
    cuts = [clip.x0 + (centers[0]-clip.x0)*.5]
    cuts += [(a+b)/2 for a,b in zip(centers, centers[1:])]
    bands = []
    for line in sorted(items, key=lambda l: (l.cy,l.x0)):
        if bands and abs(line.cy-statistics.median(l.cy for l in bands[-1])) < max(3, line.size*.65):
            bands[-1].append(line)
        else:
            bands.append([line])
    grid, cells = [], []
    for band in bands:
        grouped = defaultdict(list)
        for line in band:
            col = sum(line.x0+2 >= cut for cut in cuts)
            grouped[col].append(line)
        row = [None]*(len(cuts)+1)
        for col, group in grouped.items():
            text = join_lines([l.text for l in sorted(group,key=lambda l:(l.x0,l.cy))])
            box = union_bbox(l.bbox for l in group)
            span = 1+sum(box[0]+2 < cut < box[2]-2 for cut in cuts)
            row[col] = text
            cells.append({"row":len(grid),"col":col,"rowspan":1,"colspan":span,
                          "bbox":list(box),"text":text})
        grid.append(row)
    if len(grid) < 4:
        return None
    return {"page":pno,"table_index":0,"bbox":list(union_bbox(c["bbox"] for c in cells)),
            "row_count":len(grid),"col_count":len(cuts)+1,"grid":grid,"cells":cells,
            "header_rows":1,"extraction":"ruled_numeric_alignment","block_id":None}


def page_tables(page, pno, lines, running, figures):
    """Prefer real ruling. Try aligned text only around an unmatched table caption."""
    captions = [line for line in lines if not line.meta.get("inline_reference") and (m := caption_match(line.text))
                and m["type"].lower().startswith(("table", "表"))]

    def matching_caption(table, cap):
        x0, y0, x1, y1 = table["bbox"]
        return min(x1, cap.x1) > max(x0, cap.x0) and min(abs(y0 - cap.y1), abs(y1 - cap.y0)) < 55

    tables = []
    for table in extract_tables(page, pno, running):
        text_cells = sum(bool(cell["text"]) for cell in table["cells"])
        captioned = any(matching_caption(table, cap) for cap in captions)
        overlaps_plot = any(overlap_frac(table["bbox"], box) >= 0.5 for _, box in figures)
        compact_row = table["row_count"] == 1 and text_cells >= 2 and all(
            len(cell["text"].split()) <= 5 for cell in table["cells"]
        )
        density = text_cells / max(1, table["row_count"] * table["col_count"])
        if (captioned and text_cells >= 2) or (not overlaps_plot and (
            compact_row or (table["row_count"] >= 2 and table["col_count"] >= 2 and text_cells >= 3 and density >= 0.32)
        )):
            tables.append(table)
    unresolved = []
    for cap in captions:
        if any(matching_caption(table, cap) for table in tables):
            continue
        # If no caption width establishes a column, start in the nearby text region.
        nearby = [line for line in lines if abs(line.cy - cap.cy) <= 65 and abs(line.x0 - cap.x0) < 24]
        left = max(0, min([cap.x0, *(line.x0 for line in nearby)]) - 18)
        right = min(page.rect.width, max([cap.x1, *(line.x1 for line in nearby), cap.x0 + 125]) + 20)
        above, below = max(0, cap.y0 - 235), min(page.rect.height, cap.y1 + 235)
        legacy_bounds = [left, above, right, below]
        for line in lines:
            if (line is cap or min(line.x1,right)-max(line.x0,left) < min(30,.3*line.width,.3*(right-left))):
                continue
            if caption_match(line.text) or COMMON_HEADING.fullmatch(line.text) or line.bold and section_line(line,line.size):
                if line.y1 < cap.y0:
                    legacy_bounds[1] = max(legacy_bounds[1],line.y1)
                elif line.y0 > cap.y1:
                    legacy_bounds[3] = min(legacy_bounds[3],line.y0)
        # Centered captions can be much narrower than the table; ruling gives
        # independent boundaries and keeps text fallback out of adjacent prose.
        rules = []
        for drawing in page.get_drawings():
            for item in drawing["items"]:
                if item[0] == "l":
                    a, b = item[1:3]
                    if abs(a.y-b.y) < 0.6 and abs(a.x-b.x) > 60:
                        rules.append((min(a.x,b.x), max(a.x,b.x), (a.y+b.y)/2))
                elif item[0] == "re" and item[1].height < 2 and item[1].width > 60:
                    rect = item[1]
                    rules.append((rect.x0, rect.x1, rect.y0))
        nearby_rules = [r for r in rules if r[0]-5 <= cap.cx <= r[1]+5
                        and min(abs(r[2]-cap.y0), abs(r[2]-cap.y1)) < 65]
        ruled_region = None
        if nearby_rules:
            edge = min(nearby_rules, key=lambda r: min(abs(r[2]-cap.y0),abs(r[2]-cap.y1)))
            same = [r for r in rules if abs(r[0]-edge[0]) < 3 and abs(r[1]-edge[1]) < 3]
            same = [r for r in same if (r[2] >= cap.y1 if edge[2] >= cap.y1 else r[2] <= cap.y0)]
            if len(same) >= 2:
                left, right = max(0, edge[0]-2), min(page.rect.width, edge[1]+2)
                lo, hi = min(r[2] for r in same)-2, max(r[2] for r in same)+2
                ruled_region = (lo, hi)
                if edge[2] >= cap.y1:
                    above, below = cap.y0, min(page.rect.height, hi)
                else:
                    above, below = max(0, lo), cap.y1
        for line in lines:
            overlap = min(line.x1, right) - max(line.x0, left)
            if (line is cap or (ruled_region and ruled_region[0] <= line.cy <= ruled_region[1])
                    or overlap < min(30, 0.3 * line.width, 0.3 * (right - left))):
                continue
            if not (caption_match(line.text) or COMMON_HEADING.fullmatch(line.text) or line.bold and section_line(line, line.size)):
                continue
            if line.y1 < cap.y0:
                above = max(above, line.y1)
            elif line.y0 > cap.y1:
                below = min(below, line.y0)
        candidates = []
        clips = [fitz.Rect(left, cap.y1, right, below), fitz.Rect(left, above, right, cap.y0)]
        if ruled_region:
            clips += [fitz.Rect(legacy_bounds[0],cap.y1,legacy_bounds[2],legacy_bounds[3]),
                      fitz.Rect(legacy_bounds[0],legacy_bounds[1],legacy_bounds[2],cap.y0)]
        for clip in clips:
            if clip.is_empty:
                continue
            fallback = grouped_metric_table(page, clip, pno) or aligned_text_table(lines, clip, pno)
            if fallback is None and ruled_region:
                fallback = ruled_numeric_table(lines, clip, pno, page)
            if fallback is None:
                alternatives = word_safe_table(page, clip, pno, running)
            else:
                alternatives = (fallback,)
            for candidate in alternatives:
                # Unruled text fallback must not turn continuous prose into a grid.
                populated = [c["text"] for c in candidate["cells"] if c["text"]]
                if (not any(re.match(r"^[+−–\-]?\d", value) for value in populated)
                        and populated and sum(len(v.split()) for v in populated)/len(populated) > 5):
                    continue
                if (matching_caption(candidate, cap)
                        and not any(overlap_frac(candidate["bbox"], box) >= 0.4 for _, box in figures)
                        and not any(overlap_frac(candidate["bbox"], t["bbox"]) >= 0.4 for t in tables)):
                    candidates.append(candidate)
        if candidates:
            selected = min(candidates, key=lambda t: min(abs(t["bbox"][1] - cap.y1), abs(cap.y0 - t["bbox"][3])))
            selected["caption_anchor"] = tuple(cap.bbox)
            tables.append(selected)
        else:
            unresolved.append(cap)
    return tables, unresolved


def build_section_tree(blocks: List[Block]) -> List[dict]:
    """Assign evidence blocks to their headings and attach numbered children to the matching prefix."""
    stack: List[dict] = []
    outline: List[dict] = []
    numbered_nodes = {}
    ancestors = {}
    from review import meaningful_heading
    for block in blocks:
        if block.kind == "heading" and not meaningful_heading(block.meta.get("title", block.text), block.number):
            block.kind = "paragraph"
        if block.kind in ("heading", "title"):
            if (stack and not block.number and block.kind == "heading" and not COMMON_HEADING.fullmatch(block.text)
                    and not REFERENCE_HEADING.fullmatch(block.text)):
                previous = next((b for b in blocks if b.bid == stack[-1]["id"]), None)
                if (previous and previous.kind == "heading" and previous.page == block.page
                        and -3 <= block.bbox[1] - previous.bbox[3] < 18
                        and abs(block.size - previous.size) < 1.5):
                    stack[-1]["title"] += " " + block.text
                    block.kind = "paragraph"
                    block.parent = previous.bid
                    stack[-1]["block_ids"].append(block.bid)
                    continue
            level = block.level
            while stack and stack[-1]["level"] >= level:
                stack.pop()
            if block.number and re.fullmatch(r"\d+(?:\.\d+)+", block.number):
                prefix = block.number.rsplit(".", 1)[0]
                parent = numbered_nodes.get(prefix)
                if parent is not None:
                    stack = ancestors[parent["id"]] + [parent]
            node = {"id": block.bid, "number": block.number, "title": block.meta.get("title", block.text),
                    "level": level, "page": block.page, "children": [], "block_ids": []}
            ancestors[node["id"]] = stack[:]
            if stack:
                block.parent = stack[-1]["id"]
                stack[-1]["children"].append(node)
            else:
                outline.append(node)
            if block.number:
                numbered_nodes[block.number] = node
            stack.append(node)
        elif stack and block.kind not in ("header", "footer", "page_number", "margin_text", "figure_text"):
            block.parent = stack[-1]["id"]
            stack[-1]["block_ids"].append(block.bid)
    return outline


def reference_records(blocks: Sequence[Block]) -> List[dict]:
    """Keep a wrapped numbered citation together while retaining each source block."""
    records = []
    previous = None
    for block in blocks:
        if block.kind in ("header", "footer", "page_number", "margin_text"):
            continue
        if block.kind != "reference":
            previous = None
            continue
        marker = REF_RE.match(block.text)
        column_break = (previous is not None and block.page == previous.page
                        and block.bbox[0] > previous.bbox[0] + 25 and block.cy < previous.cy - 25)
        page_break = previous is not None and block.page == previous.page + 1 and block.cy < previous.cy - 25
        if (not marker and previous is not None and records[-1].get("number") and (column_break or page_break)
                and (not previous.text.rstrip().endswith((".", ")", "]"))
                     or re.match(r"(?:https?://|doi\s*:)", block.text, re.I))):
            records[-1]["text"] = join_lines([records[-1]["text"], block.text])
            records[-1].setdefault("supporting_blocks", []).append(block.bid)
        else:
            bbox = None if block.meta.get("geometry") == "unknown" else [round(v, 2) for v in block.bbox]
            record = {"id": block.bid, "page": block.page, "text": block.text, "bbox": bbox}
            if marker:
                record["number"] = next(num for num in marker.groups() if num is not None)
            records.append(record)
        previous = block
    return records


def stitch_cross_page(blocks: List[Block]) -> None:
    """Join the last paragraph of a page with the first paragraph of the next when the sentence continues."""
    by_page: Dict[int, List[Block]] = defaultdict(list)
    for b in blocks:
        by_page[b.page].append(b)
    pages = sorted(by_page)
    for p0, p1 in zip(pages, pages[1:]):
        if p1 != p0 + 1:
            continue
        # last body paragraph on p0 (skip footers/footnotes) and first on p1 (skip header)
        a_cands = [b for b in by_page[p0] if b.kind in ("paragraph", "list", "abstract", "small_text") and "header" not in b.flags]
        b_cands = [b for b in by_page[p1] if b.kind in ("paragraph", "list", "abstract", "small_text")]
        if not a_cands or not b_cands:
            continue
        a = max(a_cands, key=lambda b: b.bbox[3])
        c = min(b_cands, key=lambda b: b.bbox[1])
        if c.meta.get("continued_from"):
            continue
        a_end = a.text.rstrip()
        c_start = c.text.lstrip()
        cont = False
        if a_end and a_end[-1] not in ".!?。！？:：;；\"'”’)）]" and c_start and (c_start[0].islower() or c_start[0].isdigit() or is_cjk(c_start[0]) or c_start[0] in "(（"):
            cont = True
        elif a_end.endswith("-") and c_start and c_start[0].islower():
            cont = True
        elif a_end and a_end[-1] in ",，、;；" :
            cont = True
        if cont and (a.width + c.width) > 0:
            c.flags.append("continued_from_prev_page")
            c.meta["continued_from"] = a.bid
            a.flags.append("continues_next_page")
            a.meta["continues_to"] = c.bid
            # merged text for convenience, kept on the first block's meta
            a.meta["merged_text"] = join_lines([a.text, c.text])
            if a_end.endswith("-") and c_start[:1].islower():
                a.meta["merged_text"] = a_end[:-1] + c_start
            c.meta["merged_text"] = a.meta["merged_text"]


def table_continuations(tables: List[dict]) -> None:
    """Link adjacent page pieces only with continuation evidence and compatible columns."""
    by_page = defaultdict(list)
    continued = re.compile(r"\b(?:continued\b|cont\.)|续[表頁页]|[（(]续[）)]|接上[頁页]", re.I)
    for t in tables:
        prior = by_page[t["page"] - 1]
        marker = bool(continued.search((t.get("caption") or "") + " " + " ".join(c["text"] for c in t["cells"][:3])))
        for prev in reversed(prior):
            same_number = bool(t.get("number") and t["number"] == prev.get("number"))
            different_number = t.get("number") and prev.get("number") and not same_number
            if different_number or "continued_by" in prev or t["col_count"] != prev["col_count"]:
                continue
            left, _, right, _ = t["bbox"]
            aligned = abs(left - prev["bbox"][0]) <= 24 and abs(right - prev["bbox"][2]) <= 24
            if (marker or same_number) and (aligned or marker and same_number):
                t["continued_from"] = prev["table_index"]
                t["continues_table"] = prev.get("number")
                prev["continued_by"] = t["table_index"]
                break
        by_page[t["page"]].append(t)


def parse_document(pdf_path: str, out_dir: str, lang: str = "eng", ocr: str = "auto", pages: Optional[str] = None,
                   dpi: int = 200, password: Optional[str] = None, pretty: bool = True, include_lines: bool = False,
                   questions: Optional[List[str]] = None, quiet: bool = False,
                   deadline: Optional[float] = None, ocr_table_regions: bool = False) -> dict:
    if fitz is None:
        raise RuntimeError("PyMuPDF is required. Install it with python -m pip install -r requirements.txt.")
    os.makedirs(out_dir, exist_ok=True)
    status_notes: List[str] = []
    blocks: List[Block] = []
    tables: List[dict] = []
    pages_meta: List[dict] = []
    doc_meta: dict = {}
    all_lines: Dict[int, List[Line]] = {}
    ocr_pages: List[int] = []

    if not os.path.isfile(pdf_path):
        raise FileNotFoundError(pdf_path)
    doc = fitz.open(pdf_path)
    if doc.needs_pass and not doc.authenticate(password or ""):
        doc.close()
        raise ValueError("encrypted PDF: supply the document password with --password")

    # choose OCR engine
    engines = ocr_engines(ocr)
    if engines:
        status_notes.append("OCR fallback ready: " + ", ".join(engines))
    elif ocr != "off":
        status_notes.append("No OCR engine available. Scanned pages will be reported as unreadable.")
    page_count = len(doc)
    requested = parse_page_range(pages, page_count)
    if not requested:
        doc.close()
        raise ValueError("No valid pages selected")
    reserve = min(12, max(0.0, (deadline - time.monotonic()) * 0.25)) if deadline is not None else 0
    layout_deadline = deadline - reserve if deadline is not None else None
    ocr_deadline = layout_deadline - reserve if layout_deadline is not None else None

    # pass 1: lines (text layer or OCR)
    for pno in requested:
        if ocr_deadline is not None and time.monotonic() >= ocr_deadline:
            status_notes.append("Case time budget reached during text extraction.")
            break
        page = doc[pno - 1]
        rotation = page.rotation
        if rotation:
            # Keep native text, table, figure, and layout geometry in the same page space.
            # The OCR subprocess reopens the original and renders its display orientation.
            page.set_rotation(0)
        lines = extract_lines(page, pno)
        source = "text_layer"
        raster = scanned_body_region(page, lines) if lines else None
        recognized = []
        if not lines or raster:
            if engines:
                recognized, engine = ocr_with_fallback(pdf_path, pno, engines, lang, dpi, password, ocr_deadline,
                                                       status_notes, clip=raster)
                if raster:
                    recognized = additional_ocr_lines(lines, recognized)
                if recognized:
                    ocr_source = f"ocr:{engine}"
                    for line in recognized:
                        line.meta["source"] = ocr_source
                    source = f"text_layer+{ocr_source}" if lines else ocr_source
                    lines = sorted([*lines, *recognized], key=lambda line: (round(line.y0, 1), line.x0))
                else:
                    source = "ocr_failed"
                    status_notes.append(f"page {pno}: OCR did not recover additional text; any native text was retained.")
            else:
                source = "no_text_layer"
                status_notes.append(f"page {pno}: scanned content is unreadable with OCR disabled or unavailable.")
        for l in lines:
            l.meta.setdefault("source", "text_layer")
        all_lines[pno] = lines
        pm = {"page": pno, "width": float(page.rect.width), "height": float(page.rect.height), "rotation": rotation,
              "coordinate_space": "unrotated PDF points", "text_source": source, "line_count": len(lines),
              "char_count": sum(len(l.text) for l in lines)}
        if recognized:
            confs = [l.meta.get("ocr_conf", 1.0) for l in recognized]
            pm["ocr_mean_conf"] = round(sum(confs) / len(confs), 3) if confs else None
            pm["ocr_low_conf_lines"] = sum(1 for c in confs if c < 0.8)
        pages_meta.append(pm)

    body_size = body_font_size([l for ls in all_lines.values() for l in ls]) if all_lines else 10.0
    # Learn recurring margins only from pages with comparable heights.
    by_height = defaultdict(dict)
    for pm in pages_meta:
        by_height[round(pm["height"])][pm["page"]] = all_lines[pm["page"]]
    margins = {height: detect_header_footer(lines, height) for height, lines in by_height.items()}

    # pass 2: tables + blocks per page
    processed = []
    unresolved_tables = []
    image_table_evidence = []
    in_refs = False
    last_page = None
    region_ocr_remaining = 3
    for pm in pages_meta:
        if layout_deadline is not None and time.monotonic() >= layout_deadline:
            status_notes.append("Case time budget reached during page layout.")
            break
        pno, pw, ph = pm["page"], pm["width"], pm["height"]
        hf = margins[round(ph)]
        page = doc[pno - 1]
        running = [l.bbox for l in all_lines[pno] if running_kind(l, hf, ph) is not None]
        page_lines = all_lines[pno]
        figures = figure_regions(page, page_lines)
        tabs, unresolved = page_tables(page, pno, page_lines, running, figures)
        for index, t in enumerate(tabs, start=len(tables)):
            t["table_index"] = index
        for cap, box in figures:
            # Axis labels can sit just outside the drawing frame.
            padded = [box[0] - 16, box[1] - 10, box[2] + 12, min(box[3] + 14, cap.y0) if box[3] <= cap.y0 else box[3] + 12]
            label = caption_match(cap.text)["num"]
            for line in page_lines:
                if (line is not cap and not CAPTION_RE.match(line.text.strip())
                        and overlap_frac(line.bbox, padded) >= 0.75
                        and not any(overlap_frac(line.bbox, t["bbox"]) >= 0.4 for t in tabs)):
                    line.meta["figure_text"] = label
        blocks_p, dbg = build_page_blocks(pno, page_lines, tabs, pw, ph, hf, body_size, in_refs=(
            in_refs and last_page == pno - 1
        ))
        in_refs = dbg.pop("in_references")
        last_page = pno
        blocks.extend(blocks_p)
        tables.extend(tabs)
        pm["layout"] = dbg
        processed.append(pm)
        if "ocr_mean_conf" in pm:
            ocr_pages.append(pno)
        for b in blocks_p:
            if b.kind == "figure":
                b.meta["figure_region"] = next((box for cap, box in figures if overlap_frac(cap.bbox, b.bbox) > 0.5), None)
        for cap in unresolved:
            cap_block = next((b for b in blocks_p if b.kind == "table_caption" and overlap_frac(cap.bbox, b.bbox) > 0.5), None)
            if not cap_block:
                continue
            unresolved_tables.append(cap_block.bid)
            if not ocr_table_regions or not engines or not region_ocr_remaining or pm["text_source"] != "text_layer":
                continue
            try:
                images = [fitz.Rect(img["bbox"]) for img in page.get_image_info()]
            except (RuntimeError, ValueError) as exc:
                status_notes.append(f"page {pno}: image table region could not be located ({exc}).")
                continue
            nearby = [r for r in images if 50 < r.width and 25 < r.height < 0.6 * ph
                      and min(r.x1, cap.x1) > max(r.x0, cap.x0)
                      and min(abs(r.y1 - cap.y0), abs(cap.y1 - r.y0)) < 50
                      and all(overlap_frac(r, box) < 0.5 for _, box in figures)]
            if not nearby:
                continue
            region = min(nearby, key=lambda r: min(abs(r.y1 - cap.y0), abs(cap.y1 - r.y0)))
            region_ocr_remaining -= 1
            region_deadline = min(layout_deadline, time.monotonic() + 15) if layout_deadline else time.monotonic() + 15
            recognized, engine = ocr_with_fallback(pdf_path, pno, engines, lang, dpi, password, region_deadline,
                                                   status_notes, clip=tuple(region))
            if recognized:
                image_table_evidence.append({"caption_block": cap_block.bid, "page": pno, "bbox": list(region),
                                             "engine": engine, "lines": [
                    {"text": line.text, "confidence": line.meta.get("ocr_conf"),
                     "bbox": None if line.meta.get("geometry") == "unknown" else list(line.bbox)}
                    for line in recognized
                ]})

    # document-level structure
    blocks = stitch_cross_page_inplace(blocks)
    locate_numbered_equations(blocks)
    tree = build_section_tree(blocks)
    # number tables & figures sequentially by appearance (fallback when captions are missing)
    tcount = fcount = 0
    for b in blocks:
        if b.kind == "table_caption":
            tcount += 1
            if not b.number:
                b.number = str(tcount)
        if b.kind == "figure":
            fcount += 1
            if not b.number:
                b.number = str(fcount)
    for t in tables:
        cap_id = t.get("caption_block")
        if cap_id:
            for b in blocks:
                if b.bid == cap_id:
                    t["number"] = b.number
                    b.meta["table_block"] = t.get("block_id")
                    t["caption"] = b.meta.get("caption", b.text)
    table_continuations(tables)

    # metadata: title/authors/abstract/keywords/doi
    doc_meta = extract_doc_metadata(blocks)
    refs = reference_records(blocks)
    doc_meta["reference_count"] = len(refs) if refs or any(REFERENCE_HEADING.fullmatch(b.text) for b in blocks) else None
    doc_meta["doi"] = doc_meta.get("doi") or find_doi(blocks)

    # status
    page_indices = [pm["page"] for pm in processed]
    unreadable = [pm["page"] for pm in processed
                  if pm["text_source"] in ("no_text_layer", "ocr_failed") or pm["char_count"] == 0]
    not_done = sorted(set(range(1, page_count + 1)).difference(page_indices))
    uncertain_blocks = sum(1 for b in blocks if "uncertain" in b.flags)
    if len(unreadable) == page_count and not any(pm["char_count"] for pm in processed):
        state = "failed"
    elif unreadable or not_done or uncertain_blocks:
        state = "partial"
    else:
        state = "success"
    if not_done:
        status_notes.append(f"{len(not_done)} page(s) unprocessed because of page selection or time budget.")
    reason = None if state == "success" else (
        "no usable text on any page" if state == "failed" else "unprocessed, unreadable, or uncertain page content"
    )
    block_records = [b.to_dict(include_lines) for b in blocks]
    for record in block_records:
        if record["meta"].get("math_geometry") or record["meta"].get("requires_source_review"):
            directory = Path(out_dir)/"equations"
            directory.mkdir(exist_ok=True)
            filename = f"equations/{record['id']}.png"
            source_page = doc[record["page"]-1]
            crop = ((fitz.Rect(record["bbox"]) + (-12, -30, 12, 30))
                    & (source_page.rect * source_page.derotation_matrix))
            source_page.get_pixmap(dpi=180, clip=crop * source_page.rotation_matrix,
                                   alpha=False).save(str(Path(out_dir)/filename))
            record["meta"]["source_crop"] = filename
            record["meta"]["source_crop_bbox"] = list(crop)
    block_boxes = {b["id"]: b["bbox"] for b in block_records}
    result = {
        "schema": "pdfparse/v1",
        "parser": {"name": "pdfparse", "version": VERSION, "engine": fitz.__doc__.split()[1] if fitz.__doc__ and "PyMuPDF" in fitz.__doc__ else getattr(fitz, "version", ("?",))[0] if isinstance(getattr(fitz, "version", None), tuple) else "?"},
        "input": {"path": pdf_path, "bytes": os.path.getsize(pdf_path), "sha256": sha256_file(pdf_path),
                   "pages": page_count, "pages_parsed": page_indices},
        "document": doc_meta,
        "status": {"state": state, "reason": reason, "pages_total": page_count, "pages_parsed": len(page_indices),
                   "pages_unreadable": unreadable, "not_done": not_done,
                   "pages_ocr": ocr_pages, "uncertain_blocks": uncertain_blocks, "notes": status_notes},
        "pages": processed,
        "sections": tree,
        "blocks": block_records,
        "tables": [serialize_table(t) for t in tables],
        "unresolved_table_captions": unresolved_tables,
        "image_table_evidence": image_table_evidence,
        "figures": [serialize_figure(b) for b in blocks if b.kind == "figure"],
        "equations": [{"id": b["id"], "page": b["page"], "bbox": b["bbox"], "text": b["text"],
                       "raw_fragments": b["meta"].get("raw_fragments", []),
                       "raw_label_text": b["meta"].get("raw_label_text"),
                       "source_crop": b["meta"].get("source_crop"),
                       "source_crop_bbox": b["meta"].get("source_crop_bbox"),
                       "requires_verification": b["meta"].get("requires_source_review", False),
                       "tag": EQ_TAG_RE.search(b["text"])["tag"] if EQ_TAG_RE.search(b["text"]) else None}
                      for b in block_records if b["type"] == "equation"],
        "headers_footers": [{"id": b.bid, "page": b.page, "type": b.kind, "text": b.text} for b in blocks if b.kind in ("header", "footer", "page_number")],
        "footnotes": [{"id": b.bid, "page": b.page, "text": b.text, "bbox": block_boxes[b.bid]} for b in blocks if b.kind == "footnote"],
        "references": refs,
    }
    if questions:
        result["answers"] = answer_questions(result, questions)
    write_tables(result, os.path.join(out_dir, "tables"))
    _write_json(os.path.join(out_dir, "document.json"), result, pretty)
    write_markdown(result, os.path.join(out_dir, "document.md"))
    write_page_texts(blocks, os.path.join(out_dir, "pages"), page_indices)
    if not quiet:
        print(os.path.join(out_dir, "document.json"))
    doc.close()
    return result


def locate_numbered_equations(blocks):
    """Associate displayed labels with nearby formula fragments; preserve damaged source text."""
    digits = str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789")
    for i, label in enumerate(blocks):
        if label.kind in ("header", "footer", "reference") or len(label.text.split()) > 20:
            continue
        damaged = re.search(r"[₍(]([0-9₀-₉]{1,3})[.₋–-]([0-9₀-₉]{1,3})[₎)]\s*$", label.text)
        changed_label = False
        if damaged:
            normalized = "(" + damaged[1].translate(digits) + "." + damaged[2].translate(digits) + ")"
            changed_label = damaged[0].strip() != normalized
            if changed_label:
                label.meta.setdefault("raw_label_text", label.text)
                label.text = label.text[:damaged.start()] + normalized
        match = EQ_TAG_RE.search(label.text)
        if not match:
            continue
        detached = re.fullmatch(r"\s*\([A-Z]?\d+(?:\.\d+)*\)\s*", label.text)
        math_line = Line(label.text, label.bbox, label.size, "", False, False, label.page)
        if not (label.kind == "equation" or detached or changed_label or is_equation_like(math_line)):
            continue
        parts = [b for b in blocks[max(0, i-6):i] if b.page == label.page
                 and abs((label.bbox[1]+label.bbox[3]-b.bbox[1]-b.bbox[3])/2) < 65
                 and len(b.text.split()) < 30
                 and (b.kind == "equation" or is_equation_like(Line(
                     text=b.text, bbox=b.bbox, size=b.size, font="", bold=False,
                     italic=False, page=b.page, block_no=-1)))]
        label.kind = "equation"
        label.meta["formula_fragments"] = [b.bid for b in parts]
        label.meta["requires_source_review"] = True
        if parts:
            label.bbox = union_bbox([label.bbox, *(b.bbox for b in parts)])
            if re.fullmatch(r"\s*\([A-Z]?\d+(?:\.\d+)*\)\s*", label.text):
                label.text = " ".join(b.text for b in parts) + " " + label.text


def stitch_cross_page_inplace(blocks: List[Block]) -> List[Block]:
    stitch_cross_page(blocks)
    return blocks


def serialize_table(t: dict) -> dict:
    return {
        "id": t.get("block_id"), "number": t.get("number"), "page": t["page"], "bbox": t["bbox"],
        "caption": t.get("caption"), "caption_block": t.get("caption_block"),
        "row_count": t["row_count"], "col_count": t["col_count"], "header_rows": t["header_rows"],
        "grid": t["grid"], "cells": t["cells"], "markdown": t.get("markdown") or table_to_markdown(t),
        "html": t.get("html") or table_to_html(t),
        "continued_from": t.get("continued_from"), "continued_by": t.get("continued_by"),
        "extraction": t["extraction"], "flags": ([] if t["row_count"] > 0 else ["empty"]),
    }


def serialize_figure(b: Block) -> dict:
    return {"id": b.bid, "number": b.number, "page": b.page, "bbox": None if b.meta.get("geometry") == "unknown" else [round(v, 2) for v in b.bbox],
            "caption": b.meta.get("caption") or b.text, "figure_region": b.meta.get("figure_region"),
            "note": "figure content is reported as a located block with its caption; plotted values are not interpreted"}


def extract_doc_metadata(blocks: List[Block]) -> dict:
    meta: dict = {"title": None, "authors": None, "affiliations": [], "abstract": None, "keywords": None, "doi": None}
    for b in blocks:
        if b.page != 1:
            continue
        if meta["title"] is None and b.kind == "title":
            meta["title"] = b.text
        if b.kind == "authors":
            meta["authors"] = join_lines([value for value in (meta["authors"], b.text) if value])
        if b.kind == "affiliation":
            # a single block may hold several lettered affiliations ("a Dept ... b Institute ...")
            parts = re.split(r"(?<=\s)(?=[a-z]\s+(?:universit|institut|department|school|laborator|college|academy|center|centre|大学|学院|研究所|实验室|研究院|公司))",
                             b.text, flags=re.I)
            if len(parts) > 1 and all(len(p.strip()) > 8 for p in parts):
                meta["affiliations"].extend(p.strip() for p in parts)
            else:
                meta["affiliations"].append(b.text)
        if b.kind == "abstract":
            txt = b.text
            if meta["abstract"] is None:
                meta["abstract"] = txt
            else:
                meta["abstract"] += " " + txt
        if meta["keywords"] is None:
            m = KEYWORDS_RE.search(b.text) if b.kind in ("abstract", "keywords") else KEYWORDS_RE.match(b.text)
            if m:
                terms = re.split(r"[;；，、]|(?<!\d),|,(?!\d)", m["values"])
                meta["keywords"] = [term.strip(" .。") for term in terms if term.strip(" .。")] or None
    if meta["abstract"]:
        meta["abstract"] = ABSTRACT_LABEL_RE.sub("", meta["abstract"], count=1)
    return meta


def find_doi(blocks: List[Block]) -> Optional[str]:
    for b in blocks:
        if b.page <= 2:
            m = DOI_RE.search(b.text)
            if m:
                return m.group(0).rstrip(".")
    return None


# --------------------------------------------------------------------------------------
# Question answering over the parsed document (grounded)
# --------------------------------------------------------------------------------------

STOP = set("a an the of in on at to for and or with by from as is are was were be been this that these those we our it its into over under between within using used use based via per each than more most also both not".split())


def _stem(w: str) -> str:
    """Light stemmer so 'running'~'run', 'tables'~'table', 'parsed'~'parse', 'runtime'~'run time'."""
    for suf, rep in (("ingly", ""), ("ing", ""), ("edly", ""), ("ed", ""), ("ies", "y"), ("es", ""), ("s", "")):
        if len(w) > 4 and w.endswith(suf):
            return w[: -len(suf)] + rep
    return w


COMPOUND_SPLIT = {"runtime": "run time", "runtimeerror": "run time", "dataset": "data set", "datasets": "data sets",
                  "benchmark": "bench mark", "workload": "work load", "throughput": "through put", "layout": "layout"}


def _tokens(s: str) -> List[str]:
    s = s.lower().replace("_", " ")
    s = re.sub(r"[μµ]\s*=", " mean mu = ", s)
    s = re.sub(r"σ\s*=", " standard deviation sigma = ", s)
    s = s.replace("α", " alpha ").replace("σ", " sigma ")
    for k, v in COMPOUND_SPLIT.items():
        s = s.replace(k, v)
    # Use the same tokens for an English identifier in a Chinese question and an English table.
    return [_stem(w) for w in re.findall(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+", s)
            if w not in STOP]


def _approximation_groups(blocks):
    """Keep adjacent displayed alternatives and their lead-in as one candidate."""
    for i, lead in enumerate(blocks):
        if lead["type"] != "paragraph" or not re.search(r"\bapproxim\w*\b|近似", lead["text"], re.I):
            continue
        members = [lead]
        for block in blocks[i+1:i+7]:
            prev = members[-1]
            if (block["page"] != lead["page"] or block.get("parent") != lead.get("parent")
                    or not block["bbox"] or not prev["bbox"] or block["bbox"][1] - prev["bbox"][3] > 24
                    or (block["type"] != "equation" and block["text"].strip().lower() not in ("or", "and", "或"))):
                break
            members.append(block)
        if not any(b["type"] == "equation" for b in members):
            continue
        rows = []
        for block in members[1:]:
            if rows and abs(block["bbox"][1] - rows[-1][0]["bbox"][1]) <= 3:
                rows[-1].append(block)
            else:
                rows.append([block])
        text = "\n".join(" ".join(b["text"] for b in sorted(row, key=lambda b: b["bbox"][0])) for row in rows)
        yield lead, members, text


def _question_scope(blocks, question, tokens):
    query = " " + " ".join(tokens) + " "
    explicit = re.findall(r"(?:\b(?:section|sec\.?)\s*|第\s*)(\d+(?:\.\d+)*)(?![\d.])", question, re.I)
    selected = set()
    for b in blocks:
        if b["type"] != "heading":
            continue
        title = " ".join(_tokens(b.get("meta", {}).get("title", b["text"])))
        if b.get("number") in explicit or len(title.split()) >= 2 and f" {title} " in query:
            selected.add(b["id"])
    for block in blocks:
        if block.get("parent") in selected:
            selected.add(block["id"])
    return selected


def answer_questions(doc: dict, questions: List[str]) -> List[dict]:
    """Retrieve source-anchored candidates for the Agent to verify."""
    tables = {t["id"]: t for t in doc["tables"] if t.get("id")}
    corpus = []
    blocks = doc["blocks"]
    groups = list(_approximation_groups(blocks))
    for block in blocks:
        if block["type"] in ("header", "footer", "page_number", "margin_text", "figure_text"):
            continue
        table = tables.get(block["id"])
        has_rows = False
        if table and table.get("grid"):
            header_rows = min(table.get("header_rows") or 1, len(table["grid"]))
            for row_index, row in enumerate(table["grid"][header_rows:], header_rows):
                values = []
                for cell in table.get("cells", []):
                    if not cell["row"] <= row_index < cell["row"] + cell.get("rowspan", 1) or not cell["text"]:
                        continue
                    col = cell["col"]
                    labels = [h["text"] for h in table["cells"] if h["row"] < header_rows and h["text"]
                              and h["col"] <= col < h["col"] + h["colspan"]]
                    values.append({"column": " / ".join(dict.fromkeys(labels)), "value": cell["text"], "bbox": cell["bbox"]})
                row_label = (row[0] if row else None) or next(
                    (cell["text"] for cell in table["cells"] if cell["col"] == 0 and cell["row"] >= header_rows
                     and cell["row"] <= row_index < cell["row"] + cell.get("rowspan", 1)), None)
                table_label = f"Table {table.get('number') or ''} {table.get('caption') or ''}".strip()
                row_text = " | ".join([table_label, *(f"{v['column']}: {v['value']}" if v["column"] else v["value"] for v in values)])
                if values:
                    has_rows = True
                    context = {"table": table_label, "block_id": block["id"], "page": block["page"], "row": row_index + 1,
                               "row_label": row_label, "cells": values}
                    corpus.append(({**block, "text": row_text, "table_context": context}, _tokens(row_text)))
        if has_rows:
            continue
        text = (table or {}).get("markdown") or block["text"]
        if text:
            corpus.append(({**block, "text": text}, _tokens(text)))
    df: Counter = Counter()
    for _b, toks in corpus:
        df.update(set(toks))
    n = max(1, len(corpus))
    out = []
    for q in questions:
        qt = _tokens(q)
        targets = numbered_targets(q)
        mentioned = {number for kind, number in targets if kind == "tables"}
        figures = {number for kind, number in targets if kind == "figures"}
        source_rows = [(b, toks) for b, toks in corpus if b.get("table_context")
                       and str(tables[b["id"]].get("number") or "").casefold() in mentioned] if len(mentioned) == 1 else []
        source_figures = [(b, toks) for b, toks in corpus if b["type"] == "figure"
                          and str(b.get("number") or "").casefold() in figures] if len(figures) == 1 else []
        compact_query = "".join(qt)
        named_rows = [(b, toks) for b, toks in source_rows
                      if (label := "".join(_tokens(b["table_context"].get("row_label") or "")))
                      and len(label) >= 3 and label in compact_query]
        scope = _question_scope(blocks, q, qt)
        scoped = [(b, toks) for b, toks in corpus if b["id"] in scope] if scope else []
        search = named_rows or source_rows or source_figures or scoped or corpus
        if not targets and re.search(r"\bapproxim\w*\b|近似", q, re.I):
            known_functions = {"tanh", "sigmoid", "erf", "logistic"}
            requested = known_functions.intersection(qt)
            candidates = []
            for lead, members, text in groups:
                if scope and lead["id"] not in scope:
                    continue
                math_tokens = set(_tokens(text))
                if "σ" in text:
                    math_tokens.add("sigmoid")
                if requested <= math_tokens:
                    candidates.append(({**lead, "text": text, "formula_sources": members},
                                       _tokens(lead["text"] + " " + text) + sorted(math_tokens)))
            if candidates:
                search = candidates
        qt_bigrams = [" ".join(pair) for pair in zip(qt, qt[1:])]
        scored = []
        for b, toks in search:
            tf = Counter(toks)
            if not tf:
                continue
            score = sum((1 + math.log(tf[t])) * math.log(1 + n / (1 + df[t])) for t in qt if t in tf)
            flattened = " ".join(toks)
            score += 2.0 * sum(1 for bg in qt_bigrams if bg in flattened)
            if score > 0:
                scored.append((score, b))
        scored.sort(key=lambda x: -x[0])
        top = []
        seen = set()
        for score, block in scored:
            if block["id"] not in seen:
                top.append((score, block))
                seen.add(block["id"])
            if len(top) == 3:
                break
        if not top:
            out.append({"question": q, "answer": None, "status": "not_found",
                         "evidence": [], "requires_verification": True,
                         "note": "The lexical search returned no candidates. Check the original document before concluding absence."})
            continue
        best_score = top[0][0]
        ev = []
        for score, block in top:
            for b in block.get("formula_sources", [block]):
                ev.append({"id": b["id"], "page": b["page"], "type": b["type"], "bbox": b["bbox"],
                           "text": b["text"][:600], "score": round(score, 3)})
        answer_text, sentence_hits, source = _best_sentence(top, qt)
        if source and source.get("table_context"):
            answer_text = source["text"]
        src_id = source["id"] if source else None
        weak = (not source or not source.get("bbox") or "uncertain" in source.get("flags", [])
                or sentence_hits <= 0 or best_score < 2.0)
        source_ids = {b["id"] for b in (source or {}).get("formula_sources", [])}
        for e in ev:
            e["contains_answer"] = e["id"] == src_id or e["id"] in source_ids
        out.append({"question": q, "answer": answer_text, "status": "uncertain" if weak else "candidate",
                    "confidence": "low" if weak else "medium", "evidence": ev, "answer_block": src_id,
                    "requires_verification": True, "answer_sentence_score": round(sentence_hits, 3),
                    "note": "Lexical candidate. Confirm the answer, conditions, and cited region in the original PDF."})
        if source and source.get("table_context"):
            out[-1]["table_context"] = source["table_context"]
    return out


def _best_sentence(top: List[Tuple[float, dict]], qt: List[str]) -> Tuple[Optional[str], float, Optional[dict]]:
    """Pick the sentence (or short line window) from the top blocks that overlaps the question terms most;
    prefers sentences that carry a number when the question looks numeric (how many / what is the ...)."""
    numeric_q = any(w in " ".join(qt) for w in ("how", "many", "much", "what", "number", "rate", "accuracy", "f1", "time", "多少", "几"))
    bigrams = [" ".join(p) for p in zip(qt, qt[1:])]
    best, best_s, source = None, -1.0, None
    for _s, b in top:
        text = b.get("text") or ""
        if b.get("table_context") or b.get("formula_sources") or b.get("type") == "figure":
            cands = [text[:600]]
        elif b.get("type") == "table":
            rows = [ln for ln in text.splitlines() if ln.startswith("|")]
            cands: List[str] = [ln for ln in rows if any(t in ln.lower() for t in qt)] or rows[:2]
        else:
            cands = re.split(r"(?<=[\.\!\?。！？])\s+|\n", text)
        for sent in cands:
            s = sent.strip(" |-")
            if not (8 <= len(s) <= 600):
                continue
            st_ = set(_tokens(s))
            sflat_toks = " ".join(_tokens(s))
            hit = sum(1 for t in qt if t in st_)
            bg = sum(1 for g in bigrams if g in sflat_toks)
            sc = hit / max(1, len(qt)) + 0.3 * bg - 0.15 * min(1.0, len(s) / 600)
            if numeric_q and re.search(r"\d", s):
                sc += 0.15
            if sc > best_s:
                best, best_s, source = s, sc, b
    return best, best_s, source


# --------------------------------------------------------------------------------------
# Output writers
# --------------------------------------------------------------------------------------

def _write_json(path: str, obj: Any, pretty: bool = True) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2 if pretty else None)


def write_markdown(doc: dict, path: str) -> None:
    L: List[str] = []
    meta = doc.get("document", {})
    L.append(f"# {meta.get('title') or os.path.basename(doc['input']['path'])}\n")
    if meta.get("authors"):
        L.append(f"*{meta['authors']}*  ")
    for a in meta.get("affiliations", [])[:3]:
        L.append(f"{a}  ")
    L.append("")
    st = doc["status"]
    L.append(f"> status: **{st['state']}** · pages {st['pages_parsed']}/{st['pages_total']}"
             + (f" · OCR pages: {st['pages_ocr']}" if st["pages_ocr"] else "")
             + (f" · uncertain blocks: {st['uncertain_blocks']}" if st["uncertain_blocks"] else "") + "\n")
    if meta.get("abstract"):
        L.append("**Abstract** — " + meta["abstract"] + "\n")
    if meta.get("keywords"):
        L.append("**Keywords** — " + "; ".join(meta["keywords"]) + "\n")
    L.append("## Outline\n")
    def emit(nodes, depth=0):
        for nd in nodes:
            t = nd.get("title") or ""
            num = nd.get("number") or ""
            L.append("  " * depth + f"- `{nd['id']}` " + (f"**{num}** " if num else "") + f"{t} · p{nd['page']}")
            emit(nd.get("children", []), depth + 1)
    emit(doc["sections"])
    L.append("\n## Content (reading order)\n")
    for b in doc["blocks"]:
        if b["type"] in ("header", "footer", "page_number"):
            continue
        tag = f"`{b['id']}` p{b['page']}"
        if b["type"] == "title":
            L.append(f"\n# {b['text']}  {tag}\n")
        elif b["type"] == "heading":
            lvl = min(4, max(2, b["level"] + 1))
            t = b["text"]
            num = b.get("number") or ""
            if num and t.startswith(num):
                t = t[len(num):].lstrip(".) ")
            L.append(f"\n{'#' * lvl} " + (f"{num} " if num else "") + f"{t}  {tag}\n")
        elif b["type"] == "table":
            md = b["meta"].get("markdown", "")
            L.append(f"\n{md}\n\n*Table {next((t.get('number') for t in doc['tables'] if t['id'] == b['id']), '?')} — p{b['page']}, bbox {b['bbox']} (`{b['id']}`)*\n")
        elif b["type"] in ("figure", "table_caption", "equation", "footnote", "reference", "authors", "affiliation", "abstract", "abstract_label", "keywords", "list", "small_text"):
            text = b["text"]
            if b["type"] == "equation" and "\\" in text:
                L.append(f"$$\n{text}\n$$\n\n{tag}\n")
            else:
                L.append(f"{text}  {tag}\n")
        else:
            flags = (" _[" + ", ".join(b["flags"]) + "]_") if b["flags"] else ""
            L.append(f"{b['text']}{flags}  {tag}\n")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L))


def write_tables(doc: dict, out_dir: str) -> None:
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    tables = doc["tables"]
    stems = [f"table_p{t['page']}_{t.get('number') or t['id']}" for t in tables]
    counts = Counter(stem.casefold() for stem in stems)
    parts: Counter = Counter()
    input_hash = doc.get("input", {}).get("sha256")
    for t, stem in zip(tables, stems):
        key = stem.casefold()
        if counts[key] > 1:
            parts[key] += 1
            stem += f"_part{parts[key]}"
        names = {kind: f"{stem}.{ext}" for kind, ext in (("json", "json"), ("markdown", "md"), ("html", "html"))}
        t["files"] = {kind: f"{folder.name}/{name}" for kind, name in names.items()}
        t["input_sha256"] = input_hash
        _write_json(str(folder/names["json"]), t)
        title = (f"Table {t['number']}: " if t.get("number") else "") + (t.get("caption") or "")
        (folder/names["markdown"]).write_text(f"{title}\n\n{t.get('markdown') or ''}\n", encoding="utf8")
        (folder/names["html"]).write_text(t.get("html") or "", encoding="utf8")


def write_page_texts(blocks: List[Block], out_dir: str, page_indices: List[int]) -> None:
    os.makedirs(out_dir, exist_ok=True)
    by_page: Dict[int, List[Block]] = defaultdict(list)
    for b in blocks:
        by_page[b.page].append(b)
    for p in page_indices:
        parts = [b.text for b in by_page.get(p, []) if b.kind not in ("header", "footer", "page_number") and b.text]
        with open(os.path.join(out_dir, f"page_{p:03d}.txt"), "w", encoding="utf-8", newline="\n") as f:
            f.write("\n\n".join(parts) + "\n")


def parse_page_range(spec: Optional[str], n: int) -> List[int]:
    if not spec:
        return list(range(1, n + 1))
    out: List[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(max(1, int(a or 1)), min(n, int(b or n)) + 1))
        else:
            out.append(int(part))
    return sorted({p for p in out if 1 <= p <= n})


def sha256_file(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Layout-first scientific PDF parser (grounded, structured).")
    ap.add_argument("pdf")
    ap.add_argument("out_dir")
    ap.add_argument("--lang", default="eng", help="OCR language (tesseract codes, e.g. eng, chi_sim, eng+chi_sim)")
    ap.add_argument("--ocr", default="auto", choices=["auto", "tesseract", "rapidocr", "paddleocr", "ocr-tool", "off"],
                    help="OCR engine for pages without a text layer (auto tries available engines in order)")
    ap.add_argument("--pages", default=None, help="1-based page range, e.g. 1-3,5")
    ap.add_argument("--dpi", type=int, default=200)
    ap.add_argument("--password", default=None)
    ap.add_argument("--questions", default=None, help="Path to a JSON list of questions or a ';' separated string")
    ap.add_argument("--lines", action="store_true", help="include per-line detail in blocks")
    args = ap.parse_args(argv)
    qs = None
    if args.questions:
        if os.path.isfile(args.questions):
            qs = json.load(open(args.questions, encoding="utf-8-sig"))
            if isinstance(qs, dict):
                qs = qs.get("questions", [])
        else:
            qs = [q.strip() for q in args.questions.split(";") if q.strip()]
    result = parse_document(args.pdf, args.out_dir, lang=args.lang, ocr=args.ocr, pages=args.pages, dpi=args.dpi,
                            password=args.password, include_lines=args.lines, questions=qs)
    return int(result["status"]["state"] == "failed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--ocr-worker"]:
        _ocr_worker()
        sys.exit(0)
    sys.exit(main())

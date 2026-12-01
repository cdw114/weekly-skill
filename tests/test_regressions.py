"""Regression tests for case outputs, deadlines, OCR fallback, and source-linked answers."""
import json
import os
import re
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from dataclasses import asdict
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import output_contract as contract
import pdfparse as parser
import run_case


class DocumentStructureTests(unittest.TestCase):
    def test_reviewed_table_bold_spans_render_without_changing_cell_text(self):
        cell = {"row": 1, "col": 0, "text": "50, 70, 100", "bold_ranges": [[0, 2], [8, 11]]}
        table = {"grid": [["Pressure"], [cell["text"]]],
                 "cells": [{"row": 0, "col": 0, "text": "Pressure"}, cell]}
        self.assertIn("| **50**, 70, **100** |", parser.table_to_markdown(table))
        self.assertIn("<td><strong>50</strong>, 70, <strong>100</strong></td>", parser.table_to_html(table))
        self.assertEqual(table["grid"][1][0], "50, 70, 100")

    def test_narrow_gutter_and_inline_figure_reference(self):
        lines = [parser.Line("Continuous prose", (x, 40+i*12, x+210, 50+i*12), 10, "plain",
                             False, False, 1) for i in range(20) for x in (40, 254)]
        bands, columns = parser._column_regions(lines, 500, 700, 0, 700)
        self.assertEqual(columns, 2)
        self.assertTrue(any(cuts for _, _, _, cuts in bands))
        self.assertIsNone(parser.caption_match("Figure 2 (left panel) shows the measured data."))

    def test_spanning_caption_keeps_three_body_columns_separate(self):
        lines = [parser.Line("A caption spans part of the body gutter", (x, y, x + 250, y + 8),
                             8, "plain", False, False, 2, block_no=col)
                 for y in range(50, 110, 10) for col, x in enumerate((35, 303))]
        for col, (x, label) in enumerate(((35, "left"), (215, "middle"), (395, "right")), 2):
            lines.extend(parser.Line(f"This {label} paragraph carries the next sentence.",
                                     (x, y, x + 164, y + 10), 10, "plain", False, False, 2, block_no=col)
                         for y in range(130, 250, 12))
        hf = {"top_texts": set(), "bottom_texts": set(), "top_limit": 0, "bottom_limit": 700}
        blocks, info = parser.build_page_blocks(2, lines, [], 600, 700, hf, 10)
        self.assertEqual(info["columns"], 3)
        prose = [b.text for b in blocks if "carries the next sentence" in b.text]
        self.assertEqual([text.split()[1] for text in prose], ["left", "middle", "right"])
        for text, label in zip(prose, ("left", "middle", "right")):
            self.assertEqual(text.count(f"This {label} paragraph"), 10)

    def test_unencoded_word_space_uses_character_geometry(self):
        text = "WeatherForecasts(ECMWF)"
        chars = []
        x = 0
        for i, char in enumerate(text):
            if i in (len("Weather"), len("WeatherForecasts")):
                x += 1.2
            chars.append({"c": char, "bbox": (x, 0, x + 5, 9)})
            x += 5
        span = {"chars": chars, "size": 9}
        self.assertEqual(parser._span_text(span, True), "Weather Forecasts (ECMWF)")
        self.assertEqual(parser._span_text(span, False), text)

    def test_numbered_reference_continuation_keeps_both_sources(self):
        hf = {"top_texts": set(), "bottom_texts": set()}
        heading = parser.Line("REFERENCES AND NOTES", (30, 100, 180, 110), 10, "plain", True, False, 2)
        date = parser.Line("22 December 2023", (100, 733, 160, 741), 7, "plain", False, False, 2)
        self.assertEqual(parser.classify_line(heading, 10, 756, hf), "heading")
        self.assertEqual(parser.classify_line(date, 10, 756, hf, in_refs=True), "footer")
        blocks = [parser.Block("a", "reference", 2, (215, 608, 364, 630), text="35. Publisher Centre for"),
                  parser.Block("date", "footer", 2, date.bbox, text=date.text),
                  parser.Block("b", "reference", 2, (403, 50, 548, 65), text="Weather Forecasts, 2014)."),
                  parser.Block("c", "reference", 2, (393, 70, 550, 85), text="36. Next reference.")]
        refs = parser.reference_records(blocks)
        self.assertEqual([r["number"] for r in refs], ["35", "36"])
        self.assertEqual(refs[0]["id"], "a")
        self.assertEqual(refs[0]["supporting_blocks"], ["b"])
        self.assertEqual(refs[0]["text"], "35. Publisher Centre for Weather Forecasts, 2014).")

    def test_detached_damaged_equation_label_keeps_formula_crop_bounds(self):
        formula = parser.Block("p1-b1", "equation", 1, (50, 100, 250, 130), text="ds² = f / r")
        label = parser.Block("p1-b2", "small_text", 1, (320, 105, 360, 120), text="₍₂₋₂)")
        parser.locate_numbered_equations([formula, label])
        self.assertEqual(parser.EQ_TAG_RE.search(label.text)["tag"], "2.2")
        self.assertEqual(label.meta["raw_label_text"], "₍₂₋₂)")
        self.assertEqual(label.bbox[0], 50)
        self.assertTrue(label.meta["requires_source_review"])

    def test_numbered_children_keep_parent_after_intervening_heading(self):
        blocks = [parser.Block("a", "heading", 1, (0, 10, 300, 20), text="5 Main", number="5", level=1),
                  parser.Block("b", "heading", 1, (0, 30, 300, 40), text="5.1 First", number="5.1", level=2),
                  parser.Block("c", "heading", 2, (0, 10, 300, 20), text="Running title", level=1),
                  parser.Block("d", "heading", 2, (0, 50, 300, 60), text="5.2 Second", number="5.2", level=2)]
        tree = parser.build_section_tree(blocks)
        self.assertEqual([n["number"] for n in tree[0]["children"]], ["5.1", "5.2"])
        self.assertEqual(blocks[-1].parent, "a")

    @unittest.skipIf(parser.fitz is None, "requires PyMuPDF")
    def test_stacked_outcomes_split_without_mixing_counts(self):
        with parser.fitz.open() as pdf:
            page = pdf.new_page()
            for y, label, a, b in [(100, "Death or ventilation", "131 (20%)", "80 (13%)"),
                                    (120, "Use of ventilation", "119 (18%)", "85 (14%)")]:
                for x, text in [(50, label), (250, a), (350, b)]:
                    page.insert_text((x, y), text, fontsize=10)
            cells = [{"row": 0, "col": i, "rowspan": 1, "colspan": 1,
                      "bbox": [x, 85, right, 124]} for i, (x, right) in enumerate([(45, 230), (245, 340), (345, 440)])]
            grid, coords = parser.split_numeric_rows(page, [["merged", "131 119", "80 85"]], cells)
            self.assertEqual(grid, [["Death or ventilation", "131 (20%)", "80 (13%)"],
                                    ["Use of ventilation", "119 (18%)", "85 (14%)"]])
            self.assertEqual({c["row"] for c in coords}, {0, 1})

    def test_short_prose_reference_does_not_become_equation(self):
        block = parser.Block("p1-b1", "paragraph", 1, (10, 10, 350, 22),
                             text="The assumptions are described in equation (2.3)")
        parser.locate_numbered_equations([block])
        self.assertEqual(block.kind, "paragraph")

    def test_ruled_numeric_alignment_preserves_column_labels(self):
        lines = []
        for y, row in [(20, ["Outcome", "Arm A", "Arm B"]),
                       (40, ["First", "131", "80"]),
                       (60, ["Second", "119", "85"]),
                       (80, ["Third", "108", "83"])]:
            for x, text in zip((10, 150, 250), row):
                lines.append(parser.Line(text, (x,y,x+40,y+10), 10, "",False,False,1))
        t = parser.ruled_numeric_table(lines, parser.fitz.Rect(0,0,310,100),1)
        self.assertEqual(t["grid"], [["Outcome","Arm A","Arm B"],["First","131","80"],
                                    ["Second","119","85"],["Third","108","83"]])
        self.assertEqual(t["col_count"],3)

    def test_embedded_font_suffixes_identify_numbered_headings(self):
        self.assertEqual(parser._span_style({"font":"AdvOT9d60b855.B"}), (True, False))
        bold, italic = parser._span_style({"font":"AdvOTb4af3d5d.I"})
        line=parser.Line("6.1. Synthetic Source Models and Data",(10,10,250,20),10,"",bold,italic,1)
        self.assertTrue(parser.section_line(line,10))

    def test_numbered_inequality_is_detected_without_repairing_the_operator(self):
        line = parser.Line("gN^>l. (2.4)",(10,10,200,24),13,"",False,False,1)
        self.assertTrue(parser.is_equation_like(line))
        b=parser.Block("p1-b1","paragraph",1,line.bbox,lines=[line],text=line.text)
        parser.locate_numbered_equations([b])
        self.assertEqual(b.kind,"equation")
        self.assertIn("^>",b.text)
        self.assertTrue(b.meta["requires_source_review"])

    def test_keyword_labels_and_separators(self):
        for text, expected in (
            ("Index terms：polymer; metal", ["polymer", "metal"]),
            ("关键词：高分子、玻璃化温度，流变学", ["高分子", "玻璃化温度", "流变学"]),
            ("Keywords: 2,4-D; DSC, DMA", ["2,4-D", "DSC", "DMA"]),
        ):
            with self.subTest(text=text):
                block = parser.Block("p1-b02", "keywords", 1, (5, 5, 80, 15), text=text)
                self.assertEqual(parser.extract_doc_metadata([block])["keywords"], expected)

    def test_mixed_language_question_matches_requested_table_and_model(self):
        grid = [["Method", "Dev", "Test"], ["Alpha Base", "5.9", "4.1"], ["Alpha Large", "7.8", "6.3"]]
        blocks, tables = [], []
        for n in ("1", "2"):
            bid = "p1-b0" + n
            cells = [{"row": r, "col": c, "colspan": 1, "text": v, "bbox": [c*8, r*5, c*8+8, r*5+5]}
                     for r, row in enumerate(grid) for c, v in enumerate(row)]
            blocks.append({"id": bid, "page": 1, "type": "table", "text": "", "bbox": [0, 0, 24, 15]})
            tables.append({"id": bid, "number": n, "cells": cells, "grid": grid})
        q = "表2中 ALPHA_LARGE 的 Test 准确率是多少？"
        a, = parser.answer_questions({"tables": tables, "blocks": blocks}, [q])
        self.assertEqual(a["answer_block"], "p1-b02")
        self.assertEqual(a["table_context"]["row_label"], "Alpha Large")
        self.assertIn("Test: 6.3", a["answer"])
        self.assertTrue(a["requires_verification"])

    def test_numbered_subheading_without_bold_and_display_math(self):
        heading = parser.Line("3.1 MNIST CLASSIFICATION", (60, 120, 245, 132), 10, "plain", False, False, 2)
        prose = parser.Line("The activation function is xΦ(x), where Φ(x) is the Gaussian CDF.",
                            (60, 200, 450, 212), 10, "plain", False, False, 2, meta={"display_math": True})
        equation = parser.Line("y = α × x  (1)", (220, 250, 370, 261), 10, "plain", False, False, 2)
        hf = {"top_texts": set(), "bottom_texts": set(), "top_limit": 0, "bottom_limit": 792}
        self.assertEqual(parser.classify_line(heading, 10, 792, hf), "heading")
        self.assertEqual(parser.classify_line(prose, 10, 792, hf), "body")
        self.assertEqual(parser.classify_line(equation, 10, 792, hf), "equation")
        label = parser.Line("0 50 100 150 200", (60, 680, 180, 690), 8, "plain", False, False, 2)
        self.assertNotEqual(parser.classify_line(label, 10, 792, hf), "footnote")
        self.assertIsNone(parser.caption_match("Figure 1 shows a rise in the measured signal."))

    def test_above_threshold_empty_content_is_localized(self):
        case = {"output_contract": {"required": ["authors"]}}
        result = {"status": {"state": "success"},
                  "result": {"document": {"title": "arXiv:1234.5678", "abstract": None, "reference_count": 0},
                             "sections": [{"id": "p2-b01", "level": 1, "number": "3", "children": []}],
                             "references": [{"id": "p3-b02", "page": 3, "text": "References"}],
                             "figures": [{"page": 2, "figure_region": [0, 0, 100, 120]}],
                             "footnotes": [{"id": "p2-b02", "page": 2, "bbox": [5, 5, 15, 15]}]},
                  "evidence": {"pages": [{"page": 1}], "block_index": [
                      {"id": "p1-b02", "page": 1, "type": "abstract_label", "text": "Abstract"},
                      {"id": "p2-b05", "page": 2, "type": "paragraph", "text": "3.1 MNIST CLASSIFICATION"}]},
                  "uncertainty": {}}
        run_case.update_content_review(case, result)
        self.assertEqual(result["status"]["state"], "partial")
        diagnoses = {item["field"]: item for item in result["uncertainty"]["content_review"]}
        self.assertEqual(set(diagnoses), {"document.title", "document.authors", "document.abstract",
                                        "document.reference_count", "references", "sections", "footnotes"})
        self.assertEqual(diagnoses["sections"]["block"], "p2-b05")
        self.assertEqual(diagnoses["document.abstract"]["page"], 1)

    def test_table_continuation_requires_more_than_matching_headers(self):
        def table(page, index, number, caption):
            return {"page": page, "table_index": index, "number": number, "caption": caption,
                    "col_count": 2, "bbox": [54, 30, 460, 220], "cells": [{"text": "Temperature (K)"}]}

        tables = [table(1, 0, "1", "Temperature"), table(2, 1, "2", "Temperature"),
                  table(3, 2, "2", "Temperature (continued)")]
        parser.table_continuations(tables)
        self.assertNotIn("continued_from", tables[1])
        self.assertEqual(tables[2]["continued_from"], 1)
        self.assertEqual(tables[1]["continued_by"], 2)

    def test_table_question_preserves_column_unit_and_cell_bbox(self):
        grid = [["Method", "Temperature (K)"], ["Control", "290"], ["Anneal", "315"]]
        cells = [{"row": row, "col": col, "rowspan": 1, "colspan": 1, "text": text,
                  "bbox": [10 + 40 * col, 20 + 12 * row, 45 + 40 * col, 30 + 12 * row]}
                 for row, values in enumerate(grid) for col, text in enumerate(values)]
        table = {"id": "p1-b05", "number": "1", "caption": "Furnace calibration", "header_rows": 1,
                 "cells": cells, "grid": grid}
        block = {"id": table["id"], "type": "table", "page": 1, "bbox": [10, 20, 85, 60], "text": ""}
        answer = parser.answer_questions({"tables": [table], "blocks": [block]},
                                         ["What was the Anneal temperature in Table 1?"])[0]
        self.assertEqual(answer["answer_block"], "p1-b05")
        self.assertEqual(answer["table_context"]["row_label"], "Anneal")
        self.assertEqual(answer["table_context"]["cells"][-1]["column"], "Temperature (K)")
        self.assertEqual(answer["table_context"]["cells"][-1]["value"], "315")
        self.assertTrue(answer["requires_verification"])

    @unittest.skipIf(parser.fitz is None, "requires PyMuPDF")
    def test_plot_strokes_do_not_supply_a_table_grid(self):
        with parser.fitz.open() as pdf:
            page = pdf.new_page()
            page.draw_line((105, 70), (105, 190))
            page.draw_line((105, 190), (470, 190))
            caption = parser.Line("Figure 1: Signal measurements", (110, 215, 260, 228),
                                  10, "plain", False, False, 1)
            figures = parser.figure_regions(page, [caption])
            self.assertEqual(figures[0][1], [105, 70, 470, 190])
            spurious = {"bbox": [106, 75, 460, 180], "row_count": 2, "col_count": 2,
                        "cells": [{"text": "0"}, {"text": "1"}, {"text": "2"}, {"text": "3"}]}
            with patch.object(parser, "extract_tables", return_value=[spurious]):
                tables, unresolved = parser.page_tables(page, 1, [caption], [], figures)
            self.assertEqual((tables, unresolved), ([], []))

    @unittest.skipIf(parser.fitz is None, "requires PyMuPDF")
    def test_ocr_crop_coordinates_are_translated_back_to_page(self):
        with parser.fitz.open() as pdf:
            page = pdf.new_page()
            local = parser.Line("315 K", (5, 8, 30, 22), 10, "ocr:tesseract", False, False, 1,
                                meta={"ocr_conf": 0.95})
            image = types.SimpleNamespace(width=100)
            with patch.object(parser, "render_page", return_value=image), patch.object(
                parser, "_run_tesseract_cli", return_value=[local]
            ), patch("shutil.which", return_value=sys.executable):
                lines, _ = parser.ocr_page(page, "tesseract", "eng", 144, clip=(40, 60, 140, 160))
            self.assertEqual(lines[0].bbox, (45, 68, 70, 82))

    @unittest.skipUnless(os.environ.get("WEEKLY_GELU_PDF"), "provide the original public GELU PDF")
    def test_public_gelu_first_output_preserves_structure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pdf = Path(os.environ["WEEKLY_GELU_PDF"]).resolve(strict=True)
            exit_code = run_case.main(["--pdf", str(pdf), "--case", str(root/"gelu-case.json"),
                                       "--out", str(root/"output"), "--work", str(root/"work"), "--ocr", "off"])
            self.assertEqual(exit_code, 0)
            result = json.loads((root/"output"/"result.json").read_text(encoding="utf-8"))
        document = result["result"]["document"]
        self.assertEqual(document["title"].casefold(), "gaussian error linear units (gelus)")
        self.assertIn("Dan Hendrycks", document["authors"])
        self.assertIn("Kevin Gimpel", document["authors"])
        self.assertIn("network activation function", document["abstract"])
        self.assertIn("standard Gaussian cumulative distribution function", document["abstract"])
        chapters = result["result"]["sections"]
        chapters = next(ch["children"] for ch in chapters if ch["level"] == 0)
        experiments = next(ch for ch in chapters if ch["number"] == "3")
        self.assertEqual([ch["number"] for ch in experiments["children"]], ["3.1", "3.2", "3.3", "3.4", "3.5"])
        tables = result["result"]["tables"]
        self.assertEqual([(t["page"], t["number"], t["cols"]) for t in tables], [(9, "1", 3)])
        self.assertIn("| Layer Type | # channels | x, y dimension |", tables[0]["markdown"])
        self.assertIn("| raw RGB input | 3 | 32 |", tables[0]["markdown"])
        self.assertTrue(all(re.search(r"[A-Za-z]{3,}", note["text"]) for note in result["result"]["footnotes"]))
        references = result["result"]["references"]
        self.assertGreater(len(references), 0)
        self.assertEqual(document["reference_count"], len(references))
        self.assertTrue(all(ref["text"].strip().casefold() != "references" for ref in references))

    @unittest.skipUnless(os.environ.get("WEEKLY_GELU_PDF"), "provide the public GELU PDF")
    def test_gelu_reproduction_questions_preserve_scope_and_formula_evidence(self):
        queries = [
            ("What is the exact GELU activation and its Gaussian mean and standard deviation?", "xΦ(x)", "σ = 1"),
            ("What are the constants in the tanh and sigmoid approximations to GELU?", "0.044715", "1.702"),
            ("What value of alpha does ELU use in Figure 1?", "α = 1", "Figure 1"),
            ("What are the network depth, width, epochs, and batch size in MNIST classification?", "8-layer", "50 epochs"),
            ("Which learning rates and number of runs are used in MNIST classification?", "10⁻⁵", "five runs"),
            ("What is the number of input channels for raw RGB input in Table 1?", "# channels: 3", "raw RGB input"),
        ]
        with tempfile.TemporaryDirectory() as temp:
            doc = parser.parse_document(os.environ["WEEKLY_GELU_PDF"], temp, ocr="off", quiet=True,
                                        questions=[item[0] for item in queries])
            exact = next(e for e in doc["equations"] if "erf(" in e["text"] and e["page"] == 2)
            self.assertIn("erf(x/sqrt(2))", exact["text"])
            self.assertIn("(1)/(2)", exact["text"])
            self.assertGreater(len(exact["raw_fragments"]), 1)
            self.assertTrue((Path(temp)/exact["source_crop"]).is_file())
            approx_eq = next(e for e in doc["equations"] if "0.044715" in e["text"] and e["page"] == 2)
            self.assertIn("sqrt(2/π)", approx_eq["text"])
            self.assertIn("x³", approx_eq["text"])
        self.assertEqual(len(doc["answers"]), len(queries))
        for answer, (q, left, right) in zip(doc["answers"], queries):
            with self.subTest(q=q):
                self.assertIn(left, answer["answer"])
                self.assertIn(right, answer["answer"])
                self.assertTrue(answer["requires_verification"])
        approx = doc["answers"][1]
        self.assertNotIn("�", approx["answer"])
        self.assertIn("sqrt(2/π)", approx["answer"])
        self.assertGreaterEqual(sum(hit["type"] == "equation" for hit in approx["evidence"]), 2)
        self.assertEqual(doc["figures"][0]["page"], 2)
        self.assertIn("α = 1", doc["figures"][0]["caption"])
        self.assertEqual(doc["answers"][5]["table_context"]["page"], 9)

    @unittest.skipUnless(os.environ.get("WEEKLY_ATTENTION_PDF") and os.environ.get("WEEKLY_BERT_PDF"),
                         "provide the original public Attention and BERT PDFs")
    def test_public_papers_keep_author_rows_and_reading_order(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for sample_name, env, author_names in (
                ("attention", "WEEKLY_ATTENTION_PDF", ["Ashish Vaswani", "Llion Jones", "Illia Polosukhin"]),
                ("bert", "WEEKLY_BERT_PDF", ["Jacob Devlin", "Ming-Wei Chang", "Kenton Lee", "Kristina Toutanova"]),
            ):
                with self.subTest(sample=sample_name):
                    pdf = Path(os.environ[env]).resolve(strict=True)
                    doc = parser.parse_document(str(pdf), str(root/sample_name), ocr="off", quiet=True)
                    metadata = doc["document"]
                    for author in author_names:
                        self.assertIn(author, metadata["authors"])
                    self.assertNotIn("@", metadata["authors"])
                    if sample_name == "attention":
                        self.assertTrue(metadata["abstract"].endswith("limited training data."))
                        self.assertNotIn("Equal contribution", metadata["abstract"])
                        table = next(t for t in doc["tables"] if t["number"] == "1")
                        self.assertEqual((table["page"], table["col_count"]), (6, 4))
                        self.assertTrue(all(t["page"] < 13 for t in doc["tables"]))
                    else:
                        self.assertTrue(metadata["abstract"].startswith("We introduce a new language representation"))
                        self.assertNotIn("There are two existing strategies", metadata["abstract"])
                        headings = [b["number"] for b in doc["blocks"] if b["type"] == "heading"]
                        self.assertLess(headings.index("2.1"), headings.index("2.2"))
                        self.assertLess(headings.index("3.2"), headings.index("4"))
                        table = next(t for t in doc["tables"] if t["number"] == "1")
                        self.assertEqual((table["page"], table["col_count"]), (6, 10))
                        indexed = {t["number"]: t for t in doc["tables"]}
                        for n, last in (("2", ["86.2", "92.2", "87.4", "93.2"]),
                                        ("3", ["78.7", "81.9", "80.0", "83.1"])):
                            t = indexed[n]
                            self.assertEqual((t["page"], t["col_count"], t["header_rows"]), (7, 5, 2))
                            self.assertEqual(t["grid"][1][1:], ["EM", "F1", "EM", "F1"])
                            self.assertEqual(t["grid"][-1][1:], last)
                            self.assertEqual([c["colspan"] for c in t["cells"] if c["row"] == 0], [1, 2, 2])
                            self.assertIn("| System | Dev / EM | Dev / F1 | Test / EM | Test / F1 |", t["markdown"])
                        self.assertRegex(indexed["3"]["html"], r"(?s)<td>SLQA\+ \(Single\)</td>\s+<td>-</td>\s+"
                                                               r"<td></td>\s+<td>71\.4</td>\s+<td>74\.4</td>")
                        self.assertFalse(any(b["type"] == "table_caption" and b["number"] == "6" and b["page"] == 8
                                             for b in doc["blocks"]))
                        answer, = parser.answer_questions(doc, ["表4中 BERT_LARGE 在 SWAG 上的 Test 准确率是多少？"])
                        self.assertEqual(answer["answer_block"], indexed["4"]["id"])
                        self.assertIn("Test: 86.3", answer["answer"])


class OutputContractTests(unittest.TestCase):
    @unittest.skipIf(parser.fitz is None, "requires PyMuPDF")
    def test_reviewed_outline_and_pages_export_together(self):
        import delivery
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pdf = root/"paper.pdf"
            with parser.fitz.open() as source:
                page = source.new_page()
                page.insert_text((60, 100), "1 Methods", fontsize=16)
                page.insert_text((60, 140), "The observed value was 32 units in this experiment.", fontsize=11)
                source.save(pdf)
            out = root/"out"
            doc = parser.parse_document(str(pdf), str(out), ocr="off", quiet=True)
            heading = next(b for b in doc["blocks"] if b["type"] == "heading")
            result = {"status": doc["status"], "result": {
                "sections": [{"id": heading["id"], "title": "Verified methods", "number": "1",
                              "level": 1, "page": 1, "children": [], "block_ids": []}],
                "tables": [], "equations": doc["equations"]}}
            delivery.synchronize(result, out)
            self.assertIn("1 Verified methods", (out/"document.md").read_text(encoding="utf8"))
            self.assertIn("1 Verified methods", (out/"pages/page_001.txt").read_text(encoding="utf8"))
            self.assertNotIn("Verified methods", (out/"initial-document.md").read_text(encoding="utf8"))
            self.assertEqual(delivery.errors(result, out), [])
            (out/"pages/page_001.txt").write_text("stale", encoding="utf8")
            self.assertTrue(delivery.errors(result, out))

    def test_finalize_downgrades_stale_success_with_missing_requested_equation(self):
        from argparse import Namespace
        with tempfile.TemporaryDirectory() as temp:
            result = {"case_id": "one", "status": {"state": "success","notes": [],
                      "pages_total": 1, "pages_parsed": 1}, "result": {"questions": [], "equations": []},
                      "uncertainty": {}, "evidence": {}}
            run_case.write_result(temp, result)
            args=Namespace(out=temp, finalize=True, case=str(Path(temp)/"case.json"),
                           task=None, questions=None)
            with redirect_stdout(StringIO()):
                run_case._validate({"case_id":"one","required_equations":["2.1"]},args,True)
            saved=json.loads((Path(temp)/"result.json").read_text(encoding="utf8"))
            self.assertEqual(saved["status"]["state"],"partial")
            self.assertTrue(saved["uncertainty"]["content_review"])

    def test_delivery_hash_detects_changed_export_or_reviewed_body(self):
        import delivery
        result = {"result": {"sections": []}}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("document.json", "document.md"):
                (root/name).write_text("Original", encoding="utf8")
            import hashlib
            result["delivery"] = {"body_sha256": hashlib.sha256(
                json.dumps(result["result"], sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                "files": {name: delivery.digest(root/name) for name in ("document.json", "document.md")}}
            self.assertEqual(delivery.errors(result, temp), [])
            (root/"document.md").write_text("Outdated", encoding="utf8")
            result["result"]["sections"].append({"title": "Reviewed"})
            self.assertEqual(len(delivery.errors(result, temp)), 2)

    def test_finalize_keeps_multiple_reviewed_sources_and_checks_numbered_targets(self):
        first = {"id": "p1-b01", "page": 1, "bbox": [1, 2, 3, 4], "text": "Calibration protocol"}
        second = {"id": "p2-b01", "page": 2, "bbox": [1, 2, 3, 4], "text": "Recorded value 21 K"}
        q = {"question": "What does Table 2 report?", "answer": "21 K", "status": "verified",
             "answer_block": first["id"], "supporting_blocks": [second["id"]], "requires_verification": True}
        case = {"output_contract": ["tables"]}
        r = {"status": {"state": "partial"}, "result": {"questions": [q], "tables": [{"number":"1"}]},
             "uncertainty": {}, "evidence": {"block_index": [first, second]}}
        contract.complete_verified_answers(r, [q])
        self.assertEqual([hit["id"] for hit in q["evidence"]], [first["id"], second["id"]])
        self.assertEqual(r["changes"][0]["source_blocks"], [first["id"], second["id"]])
        self.assertEqual(contract.evidence_errors(case, r, "."), ["result.tables: explicitly requested table 2 is missing"])
        r["result"]["tables"].append({"number": "2"})
        self.assertEqual(contract.evidence_errors(case, r, "."), [])
        q["supporting_blocks"].append("absent")
        self.assertTrue(contract.evidence_errors(case, r, "."))
    def test_optional_field_is_checked_and_markdown_is_projected_as_file(self):
        case = {"output_contract": {"type": "object", "required": ["content_markdown"],
                                    "properties": {"content_markdown": {"type": "file"},
                                                   "reviewed": {"type": "boolean"}}}}
        result = {"case_id": "review", "status": {"state": "success", "notes": []},
                  "result": {"document": {"title": "Paper"}}, "evidence": {}, "uncertainty": {}}
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp)/"document.md").write_text("# Paper", encoding="utf8")
            contract.project_case_fields(case, result, {}, temp)
            self.assertEqual(result["content_markdown"], "document.md")
            self.assertFalse(contract.contract_errors(case, result, temp))
            result.update(reviewed="true")
            self.assertEqual(contract.contract_errors(case, result, temp), ["reviewed: expected boolean"])

    def test_reviewed_answer_drops_context_from_a_different_block(self):
        source = {"id": "p2-b01", "page": 2, "bbox": [1, 2, 3, 4], "text": "New source"}
        result = {"uncertainty": {}, "evidence": {"block_index": [source]}}
        for has_id in (False, True):
            with self.subTest(has_id=has_id):
                context = {"page": 1, **({"block_id": "p1-b02"} if has_id else {})}
                answer = {"question": "Which model?", "answer": "Baseline", "status": "verified",
                          "answer_block": source["id"], "table_context": context,
                          "evidence": [{"id": "p1-b02", "contains_answer": True}], "requires_verification": True}
                contract.complete_verified_answers(result, [answer])
                self.assertNotIn("table_context", answer)
                self.assertEqual(answer["evidence"][0]["id"], source["id"])
                self.assertFalse(answer["requires_verification"])

    def test_questions_from_task_and_json_objects_reach_the_result(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            task = root/"task.md"
            task.write_text("1. 单位？\n10. What is the mean?\n（11）样本数？\n~~~\n- 示例？\n~~~\n"
                            "- Is x > 2?\n- Is x < 2?\n", encoding="utf-8-sig")
            questions = root/"q.json"
            questions.write_text('{"questions":[{"id":"q1","query":"What is the mean?"}]}', encoding="utf8")
            self.assertEqual(run_case.collect_questions({"tasks": {"questions": [{"text":"单位？"}]}}, task, questions),
                             ["What is the mean?", "单位？", "样本数？", "Is x > 2?", "Is x < 2?"])

    def test_markdown_inline_and_unknown_required_field(self):
        case = {"output_contract": {"properties": {"markdown": {"type": "string"},
                                                    "translation": {"type": "object"}},
                                    "required": ["markdown", "translation"]}}
        result = {"case_id": "demo", "result": {"document": {"title": "Demo"}},
                  "status": {"state": "success", "notes": []}, "evidence": {}, "uncertainty": {}}
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp)/"document.md").write_text("# Demo\n", encoding="utf-8")
            contract.project_case_fields(case, result, {}, temp)
        self.assertEqual(result["markdown"], "# Demo\n")
        self.assertEqual(result["status"]["state"], "partial")
        self.assertEqual(result["uncertainty"]["contract_errors"], ["translation: missing"])

    def test_nested_types_and_file_path(self):
        case = {"output_contract": {"fields": [
            {"name": "markdown", "type": "file"},
            {"name": "metadata", "type": "object", "required": ["pages"],
             "properties": {"pages": {"type": "integer"}}},
        ], "artifacts": ["preview.png"]}}
        result = dict.fromkeys(contract.BASE_FIELDS)
        result.update(markdown="../outside.md", metadata={"pages": True})
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp)/"document.md").touch()
            self.assertEqual(len(contract.contract_errors(case, result, temp)), 3)
            (Path(temp)/"preview.png").touch()
            result.update(markdown="document.md", metadata={"pages": 3})
            self.assertFalse(contract.contract_errors(case, result, temp))

    def test_invalid_final_answer_source_is_rejected(self):
        box = [10, 20, 30, 40]
        hit = {"id": "p2-b01", "page": 2, "bbox": box}
        result = {"case_id": "demo", "status": {"state": "success", "pages_total": 2, "pages_parsed": 2}, "uncertainty": {},
                  "evidence": {"block_index": [hit]},
                  "result": {"questions": [{"question": "How many?", "answer": "3", "status": "verified",
                                             "answer_block": hit["id"], "evidence": [{**hit, "page": 1}]}]}}
        self.assertTrue(contract.evidence_errors({"case_id": "demo"}, result, "."))
        result["result"]["questions"][0]["evidence"] = [hit]
        self.assertFalse(contract.evidence_errors({"case_id": "demo"}, result, "."))

    def test_cli_rejects_partial_success_missing_files_and_stale_answers(self):
        hit = {"id": "p1-b01", "page": 1, "bbox": [10, 20, 30, 40]}
        verified = {"question": "What was recorded?", "answer": "315 K", "status": "verified",
                    "answer_block": hit["id"], "evidence": [hit]}
        case = {"case_id": "review", "output_contract": ["answers"]}
        result = {"case_id": "review", "status": {"state": "success", "pages_total": 3, "pages_parsed": 1,
                                                 "pages_unreadable": [1]},
                  "uncertainty": {}, "result": {"questions": [verified]},
                  "answers": [{**verified, "status": "candidate"}],
                  "evidence": {"block_index": [hit], "artifacts": {"document_md": "missing.md"}}}
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(StringIO()) as output:
            root = Path(temp)
            case_path = root/"case.json"
            case_path.write_text(json.dumps(case), encoding="utf-8")
            run_case.write_result(root, result)
            args = ["--case", str(case_path), "--out", temp, "--validate-result"]
            self.assertEqual(run_case.main(args), 1)
            errors = json.loads(output.getvalue())["errors"]
        for expected in ("pages_parsed", "unreadable", "missing.md", "differs from result.questions"):
            self.assertTrue(any(expected in error for error in errors), errors)

    def test_missing_input_keeps_case_and_failed_contract(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            case = root/"case.json"
            case.write_text(json.dumps({"case_id": "missing-demo", "pdf": "missing.pdf",
                                        "output_contract": ["translation"]}), encoding="utf-8")
            rc = run_case.main(["--case", str(case), "--out", str(root/"out"), "--work", str(root/"work")])
            result = json.loads((root/"out/result.json").read_text(encoding="utf-8"))
        self.assertEqual(rc, 2)
        self.assertEqual(result["case_id"], "missing-demo")
        self.assertEqual(result["status"]["state"], "failed")
        self.assertIn("missing.pdf", result["status"]["reason"])
        self.assertEqual(result["uncertainty"]["contract_errors"], ["translation: missing"])


class OCRAndEvidenceTests(unittest.TestCase):
    def test_native_worker_logs_do_not_interfere_with_ocr_results(self):
        line = parser.Line("扫描文字", (10, 20, 200, 50), 12, "ocr:tesseract", False, False, 0)

        def worker(*args, **kwargs):
            request = json.loads(kwargs["input"])
            Path(request["output"]).write_text(json.dumps([asdict(line)]), encoding="utf-8")
            return subprocess.CompletedProcess(args[0], 0, "Native library progress\n", "")

        with patch.object(subprocess, "run", side_effect=worker):
            result = parser._run_ocr_attempt("scan.pdf", 1, "tesseract", "chi_sim", 200, None, 5)
        self.assertEqual(result[0].text, line.text)
        self.assertEqual(tuple(result[0].bbox), line.bbox)

    def test_primary_pdf_overrides_earlier_supplement_and_missing_primary_is_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/"a-supplement.pdf").touch()
            paper = root/"z-main-paper.pdf"
            paper.touch()
            materials = [{"path": "a-supplement.pdf", "role": "supplement"},
                         {"path": "z-main-paper.pdf", "role": "paper"}]
            self.assertEqual(run_case.find_pdf({"materials": materials}, str(root/"case.json"), []), str(paper.resolve()))
            with self.assertRaisesRegex(ValueError, "multiple candidate PDFs"):
                run_case.find_pdf({}, str(root/"case.json"), [])
            paper.unlink()
            with self.assertRaisesRegex(FileNotFoundError, "z-main-paper.pdf"):
                run_case.find_pdf({"materials": materials}, str(root/"case.json"), [])

    def test_ocr_crash_and_empty_output_fall_through(self):
        line = parser.Line("中文文献正文", (5, 8, 40, 12), 12, "ocr:tesseract", False, False, 0,
                           meta={"ocr_conf": 0.94})
        with patch.object(parser, "_run_ocr_attempt", side_effect=[RuntimeError("failed"), [], [line]]) as attempt:
            notes = []
            lines, source = parser.ocr_with_fallback("scan.pdf", 1, ["rapidocr", "paddleocr", "tesseract"],
                                                     "chi_sim+eng", 200, None, time.monotonic() + 10, notes)
        self.assertEqual(attempt.call_count, 3)
        self.assertEqual((lines, source), ([line], "tesseract"))
        self.assertIn("failed", notes[0])
        self.assertIn("returned no text", notes[1])

    def test_deadline_stops_before_engine(self):
        with patch.object(parser, "_run_ocr_attempt") as attempt:
            notes = []
            result = parser.ocr_with_fallback("scan.pdf", 2, ["rapidocr"], "eng", 200, None, 0, notes)
        attempt.assert_not_called()
        self.assertEqual(result, ([], ""))
        self.assertIn("page 2", notes[0])

    def test_page_range_is_bounded_and_ordered(self):
        self.assertEqual(parser.parse_page_range("8,2,2,1-3,3-99999999", 5), [1, 2, 3, 4, 5])

    def test_zero_budget_keeps_a_parse_result_without_touching_pages(self):
        class ThreePageDocument:
            needs_pass = False

            def __len__(self):
                return 3

            def __getitem__(self, _index):
                raise AssertionError("expired run tried to access a page")

            def close(self):
                pass

        fitz = types.SimpleNamespace(open=lambda _path: ThreePageDocument(), version=("test",))
        with tempfile.TemporaryDirectory() as temp, patch.object(parser, "fitz", fitz):
            root = Path(temp)
            (root/"dummy.pdf").touch()
            (root/"case.json").write_text('{"case_id":"cutoff","pdf":"dummy.pdf"}', encoding="utf-8")
            code = run_case.main(["--case", str(root/"case.json"), "--work", str(root/"work"), "--out", str(root/"out"),
                                  "--lang", "eng", "--ocr", "off", "--max-seconds", "0"])
            result = json.loads((root/"out/result.json").read_text(encoding="utf-8"))
        self.assertEqual(code, 0)
        self.assertEqual(result["status"]["state"], "partial")
        self.assertEqual(result["status"]["pages_parsed"], 0)
        self.assertEqual(result["uncertainty"]["not_done"], [1, 2, 3])

    def test_encrypted_case_preserves_case_id(self):
        fixture = types.SimpleNamespace(needs_pass=True, authenticate=lambda _password: 0, close=lambda: None)
        with tempfile.TemporaryDirectory() as temp, patch.object(parser, "fitz", types.SimpleNamespace(open=lambda _p: fixture)):
            root = Path(temp)
            (root/"encrypted.pdf").touch()
            case = root/"case.json"
            case.write_text('{"case_id":"e1","pdf":"encrypted.pdf"}', encoding="utf-8")
            rc = run_case.main(["--case", str(case), "--lang", "eng", "--out", str(root/"out"), "--work", str(root/"work")])
            result = json.loads((root/"out/result.json").read_text(encoding="utf-8"))
        self.assertEqual(rc, 2)
        self.assertEqual(result["case_id"], "e1")
        self.assertIn("encrypted PDF", result["status"]["reason"])

    def test_candidate_cites_selected_block_and_stays_unverified(self):
        doc = {"tables": [], "blocks": [
            {"id": "p1-b01", "page": 1, "bbox": [1, 2, 3, 4], "flags": [], "type": "paragraph",
             "text": "The measured temperature was 315 K under steady operation."},
            {"id": "p1-b02", "page": 1, "bbox": [5, 6, 7, 8], "flags": [], "type": "paragraph",
             "text": "Pressure was measured after startup."},
        ]}
        answer = parser.answer_questions(doc, ["What was the measured temperature?"])[0]
        self.assertIn("315 K", answer["answer"])
        self.assertEqual(answer["answer_block"], "p1-b01")
        self.assertEqual(answer["status"], "candidate")
        self.assertTrue(answer["requires_verification"])
        self.assertTrue(answer["evidence"][0]["contains_answer"])

    def test_missing_geometry_is_not_emitted_as_a_location(self):
        line = parser.Line("有文字但缺少坐标", (0, 0, 100, 20), 10, "ocr:ocr-tool", False, False, 1,
                           meta={"geometry": "unknown", "uncertain": True})
        block = parser.make_block([line], "paragraph", 1).to_dict(include_lines=True)
        self.assertIsNone(block["bbox"])
        self.assertIsNone(block["lines"][0]["bbox"])
        self.assertIn("uncertain", block["flags"])


@unittest.skipIf(parser.fitz is None, "PyMuPDF unavailable")
class PDFIntegrationTests(unittest.TestCase):
    def test_duplicate_numbers_export_unique_table_files_and_check_identity(self):
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(StringIO()):
            root = Path(temp)
            pdf, out = root/"two_tables.pdf", root/"out"
            with parser.fitz.open() as document:
                page = document.new_page()
                for n, y in enumerate((180, 450), 1):
                    page.insert_text((80, y-18), f"Table 1: Laboratory {n} distinct measurements", fontsize=10)
                    for x in (80, 210, 340):
                        page.draw_line((x, y), (x, y+68))
                    for offset in (0, 22, 44, 68):
                        page.draw_line((80, y+offset), (340, y+offset))
                    values = [("Material", "Temperature (K)"), ("Control", str(280+n*20)), ("Sample", str(280+n*40))]
                    for i, (label, value) in enumerate(values):
                        page.insert_text((86, y+15+22*i), label, fontsize=9)
                        page.insert_text((219, y+15+22*i), value, fontsize=9)
                document.save(pdf)
            args = ["--pdf", str(pdf), "--out", str(out), "--work", str(root/"work"), "--ocr", "off"]
            self.assertEqual(run_case.main(args), 0)
            result = run_case._read_json(out/"result.json")
            tables = result["result"]["tables"]
            self.assertEqual([table["number"] for table in tables], ["1", "1"])
            exports = [table["files"] for table in tables]
            self.assertEqual(len({path for files in exports for path in files.values()}), 6)
            grids = [run_case._read_json(out/files["json"]) for files in exports]
            self.assertEqual([grid["id"] for grid in grids], [table["id"] for table in tables])
            self.assertEqual([grid["grid"][2][1] for grid in grids], ["320", "360"])
            self.assertEqual(run_case.main(args + ["--validate-result"]), 0)
            (out/exports[0]["json"]).write_bytes((out/exports[1]["json"]).read_bytes())
            grids[1]["input_sha256"] = "another-input"
            (out/exports[1]["json"]).write_text(json.dumps(grids[1]), encoding="utf8")
            (out/exports[0]["html"]).unlink()
            altered = run_case._read_json(out/"document.json")
            altered["input"]["sha256"] = "another-input"
            (out/"document.json").write_text(json.dumps(altered), encoding="utf8")
            errors = contract.evidence_errors({}, result, out)
            self.assertTrue(any("checksum differs" in error for error in errors), errors)
            self.assertTrue(any("different table" in error for error in errors), errors)
            self.assertTrue(any("different input PDF checksum" in error for error in errors), errors)
            self.assertTrue(any("missing html export" in error for error in errors), errors)
            self.assertEqual(run_case.main(args + ["--validate-result"]), 1)

    def test_raster_body_beneath_selectable_header_is_read(self):
        if not shutil.which("tesseract"):
            self.skipTest("Tesseract unavailable")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pdf = root/"mixed.pdf"
            phrase = "Measured capacitor leakage current was 41 microamperes"
            heading = "North laboratory document register and revision page"
            with parser.fitz.open() as native, parser.fitz.open() as mixed:
                scan = native.new_page(width=500, height=630)
                scan.insert_text((45, 85), phrase + ".", fontsize=15)
                scan.insert_text((45, 120), "The test voltage was held at 10 V.", fontsize=15)
                page = mixed.new_page()
                page.insert_text((45, 45), heading, fontsize=13)
                page.insert_image(parser.fitz.Rect(40, 90, 555, 741), pixmap=scan.get_pixmap(dpi=150))
                page.insert_text((48, 787), "Internal archive copy distributed by research services", fontsize=10)
                mixed.save(pdf)
            unread = parser.parse_document(str(pdf), str(root/"off"), ocr="off", quiet=True)
            self.assertEqual(unread["status"]["state"], "partial")
            self.assertEqual(unread["status"]["pages_unreadable"], [1])
            read = parser.parse_document(str(pdf), str(root/"ocr"), ocr="tesseract", dpi=220, quiet=True)
            self.assertEqual(read["pages"][0]["text_source"], "text_layer+ocr:tesseract", read["status"]["notes"])
            self.assertEqual(read["status"]["pages_ocr"], [1])
            text = " ".join(b["text"] for b in read["blocks"])
            self.assertEqual(text.count(heading), 1)
            b = next(b for b in read["blocks"] if phrase in b["text"])
            self.assertIn("ocr", b["flags"])
            self.assertTrue(parser.fitz.Rect(40, 90, 555, 741).contains(parser.fitz.Rect(b["bbox"])))

    def test_standalone_finalize_and_recoverable_retries_keep_the_previous_delivery(self):
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(StringIO()):
            root = Path(temp)
            pdf = root/"paper.pdf"
            with parser.fitz.open() as document:
                document.new_page().insert_text((60, 100), "The published result includes a complete native text page.")
                document.save(pdf)
            out = root/"out"
            parse = ["--pdf", str(pdf), "--out", str(out), "--work", str(root/"work"), "--ocr", "off"]
            self.assertEqual(run_case.main(parse), 0)
            self.assertEqual(run_case.main(["--out", str(out), "--finalize"]), 0)
            self.assertEqual(run_case.main(["--out", str(out), "--validate-result", "--case", str(root/"absent.json")]), 1)
            (out/"review.md").write_text("Manual notes", encoding="utf8")
            snapshot = {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}
            self.assertEqual(run_case.main([*parse, "--pdf", str(root/"missing.pdf")]), 2)
            with patch.object(run_case, "write_result", side_effect=OSError("simulated write failure")):
                self.assertEqual(run_case.main(parse), 2)
            with run_case._output_lock(out):
                self.assertEqual(run_case.main(parse), 2)
            self.assertEqual({p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}, snapshot)
            self.assertEqual(run_case.main(parse), 0)
            self.assertEqual((out/"review.md").read_text(encoding="utf8"), "Manual notes")
            case = root/"case.json"
            case.write_text('{"case_id":"standalone-demo"}', encoding="utf8")
            self.assertEqual(run_case.main([*parse, "--case", str(case)]), 0)
            self.assertEqual(run_case.main(["--out", str(out), "--finalize"]), 1)
            self.assertEqual(run_case.main(["--out", str(out), "--finalize", "--case", str(case)]), 0)

    def test_tesseract_checks_sparse_layout_when_default_finds_very_little(self):
        with parser.fitz.open() as doc:
            page = doc.new_page(width=200, height=100)
            image = page.get_pixmap(dpi=72)
            header = "block_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            default = header + "1\t1\t1\t40\t20\t60\t15\t90\t科学\n"
            sparse = (header + "1\t1\t1\t10\t20\t25\t15\t96\t中国\n"
                      + "1\t1\t1\t40\t20\t60\t15\t90\t科学\n")
            completed = [subprocess.CompletedProcess([], 0, tsv) for tsv in (default, sparse)]
            with patch.object(subprocess, "run", side_effect=completed) as invoke:
                lines = parser._run_tesseract_cli(image, "tesseract", "chi_sim", page)
            self.assertEqual(invoke.call_args.args[0][-2:], ["-c", "tessedit_create_tsv=1"])
            self.assertEqual(lines[0].text, "中国 科学")
            self.assertEqual(lines[0].meta["tesseract_psm"], "11")
            self.assertEqual(lines[0].bbox, (10, 20, 100, 35))

    def test_tesseract_plain_text_diagnostic(self):
        with self.assertRaisesRegex(ValueError, "word-coordinate TSV"):
            parser._tesseract_word_groups("Plain text OCR result\n")

    def test_rendered_scan_can_be_encoded_without_pillow(self):
        with parser.fitz.open() as doc, patch.dict(sys.modules, {"PIL": None}):
            page = doc.new_page(width=200, height=100)
            image = parser.render_page(page, 72)
            self.assertIsInstance(image, parser.fitz.Pixmap)
            encoded = parser._img_to_png_bytes(image)
            decoded = parser.fitz.Pixmap(encoded)
            self.assertEqual((decoded.width, decoded.height), (200, 100))

    def test_ocr_uses_display_rotation_and_returns_unrotated_coordinates(self):
        fitz = parser.fitz
        with fitz.open() as doc:
            page = doc.new_page(width=440, height=700)
            page.set_rotation(270)
            native_box = fitz.Rect(40, 570, 200, 600)
            view_box = native_box * page.rotation_matrix
            line = parser.Line("315 K", tuple(view_box), 12, "ocr:tesseract", False, False, 0,
                               meta={"ocr_conf": 0.95})
            with patch.object(parser, "_run_tesseract_cli", return_value=[line]) as recognize, \
                patch.object(shutil, "which", return_value=sys.executable):
                lines, _ = parser.ocr_page(page, "tesseract", "eng", 72)
            self.assertEqual(recognize.call_args.args[0].width, 700)
            self.assertEqual(lines[0].bbox, tuple(native_box))

    def test_short_page_and_rotated_table_survive_full_run_and_finalize(self):
        fitz = parser.fitz
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(StringIO()) as output:
            root = Path(temp)
            pdf = root/"paper.pdf"
            with fitz.open() as doc:
                doc.new_page().insert_text((72, 92), "Materials Lab")
                for rotation in (90, 270):
                    page = doc.new_page(width=440, height=700)
                    page.insert_text((65, 605), "The measured temperature was 315 K under steady operation.")
                    for y in (480, 510, 540):
                        page.draw_line((50, y), (310, y))
                    for x in (50, 160, 310):
                        page.draw_line((x, 480), (x, 540))
                    for point, cell in [((60, 500), "Run"), ((175, 500), "Temperature"),
                                        ((60, 530), "Baseline"), ((175, 530), "315 K")]:
                        page.insert_text(point, cell)
                    page.set_rotation(rotation)
                doc.save(pdf)
            case = {"case_id": "rotated", "materials": [{"path": "paper.pdf", "role": "paper"}],
                    "questions": ["What was the measured temperature?"], "output_contract": ["answers"]}
            case_path = root/"case.json"
            case_path.write_text(json.dumps(case), encoding="utf-8")
            args = ["--case", str(case_path), "--out", str(root/"out"), "--work", str(root/"work"), "--ocr", "off"]
            self.assertEqual(run_case.main(args), 0)
            result = run_case._read_json(root/"out/result.json")
            self.assertEqual(result["status"]["pages_unreadable"], [])
            self.assertEqual(result["status"]["pages_parsed"], 3)
            self.assertEqual([p["rotation"] for p in result["evidence"]["pages"]], [0, 90, 270])
            self.assertTrue(any("Materials Lab" in b["text"] for b in result["evidence"]["block_index"]))
            self.assertEqual([t["page"] for t in result["result"]["tables"]], [2, 3])
            with fitz.open(pdf) as doc:
                for n in (2, 3):
                    block = next(b for b in result["evidence"]["block_index"]
                                 if b["page"] == n and "The measured temperature" in b["text"])
                    bbox = fitz.Rect(block["bbox"])
                    self.assertIn("315 K", doc[n - 1].get_textbox(bbox + (-0.1, -0.1, 0.1, 0.1)))
            answer = result["result"]["questions"][0]
            answer.update(answer="315 K under steady operation", answer_block=block["id"], status="verified")
            answer["numeric_checks"]=[{"statement":"315 K","source_blocks":[block["id"]],
                                       "source_quote":block["text"]}]
            run_case.write_result(root/"out", result)
            self.assertEqual(run_case.main(args + ["--validate-result"]), 1)
            self.assertEqual(run_case.main(args + ["--finalize"]), 0)
            self.assertEqual(run_case.main(args + ["--finalize"]), 0)
            updated = run_case._read_json(root/"out/result.json")
            self.assertEqual(updated["status"]["state"], "success")
            self.assertEqual(updated["answers"], updated["result"]["questions"])
            self.assertEqual(updated["answers"][0]["evidence"][0]["page"], 3)
            self.assertEqual(len(updated["changes"]), 1)
            self.assertIn("Check: What was the measured temperature?", output.getvalue())

    def test_page_subset_and_zero_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pdf = root/"source.pdf"
            with parser.fitz.open() as doc:
                for i in range(3):
                    doc.new_page().insert_text((70, 72), f"Page {i+1} contains enough text for native layout parsing.")
                doc.save(pdf)
            (root/"case.json").write_text('{"case_id":"pages","pdf":"source.pdf"}', encoding="utf-8")
            args = ["--case", str(root/"case.json"), "--out", str(root/"out"), "--work", str(root/"work"), "--ocr", "off"]
            for flags, pages, remaining in [(["--pages", "1"], 1, [2, 3]), (["--max-seconds", "0"], 0, [1, 2, 3])]:
                self.assertEqual(run_case.main(args + flags), 0)
                result = json.loads((root/"out/result.json").read_text(encoding="utf-8"))
                self.assertEqual(result["status"]["state"], "partial")
                self.assertEqual(result["status"]["pages_parsed"], pages)
                self.assertEqual(result["uncertainty"]["not_done"], remaining)

    def test_chinese_image_pdf_with_tesseract(self):
        tesseract = shutil.which("tesseract")
        if not tesseract:
            self.skipTest("Tesseract unavailable")
        langs = subprocess.run([tesseract, "--list-langs"], capture_output=True, text=True, check=True, timeout=10)
        if "chi_sim" not in langs.stdout.splitlines():
            self.skipTest("Chinese OCR language pack unavailable")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pdf = root/"scan.pdf"
            with parser.fitz.open() as native, parser.fitz.open() as scan:
                page = native.new_page()
                phrase = "中国科学文献"
                for y, text in [(92, "中国科学文献提供研究资料"),
                                (124, "研究结果记录在实验报告中"),
                                (156, "文献内容需要核对原始页面")]:
                    page.insert_text((50, y), text, fontname="china-s", fontsize=18)
                scan.new_page().insert_image(page.rect, pixmap=page.get_pixmap(dpi=250))
                scan.save(pdf)
            doc = parser.parse_document(str(pdf), str(root/"out"), lang="chi_sim", ocr="tesseract", dpi=250, quiet=True)
            self.assertIn(1, doc["status"]["pages_ocr"], doc["status"]["notes"])
            self.assertIn(phrase, "".join("".join(b["text"].split()) for b in doc["blocks"]), doc["status"]["notes"])
            self.assertTrue(any(b["bbox"] for b in doc["blocks"]))


if __name__ == "__main__":
    unittest.main()

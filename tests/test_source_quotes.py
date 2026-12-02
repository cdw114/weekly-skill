"""Reviewed quotations remain attached to the physical page and selected block."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from output_contract import _quote_errors
from quote_source import OriginalText


class QuoteTests(unittest.TestCase):
    blocks = [(1,"left","We compared the first three images"),
              (2,"right","with images from independent teams."),
              (2,"formula","The rate was 10⁻³ per cycle."),
              (2,"font","The measured width is \x8420 units.")]
    raw = {"formula":"The rate was 10−3 per cycle.",
           "font":"The measured width is \x8420 units."}

    def check(self, quotes, ids):
        class Source:
            def text(inner, block):
                return self.raw.get(block,"")
        notes = []
        question = {"question":"What was observed?"}
        if quotes is not None:
            question["source_quotes"] = quotes
        errors = _quote_errors(question,self.blocks,[{"id":i} for i in ids],Source(),notes)
        return errors,notes

    def test_absent_quotes_preserve_legacy_validation(self):
        self.assertEqual(self.check(None,["left"]),([],[]))

    def test_same_block_text_layer_and_original_exponent(self):
        self.assertEqual(self.check([{"page":2,"quote":self.raw["formula"]}],["formula"]),([],[]))
        errors,notes=self.check([{"page":2,"quote":"The rate was 10−4 per cycle."}],["formula"])
        self.assertTrue(errors)
        self.assertFalse(notes)

    def test_wrong_page_and_missing_selected_block(self):
        quote=self.blocks[0][2]
        for page,selected in ((2,"left"),(1,"right")):
            with self.subTest(page=page,selected=selected):
                errors,notes=self.check([{"page":page,"quote":quote}],[selected])
                self.assertIn("unique exact match: p.1 left",errors[0])
                self.assertFalse(notes)

    def test_page_break_needs_both_page_citations(self):
        a,b=self.blocks[:2]
        errors,_=self.check([{"page":2,"quote":a[2]+" "+b[2]}],[a[1],b[1]])
        self.assertIn("possible page break: p.1 left + p.2 right",errors[0])
        self.assertEqual(self.check([{"page":a[0],"quote":a[2]},{"page":b[0],"quote":b[2]}],
                                    [a[1],b[1]]),([],[]))

    def test_unreadable_relation_is_neither_accepted_nor_rejected(self):
        errors,notes=self.check([{"page":2,"quote":"The measured width is ≤20 units."}],["font"])
        self.assertFalse(errors)
        self.assertEqual(notes[0]["blocks"],["font"])

    def test_malformed_geometry_never_reads_a_different_block(self):
        for page,box in ((None,[1,2,3,4]),(True,[1,2,3,4]),(1,None),(1,[0,1,1]),
                         (1,[0,1,float("nan"),3]),(1,[3,1,2,4])):
            with self.subTest(page=page,box=box):
                src=OriginalText({},[{"id":"bad","page":page,"bbox":box}])
                src.attempted=True
                src.doc=[object()]
                self.assertEqual(src.text("bad"),"")

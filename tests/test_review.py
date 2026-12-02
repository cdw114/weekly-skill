import copy
import unittest
import review

class ReviewTests(unittest.TestCase):
    def test_length_conversion_keeps_units_and_source_together(self):
        quote = "Trial A had a thickness of 0.50 mm."
        operand = {"value": "0.50", "source_block": "a", "quote": quote}
        check = {"statement": "0.50 mm × 1,000 = 500 µm", "source_blocks": ["a"],
                 "calculation": {"operation": "unit_conversion", "operands": [operand],
                                 "from_unit": "mm", "to_unit": "µm", "result": "500"}}
        blocks = {"a": {"text": quote}}
        self.assertTrue(review.length_conversion(check, blocks))
        check["calculation"]["from_unit"] = "cm"
        self.assertFalse(review.length_conversion(check, blocks))
        check["calculation"]["from_unit"] = "mm"
        check["statement"] = "0.50 mm × 1,000 = 500 nm"
        self.assertFalse(review.length_conversion(check, blocks))

    def test_derived_percentage_difference_checks_both_blocks(self):
        from review import percentage_difference
        a = {"value": "61%", "source_block": "b", "quote": "Yield was 61%."}
        b = {"value": "49%", "source_block": "a", "quote": "Yield was 49%."}
        check = {"statement": "61% - 49% = 12 percentage points", "source_blocks": ["a", "b"],
                 "calculation": {"operation": "difference", "operands": [a, b], "result": "12 percentage points"}}
        blocks = {"a": {"text": b["quote"]}, "b": {"text": a["quote"]}}
        self.assertTrue(percentage_difference(check, blocks))
        check["calculation"]["result"] = "11 percentage points"
        self.assertFalse(percentage_difference(check, blocks))
        check["calculation"]["result"] = "12 percentage points"
        b["source_block"] = "b"
        self.assertFalse(percentage_difference(check, blocks))

    def test_formula_canonicalization_preserves_source_and_is_idempotent(self):
        r={"result":{"equations":[{"text":"broken","latex":r"x^2","status":"verified"}]}}
        review.canonicalize(r); review.canonicalize(r)
        e=r["result"]["equations"][0]
        self.assertEqual(e["source_text"],"broken")
        self.assertEqual(e["text"],r"x^2")

    def test_math_headings_removed_without_losing_children(self):
        r={"result":{"sections":[{"id":"a","title":"∬","children":[
           {"id":"b","title":"Methods","children":[]}]}]}}
        self.assertEqual(review.canonicalize(r),["a"])
        self.assertEqual(r["result"]["sections"][0]["id"],"b")

    def test_numbered_acronym_and_year_survive_review(self):
        node = {"id": "a", "number": "2.1", "title": "IMO 2000 P1", "children": []}
        result = {"result": {"sections": [node]}}
        self.assertEqual(review.canonicalize(result), [])
        self.assertEqual(result["result"]["sections"], [node])
        self.assertFalse(review.meaningful_heading("2000 = 1", "2.2"))

    def test_numeric_check_catches_wrong_denominator_and_exponent(self):
        q={"status":"verified","answer":"530/613 and 10^10 K","numeric_checks":[
          {"statement":"530/613","source_blocks":["a"],"source_quote":"530/610"},
          {"statement":"10^10 K","source_blocks":["a"],"source_quote":"10^9 K"}]}
        r={"result":{"questions":[q]},"evidence":{"block_index":[{"id":"a","text":"530/610 and 10^9 K"}]}}
        self.assertEqual(len(review.numeric_errors(r)),2)
        q["answer"]="530/610 and 10^9 K"
        q["numeric_checks"][0]["statement"]="530/610"
        q["numeric_checks"][1]["statement"]="10^9 K"
        self.assertEqual(review.numeric_errors(r),[])

    def test_numeric_answer_requires_source_check(self):
        r={"result":{"questions":[{"status":"verified","answer":"21 K"}]}}
        self.assertTrue(review.numeric_errors(r))

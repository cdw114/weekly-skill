import hashlib
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from visual_evidence import inspect


class VisualEvidenceTests(unittest.TestCase):
    def test_visual_observations_and_unresolved_pages(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"page-images/page_002.png"
            path.parent.mkdir()
            path.write_bytes(b"test image provenance")
            row={"page":2,"status":"reviewed","object":"Mean","mark":"reference line",
                 "value":"15.2","location":"left endpoint","statement":"The mean was 15.2."}
            q={"question":"What was the mean?", "answer":row["statement"],"visual_evidence":[row]}
            result={"result":{"questions":[q]},"evidence":{"page_images":[{"page":2,
                    "file":"page-images/page_002.png","sha256":hashlib.sha256(path.read_bytes()).hexdigest()}]}}
            self.assertEqual(inspect(result,temp),([],[]))
            row["value"]="19.3"
            self.assertTrue(inspect(result,temp)[0])
            row.update(status="uncertain",reason="Two marks overlap")
            errors,review=inspect(result,temp)
            self.assertFalse(errors)
            self.assertEqual(review[0]["reason"],"Two marks overlap")
            path.write_bytes(b"modified")
            self.assertTrue(inspect(result,temp)[0])

    def test_text_only_result(self):
        self.assertEqual(inspect({"result":{"questions":[{"answer":"Text."}]},"evidence":{}},"."),([],[]))

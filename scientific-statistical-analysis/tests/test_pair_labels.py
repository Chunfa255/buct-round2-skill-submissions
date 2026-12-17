import json, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CLI = ROOT.parent / "analyze.py"

class PairLabels(unittest.TestCase):
    def invoke(self, rows, labels):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            (temp / "input.csv").write_text("pid,stage,value\n" + rows)
            (temp / "rules.json").write_text(json.dumps({
                "case_id": "labels", "design": "paired", "unit": "mV",
                "pair_id": "pid", "group": "stage", "value": "value", "pair_order": labels,
            }))
            p = subprocess.run([sys.executable, "-B", str(CLI), str(temp/"input.csv"),
                                str(temp/"rules.json"), str(temp/"out")], capture_output=True)
            return p.returncode, json.loads((temp/"out"/"result.json").read_text())

    def test_reject_duplicate_after_stripping(self):
        code, result = self.invoke("p1,before,1\np2,before,2\np3,before,3\n", ["before", " before "])
        self.assertEqual(code, 2)
        self.assertIn("pair_order", result["error"])

    def test_reject_blank(self):
        code, result = self.invoke("p1,before,1\n", ["before", " "])
        self.assertEqual(code, 2)
        self.assertIn("pair_order", result["error"])

    def test_distinct_labels_with_spaces(self):
        rows = "".join(f"p{i},before,{i}\np{i},after,{i+1}\n" for i in range(1, 4))
        code, result = self.invoke(rows, [" before ", " after "])
        self.assertEqual(code, 0)
        self.assertEqual(result["paired_audit"]["complete_pairs"], 3)

if __name__ == "__main__":
    unittest.main(verbosity=2)

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "analyze.py"


class CompleteWidePairs(unittest.TestCase):
    def run_cli(self, rows, **options):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, rules, out = root / "data.csv", root / "rules.json", root / "out"
            data.write_text("id,before,after\n"+rows)
            cfg = dict(case_id="paired-completeness", design="paired", unit="mV",
                       pair_id="id", pair_columns=["before", "after"], **options)
            rules.write_text(json.dumps(cfg))
            result = subprocess.run([sys.executable, "-B", str(CLI), str(data), str(rules), str(out)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads((out/"result.json").read_text()), json.loads((out/"audit.json").read_text())

    def test_dont_join_complementary_missing_rows(self):
        summary, audit = self.run_cli("a,1,2\nb,2,4\nc,3,6\nd,4,\nd,,9\n")
        self.assertEqual(summary["paired_audit"]["complete_pairs"], 3)
        self.assertEqual(summary["paired_audit"]["unmatched_pair_count"], 1)
        self.assertEqual(summary["included"], 3)
        self.assertTrue(all("incomplete_wide_row_not_paired" in row["flags"] and not row["included"]
                            for row in audit if row["pair_id"]=="d"))

    def test_complete_rows_with_replicate_policy(self):
        summary, _ = self.run_cli("a,1,2\na,2,3\nb,2,4\nc,3,6\n", technical_replicates="mean")
        self.assertEqual(summary["paired_audit"]["complete_pairs"], 3)
        self.assertEqual(summary["included"], 4)
        self.assertEqual(summary["summary"]["diff (after - before)"]["mean"], 2)


if __name__ == "__main__":
    unittest.main()

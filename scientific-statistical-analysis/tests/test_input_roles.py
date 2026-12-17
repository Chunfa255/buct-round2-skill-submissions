"""Exercise the real CLI and verify the recorded provenance roles."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]


class InputRoles(unittest.TestCase):
    def test_csv_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "adapted.csv"
            original = root / "original.csv"
            rules = root / "rules.json"
            data.write_text("specimen,batch,hardness\na1,A,1\na2,A,2\na3,A,3\nb1,B,2\nb2,B,3\nb3,B,4\n")
            original.write_text(data.read_text().replace("1,A,1", "1,A,1.0"))
            base = dict(case_id="role-test", design="independent", id="specimen",
                        group="batch", value="hardness", unit="HV")

            def run(label, **cfg):
                rules.write_text(json.dumps(dict(base, **cfg)))
                out = root / label
                proc = subprocess.run([sys.executable, str(SKILL / "analyze.py"),
                                       str(data), str(rules), str(out)], capture_output=True, text=True)
                return proc.returncode, json.loads((out / "result.json").read_text()), out

            code, result, out = run("contradiction", input_role="adapted", original_inputs=["./adapted.csv"])
            self.assertEqual((code, result["status"]), (2, "failed"))
            self.assertFalse((out / "run.json").exists())
            self.assertIn("也出现在 original_inputs", result["error"])

            for label, config, original_names, adapted_names in (
                ("plain", {}, {"adapted.csv"}, set()),
                ("adapted", dict(input_role="adapted", original_inputs=["original.csv"]),
                 {"original.csv"}, {"adapted.csv"}),
            ):
                with self.subTest(label=label):
                    code, result, out = run(label, **config)
                    self.assertEqual((code, result["status"]), (0, "ok"))
                    self.assertEqual(result["included"], 6)
                    manifest = json.loads((out / "run.json").read_text())
                    hashes = manifest["sha256"]
                    self.assertEqual(set(hashes["original_inputs"]), original_names)
                    self.assertEqual(set(hashes["adapted_inputs"]), adapted_names)
                    verify = subprocess.run([sys.executable, str(SKILL / "digest_manifest.py"),
                                             "verify", str(out / "run.json")], capture_output=True, text=True)
                    self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)


if __name__ == "__main__":
    unittest.main()

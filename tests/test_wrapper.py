"""Verify all inputs, outputs and immutable upstream pin of the wrapper."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]


class WrapperTests(unittest.TestCase):
    def setUp(self):
        self.metadata = yaml.safe_load((ROOT / "action.yml").read_text())
        self.lock = json.loads((ROOT / "upstream-lock.json").read_text())
        self.step, self.image_step = self.metadata["runs"]["steps"]

    def test_marketplace_metadata_and_single_entrypoint(self):
        self.assertEqual("Lucash shell static analysis", self.metadata["name"])
        self.assertEqual(
            "Static analysis for Bash and Lucash: shell hazards, type errors, and optional contract verification.",
            self.metadata["description"],
        )
        self.assertEqual("composite", self.metadata["runs"]["using"])
        self.assertEqual({"icon": "shield", "color": "blue"}, self.metadata["branding"])
        self.assertFalse((ROOT / "action.yaml").exists())

    def test_all_inputs_forwarded_without_shell_interpolation(self):
        expected = {"version", "lsc-path", "exclude", "working-directory", "verify", "shellcheck", "level"}
        self.assertEqual(expected | {"image"}, set(self.metadata["inputs"]))
        self.assertEqual(expected, set(self.step["with"]))
        for key in expected:
            self.assertEqual("${{ inputs." + key + " }}", self.step["with"][key])
        self.assertNotIn("run", self.step)
        self.assertEqual("${{ inputs.image == '' }}", self.step["if"])
        self.assertEqual("${{ inputs.image != '' }}", self.image_step["if"])
        self.assertEqual("", self.metadata["inputs"]["image"]["default"])
        self.assertEqual("${{ inputs.image }}", self.image_step["env"]["AUDIT_IMAGE"])
        self.assertEqual('python3 -B "$GITHUB_ACTION_PATH/scripts/run_image.py"', self.image_step["run"])
        self.assertEqual("false", self.metadata["inputs"]["verify"]["default"])
        self.assertEqual("false", self.metadata["inputs"]["shellcheck"]["default"])
        self.assertEqual("basic", self.metadata["inputs"]["level"]["default"])

    def test_binary_output_and_version(self):
        self.assertEqual("${{ steps.audit.outputs.binary }}", self.metadata["outputs"]["binary"]["value"])
        self.assertEqual("audit", self.step["id"])
        self.assertRegex(self.lock["checker_version"], r"^v\d+\.\d+\.\d+$")
        self.assertEqual(self.lock["checker_version"], self.metadata["inputs"]["version"]["default"])

    def test_immutable_upstream_pin(self):
        self.assertTrue(re.fullmatch(r"[a-f0-9]{40}", self.lock["upstream_commit"]))
        self.assertEqual("lucash-org/lucash/lucash/github-action@" + self.lock["upstream_commit"], self.step["uses"])
        self.assertRegex(self.lock["upstream_metadata_sha256"], r"^[a-f0-9]{64}$")

    def test_release_gate_rejects_preview_and_invalid_values(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "scripts").mkdir()
            shutil.copyfile(ROOT / "scripts/release_gate.py", root / "scripts/release_gate.py")
            for values, expected in [
                ({"preview": True}, 1),
                ({"preview": False}, 0),
                ({"preview": False, "checker_version": "latest"}, 1),
                ({"preview": False, "upstream_commit": "main"}, 1),
            ]:
                with self.subTest(values=values):
                    (root / "upstream-lock.json").write_text(json.dumps(self.lock | values))
                    result = subprocess.run([sys.executable, root / "scripts/release_gate.py"],
                                            capture_output=True)
                    self.assertEqual(expected, result.returncode, result.stderr)


if __name__ == "__main__":
    unittest.main()

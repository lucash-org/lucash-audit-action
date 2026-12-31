"""Test immutable image selection, containment and minimal environment."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from prepare_image import load_pins
from run_image import docker_args, selected_root, validate_inputs

IMAGE = "ghcr.io/lucash-org/lucash-audit-action@sha256:" + "a" * 64
LOCK = json.loads((ROOT / "upstream-lock.json").read_text())
ENV = {"AUDIT_IMAGE": IMAGE, "LSC_VERSION": LOCK["checker_version"], "LSC_PATH": "",
       "AUDIT_EXCLUDE": 'dist/**\n$(touch unsafe)', "AUDIT_VERIFY": "true",
       "AUDIT_SHELLCHECK": "true", "AUDIT_LEVEL": "basic", "GH_TOKEN": "must-not-pass"}


class ImageTests(unittest.TestCase):
    def test_exact_image_and_version(self):
        with patch("run_image.platform.system", return_value="Linux"):
            self.assertEqual(IMAGE, validate_inputs(ENV, LOCK))
            for changed in ({"AUDIT_IMAGE": IMAGE.split("@")[0] + ":latest"},
                            {"AUDIT_IMAGE": "evil.invalid/image@sha256:" + "a" * 64},
                            {"LSC_VERSION": "source"}, {"LSC_VERSION": "v0.10.0"},
                            {"LSC_PATH": "/tmp/another-lsc"}, {"AUDIT_VERIFY": "yes"},
                            {"AUDIT_LEVEL": "weaker"}):
                with self.subTest(changed=changed), self.assertRaises(ValueError):
                    validate_inputs(ENV | changed, LOCK)
        with patch("run_image.platform.system", return_value="Darwin"), self.assertRaises(ValueError):
            validate_inputs(ENV, LOCK)

    def test_checkout_containment(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder).resolve()
            root = workspace / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            self.assertEqual(root, selected_root(workspace, "repo"))
            for bad in ("..", str(root), "repo/.git", "missing"):
                with self.subTest(bad=bad), self.assertRaises((ValueError, OSError, subprocess.CalledProcessError)):
                    selected_root(workspace, bad)
            (root / "symlink").symlink_to(workspace.parent)
            with self.assertRaises(ValueError):
                selected_root(workspace, "repo/symlink")

    def test_isolation_argument_vector(self):
        argv = docker_args(IMAGE, Path("/tmp/checkout"), ENV)
        for value in ("--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                      "--pull=never", "type=bind,source=/tmp/checkout,target=/workspace,readonly",
                      "AUDIT_EXCLUDE=dist/**\n$(touch unsafe)"):
            self.assertIn(value, argv)
        self.assertNotIn("GH_TOKEN", " ".join(argv))
        self.assertNotIn("docker.sock", " ".join(argv))
        self.assertEqual([IMAGE, "python3", "-B", "/opt/lucash-audit/audit.py"], argv[-4:])

    def test_image_pins_match_wrapper(self):
        version, sha, digests = load_pins()
        self.assertEqual(LOCK["checker_version"], version)
        self.assertEqual(LOCK["upstream_commit"], sha)
        self.assertEqual({"amd64", "arm64"}, set(digests))

"""Test immutable image selection, containment and minimal environment."""
import json
import os
from pathlib import Path
import subprocess
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from prepare_image import load_pins
from run_image import docker_args, run_isolated, selected_root, validate_inputs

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
            subprocess.run(["git", "-C", str(root), "config", "http.https://github.com/.extraheader", "fake-authentication"], check=True)
            with self.assertRaisesRegex(ValueError, "persist-credentials"):
                selected_root(workspace, "repo")
            subprocess.run(["git", "-C", str(root), "config", "--unset", "http.https://github.com/.extraheader"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "remote.origin.url", "https://fake-token@example.invalid/repo"], check=True)
            with self.assertRaisesRegex(ValueError, "HTTP credentials"):
                selected_root(workspace, "repo")
            subprocess.run(["git", "-C", str(root), "config", "--unset", "remote.origin.url"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "include.path", "../hidden-credentials"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "includeIf.gitdir:/tmp/.path", "../hidden-credentials"], check=True)
            with self.assertRaisesRegex(ValueError, "config includes"):
                selected_root(workspace, "repo")
            subprocess.run(["git", "-C", str(root), "config", "--unset", "include.path"], check=True)
            with self.assertRaisesRegex(ValueError, "config includes"):
                selected_root(workspace, "repo")
            subprocess.run(["git", "-C", str(root), "config", "--unset", "includeIf.gitdir:/tmp/.path"], check=True)
            self.assertEqual(root, selected_root(workspace, "repo"))
            (root / "symlink").symlink_to(workspace.parent)
            with self.assertRaises(ValueError):
                selected_root(workspace, "repo/symlink")

    def test_isolation_argument_vector(self):
        argv = docker_args(IMAGE, Path("/tmp/checkout"), ENV)
        for value in ("--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                      "--pull=never", "--init", "GIT_CONFIG_VALUE_1=false", "type=bind,source=/tmp/checkout,target=/workspace,readonly",
                      "AUDIT_EXCLUDE=dist/**\n$(touch unsafe)"):
            self.assertIn(value, argv)
        self.assertNotIn("GH_TOKEN", " ".join(argv))
        self.assertNotIn("docker.sock", " ".join(argv))
        self.assertEqual([IMAGE, "python3", "-B", "/opt/lucash-audit/audit.py"], argv[-4:])

    def test_timeout_removes_exact_container(self):
        with patch("run_image.subprocess.run", side_effect=[subprocess.TimeoutExpired("docker", 900),
                                                           subprocess.CompletedProcess([], 0)]) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                run_isolated(IMAGE, Path("/tmp/checkout"), ENV)
            invocation = run.call_args_list[0].args[0]
            name = invocation[invocation.index("--name") + 1]
            self.assertRegex(name, r"^lucash-audit-[0-9a-f]{32}$")
            self.assertEqual(["docker", "rm", "--force", name], run.call_args_list[1].args[0])

    def test_sigterm_cleanup_ignores_second_cancellation(self):
        previous = {kind: signal.getsignal(kind) for kind in (signal.SIGTERM, signal.SIGINT)}
        names = []
        def run(args, **kwargs):
            if args[:2] == ["docker", "run"]:
                names.append(args[args.index("--name") + 1])
                signal.raise_signal(signal.SIGTERM)
            self.assertEqual(["docker", "rm", "--force", names[0]], args)
            self.assertEqual(signal.SIG_IGN, signal.getsignal(signal.SIGTERM))
            self.assertEqual(signal.SIG_IGN, signal.getsignal(signal.SIGINT))
            signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGINT)
            names.append("cleaned")
            return subprocess.CompletedProcess(args, 0)
        with patch("run_image.subprocess.run", side_effect=run):
            with self.assertRaises(SystemExit) as caught:
                run_isolated(IMAGE, Path("/tmp/checkout"), ENV)
        self.assertEqual(128 + signal.SIGTERM, caught.exception.code)
        self.assertEqual("cleaned", names[-1])
        for kind, handler in previous.items():
            self.assertEqual(handler, signal.getsignal(kind))

    def test_image_pins_match_wrapper(self):
        version, sha, digests = load_pins()
        self.assertEqual(LOCK["checker_version"], version)
        self.assertEqual(LOCK["upstream_commit"], sha)
        self.assertEqual({"amd64", "arm64"}, set(digests))

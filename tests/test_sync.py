"""Exercise generator failure modes without changing Git refs or using a network."""
import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("sync", ROOT / "scripts/sync.py")
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)
SHA = "a" * 40
TAG = "v9.8.7"
METADATA = {
    "name": "Lucash shell audit", "description": "test",
    "inputs": {key: {"description": key, "default": "source"} for key in sorted(sync.INPUTS)},
    "outputs": {"binary": {"description": "executable"}},
    "runs": {"using": "composite"},
}


class SyncTests(unittest.TestCase):
    def generate(self, *, preview=False, sha=SHA, tag_sha=SHA, version="9.8.7", metadata=None):
        def fake_git(repo, *args):
            if args[0] == "rev-parse":
                return tag_sha if args[-1].startswith("refs/tags/") else sha
            if args[-1].endswith("Cargo.toml"):
                return f'[package]\nversion = "{version}"\n'
            return yaml.safe_dump(metadata if metadata is not None else METADATA)
        with patch.object(sync, "git", side_effect=fake_git):
            return sync.generate(ROOT, "HEAD", TAG, preview)

    def test_generation_defaults_to_exact_release_and_forwards_all(self):
        wrapper, lock = self.generate()
        data = yaml.safe_load(wrapper)
        self.assertEqual(TAG, data["inputs"]["version"]["default"])
        self.assertEqual(SHA, json.loads(lock)["upstream_commit"])
        self.assertIs(json.loads(lock)["preview"], False)
        self.assertEqual({k: "${{ inputs." + k + " }}" for k in sync.INPUTS},
                         data["runs"]["steps"][0]["with"])

    def test_marketplace_display_metadata_is_independent_of_upstream_copy(self):
        for metadata in (METADATA, METADATA | {"name": "Renamed upstream", "description": "New copy"}):
            with self.subTest(metadata=metadata):
                wrapper, _ = self.generate(metadata=metadata)
                data = yaml.safe_load(wrapper)
                self.assertEqual("Lucash shell static analysis", data["name"])
                self.assertEqual(
                    "Static analysis for Bash and Lucash: shell hazards, type errors, and optional contract verification.",
                    data["description"],
                )
                self.assertEqual(sync.UPSTREAM + "@" + SHA, data["runs"]["steps"][0]["uses"])

    def test_tag_and_version_mismatch_rejected(self):
        for changes in ({"tag_sha": "b" * 40}, {"version": "9.8.6"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.generate(**changes)

    def test_upstream_interface_change_requires_review(self):
        metadata = METADATA | {"inputs": METADATA["inputs"] | {"new-input": {}}}
        with self.assertRaises(ValueError):
            self.generate(metadata=metadata)

    def test_preview_explicit_and_version_format(self):
        _, lock = self.generate(preview=True, tag_sha="b" * 40, version="0.0.0")
        self.assertIs(json.loads(lock)["preview"], True)
        with self.assertRaises(ValueError):
            sync.generate(ROOT, "HEAD", "latest", False)

    def test_missing_tag_rejected(self):
        def fake_git(repo, *args):
            if args[-1].startswith("refs/tags/"):
                raise subprocess.CalledProcessError(128, ["git"])
            return SHA
        with patch.object(sync, "git", side_effect=fake_git), self.assertRaises(subprocess.CalledProcessError):
            sync.generate(ROOT, "HEAD", TAG, False)


if __name__ == "__main__":
    unittest.main()

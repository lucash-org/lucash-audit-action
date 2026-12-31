"""Fail closed unless generation used the intended stable upstream release."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--verify-public", action="store_true", help="Read the published tag from GitHub")
args = parser.parse_args()
lock = json.loads((Path(__file__).resolve().parents[1] / "upstream-lock.json").read_text())
if lock["preview"] is not False:
    sys.exit("Candidate only: regenerate against the real stable Lucash release tag first.")
version = lock["checker_version"]
sha = lock["upstream_commit"]
if not re.fullmatch(r"v\d+\.\d+\.\d+", version):
    sys.exit("Invalid checker version")
if not re.fullmatch(r"[a-f0-9]{40}", sha):
    sys.exit("Invalid upstream SHA")
if args.verify_public:
    observed = subprocess.check_output(
        ["gh", "api", f"repos/lucash-org/lucash/commits/tags/{version}", "--jq", ".sha"],
        text=True, timeout=30,
    ).strip()
    if observed != sha:
        sys.exit("Published release tag does not match the pinned upstream commit.")
print("Non-preview manifest; release-binary smoke tests must still pass.")

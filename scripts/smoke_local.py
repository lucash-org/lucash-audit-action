"""Exercise the pinned nested action locally, using a trusted prebuilt checker."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM_DIR = "lucash/github-action"


def run_smoke(source, checker, root):
    action = yaml.safe_load((ROOT / "action.yml").read_text())
    lock = json.loads((ROOT / "upstream-lock.json").read_text())
    upstream = source / UPSTREAM_DIR
    for file in ("action.yml", "install.py", "audit.py", "discovery.py", "reporting.py"):
        expected = subprocess.check_output(
            ["git", "-C", str(source), "show", lock["upstream_commit"] + ":" + UPSTREAM_DIR + "/" + file])
        if (upstream / file).read_bytes() != expected:
            raise ValueError(f"Local {file} differs from pinned source")
    nested = yaml.safe_load((upstream / "action.yml").read_text())
    defaults = {key: data["default"] for key, data in action["inputs"].items()}
    for bad in (False, True):
        fixture = root / ("bad" if bad else "good")
        fixture.mkdir()
        subprocess.run(["git", "init", "-q", str(fixture)], check=True)
        (fixture / "script.sh").write_text(
            "cp $src /tmp\n" if bad else "#!/bin/bash\necho hello\ntouch marker\n")
        (fixture / "typed.lsh").write_text(
            'function wait_for(seconds: number) { sleep "$seconds"; }\nwait_for soon\n'
            if bad else 'function greet(name: string) { echo "$name"; }\ngreet hi\n')
        subprocess.run(["git", "-C", str(fixture), "add", "script.sh", "typed.lsh"], check=True)
        values = defaults | {"lsc-path": str(checker), "working-directory": fixture.name}
        forwarded = {key: values[expression.removeprefix("${{ inputs.").removesuffix(" }}")]
                     for key, expression in action["runs"]["steps"][0]["with"].items()}
        env = {key: val for key, val in os.environ.items()
               if key not in ("GH_TOKEN", "GITHUB_TOKEN")}
        output = root / ("bad-output" if bad else "good-output")
        env |= {"GITHUB_WORKSPACE": str(root), "GITHUB_OUTPUT": str(output),
                "LSC_PATH": forwarded["lsc-path"], "LSC_VERSION": forwarded["version"]}
        subprocess.run([sys.executable, "-B", upstream / "install.py"], env=env, check=True)
        path = output.read_text().removeprefix("binary=").strip()
        env |= {"LSC_BINARY": path, "AUDIT_EXCLUDE": forwarded["exclude"],
                "AUDIT_DIRECTORY": forwarded["working-directory"],
                "AUDIT_VERIFY": forwarded["verify"], "AUDIT_SHELLCHECK": forwarded["shellcheck"],
                "AUDIT_LEVEL": forwarded["level"]}
        result = subprocess.run([sys.executable, "-B", upstream / "audit.py"], env=env,
                                text=True, capture_output=True)
        if result.returncode != int(bad) or (fixture / "marker").exists():
            raise AssertionError(result.stdout + result.stderr)
        if bad and ("unsafe-split" not in result.stdout or "must be a number" not in result.stdout):
            raise AssertionError(result.stdout)
        print(f"{fixture.name}: expected exit {int(bad)}; candidate forwarded to pinned checker")
    assert nested["outputs"]["binary"]["value"] == "${{ steps.install.outputs.binary }}"


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--source", required=True, type=Path)
parser.add_argument("--checker", required=True, type=Path)
args = parser.parse_args()
with tempfile.TemporaryDirectory() as work:
    run_smoke(args.source.resolve(), args.checker.resolve(), Path(work))

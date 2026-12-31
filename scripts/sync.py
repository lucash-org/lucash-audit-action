"""Generate the Marketplace wrapper from a reviewed local Lucash commit."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tomllib

import yaml

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "lucash-org/lucash/lucash/github-action"
ACTION_PATH = "lucash/github-action/action.yml"
# Marketplace display metadata belongs to this wrapper, not the nested action.
MARKETPLACE_NAME = "Lucash shell static analysis"
MARKETPLACE_DESCRIPTION = (
    "Static analysis for Bash and Lucash: shell hazards, type errors, and optional contract verification."
)
INPUTS = {"version", "lsc-path", "exclude", "working-directory", "verify", "shellcheck", "level"}


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True)


def generate(repo, ref, version, preview):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Specify an exact stable release tag")
    sha = git(repo, "rev-parse", "--verify", ref + "^{commit}").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Expected an exact upstream commit SHA")
    if not preview:
        tag_sha = git(repo, "rev-parse", "--verify", "refs/tags/" + version + "^{commit}").strip()
        manifest = tomllib.loads(git(repo, "show", sha + ":lucash/lsc/Cargo.toml"))
        if tag_sha != sha or manifest["package"]["version"] != version[1:]:
            raise ValueError("Release tag, checker version and upstream commit must match")
    raw = git(repo, "show", sha + ":" + ACTION_PATH)
    metadata = yaml.safe_load(raw)
    inputs = metadata["inputs"]
    if set(inputs) != INPUTS or set(metadata["outputs"]) != {"binary"}:
        raise ValueError("Upstream action interface changed: review wrapper before syncing")
    if metadata["runs"]["using"] != "composite":
        raise ValueError("Upstream action implementation type changed")
    inputs["version"]["default"] = version
    image_input = {"description": "Optional immutable Debian Linux CI image (ghcr.io/lucash-org/lucash-audit-action@sha256:...).", "default": ""}
    wrapper = {
        "name": MARKETPLACE_NAME,
        "description": MARKETPLACE_DESCRIPTION,
        "branding": {"icon": "shield", "color": "blue"},
        "inputs": inputs | {"image": image_input},
        "outputs": {"binary": {
            "description": metadata["outputs"]["binary"]["description"],
            "value": "${{ steps.audit.outputs.binary }}",
        }},
        "runs": {"using": "composite", "steps": [{
            "id": "audit", "name": "Audit Git-tracked shell scripts",
            "if": "${{ inputs.image == '' }}",
            "uses": UPSTREAM + "@" + sha,
            "with": {key: "${{ inputs." + key + " }}" for key in inputs},
        }, {
            "name": "Audit with prebuilt Linux image",
            "if": "${{ inputs.image != '' }}",
            "shell": "bash",
            "env": {
                "AUDIT_IMAGE": "${{ inputs.image }}",
                "LSC_VERSION": "${{ inputs.version }}",
                "LSC_PATH": "${{ inputs.lsc-path }}",
                "AUDIT_EXCLUDE": "${{ inputs.exclude }}",
                "AUDIT_DIRECTORY": "${{ inputs.working-directory }}",
                "AUDIT_VERIFY": "${{ inputs.verify }}",
                "AUDIT_SHELLCHECK": "${{ inputs.shellcheck }}",
                "AUDIT_LEVEL": "${{ inputs.level }}",
            },
            "run": 'python3 -B "$GITHUB_ACTION_PATH/scripts/run_image.py"',
        }]},
    }
    lock = {
        "upstream_commit": sha,
        "upstream_metadata_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "checker_version": version,
        "preview": preview,
    }
    return yaml.safe_dump(wrapper, sort_keys=False), json.dumps(lock, indent=2, sort_keys=True) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--preview", action="store_true", help="Prepare locally before the release tag exists")
    parser.add_argument("--check", action="store_true", help="Verify generated files without writing")
    args = parser.parse_args()
    try:
        generated = generate(args.source, args.ref, args.version, args.preview)
    except (ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Cannot prepare wrapper: {error}\n")
    for name, content in zip(("action.yml", "upstream-lock.json"), generated):
        target = ROOT / name
        if args.check:
            if target.read_text() != content:
                raise SystemExit(f"{name} differs from reviewed upstream; regenerate and review")
        else:
            target.write_text(content)


if __name__ == "__main__":
    main()

"""Verify a Lucash release event and generate only the downstream version pins."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from sync import generate

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "lucash-org/lucash"
TARGETS = {"aarch64-apple-darwin", "x86_64-apple-darwin",
           "aarch64-unknown-linux-gnu", "x86_64-unknown-linux-gnu"}
SEMVER = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z")
HEX40 = re.compile(r"[a-f0-9]{40}\Z")
HEX64 = re.compile(r"[a-f0-9]{64}\Z")
PIN_FILES = ("action.yml", "upstream-lock.json", "image-lock.json", "Dockerfile", "distribution-release.json")


def version(tag):
    if not isinstance(tag, str) or not (match := SEMVER.fullmatch(tag)):
        raise ValueError("Expected canonical stable vMAJOR.MINOR.PATCH tag")
    return tuple(map(int, match.groups()))


def validate(payload):
    if not isinstance(payload, dict) or set(payload) != {"tag", "source_sha", "sha256"}:
        raise ValueError("Unexpected release event fields")
    version(payload["tag"])
    if not isinstance(payload["source_sha"], str) or not HEX40.fullmatch(payload["source_sha"]):
        raise ValueError("Invalid upstream commit digest")
    hashes = payload["sha256"]
    if not isinstance(hashes, dict) or set(hashes) != TARGETS:
        raise ValueError("Release must supply exactly four native archive digests")
    if any(not isinstance(d, str) or not HEX64.fullmatch(d) for d in hashes.values()):
        raise ValueError("Invalid archive digest")
    return payload


def run(*args, cwd=None):
    subprocess.run(args, cwd=cwd, check=True, timeout=180)


def output(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True, timeout=45).strip()


def verify_public(payload, temporary, archive_dir=None):
    """Independently validate tag, all 4 published assets and hosted provenance."""
    validate(payload)
    tag, sha = payload["tag"], payload["source_sha"]
    observed = output("gh", "api", f"repos/{UPSTREAM}/commits/tags/{tag}", "--jq", ".sha")
    if observed != sha:
        raise ValueError("Dispatch commit differs from public release tag")
    release = json.loads(output("gh", "api", f"repos/{UPSTREAM}/releases/tags/{tag}"))
    if release["tag_name"] != tag or release["draft"] or release["prerelease"] or not release["published_at"]:
        raise ValueError("Upstream release is not a published stable release")
    assets = {asset["name"]: asset["digest"] for asset in release["assets"]}
    for target, expected in sorted(payload["sha256"].items()):
        name = f"lucash-{target}.tar.gz"
        if assets.get(name) != f"sha256:{expected}":
            raise ValueError(f"Dispatch digest differs from published asset: {name}")
        archive = (archive_dir or temporary) / name
        if archive_dir is None:
            run("gh", "release", "download", tag, "--repo", UPSTREAM, "--pattern", name, "--dir", str(temporary))
        with archive.open("rb") as data:
            if hashlib.file_digest(data, "sha256").hexdigest() != expected:
                raise ValueError(f"Downloaded archive digest mismatch: {name}")
        run("gh", "attestation", "verify", str(archive), "--repo", UPSTREAM,
            "--signer-workflow", f"{UPSTREAM}/.github/workflows/lucash-release.yml",
            "--source-ref", f"refs/tags/{tag}", "--source-digest", sha, "--deny-self-hosted-runners")
    print(f"Verified published Lucash {tag} at {sha}; four archive digests and attestations match.", flush=True)


def fetch_source(payload, destination):
    tag = payload["tag"]
    ref = f"refs/tags/{tag}"
    run("git", "init", "-q", str(destination))
    run("git", "-C", str(destination), "fetch", "--depth=1", "--no-tags",
        f"https://github.com/{UPSTREAM}.git", f"{ref}:{ref}")
    if output("git", "-C", str(destination), "rev-parse", f"{ref}^{{commit}}") != payload["source_sha"]:
        raise ValueError("Fetched upstream source differs from verified tag")


def next_patch(tags):
    releases = [version(tag) for tag in tags if SEMVER.fullmatch(tag)]
    if not releases:
        raise ValueError("Cannot determine next immutable action version without an existing stable tag")
    major, minor, patch = max(releases)
    return f"v{major}.{minor}.{patch + 1}"


def image_pins(payload):
    return {"checker_version": payload["tag"], "archives": {
        "amd64": payload["sha256"]["x86_64-unknown-linux-gnu"],
        "arm64": payload["sha256"]["aarch64-unknown-linux-gnu"]}}


def current_state(root, payload):
    """Fail on downgrade; a matching committed state permits an exact retry."""
    lock = json.loads((root / "upstream-lock.json").read_text())
    current = version(lock["checker_version"])
    requested = version(payload["tag"])
    if requested < current:
        raise ValueError("Refusing to downgrade Lucash checker")
    if requested > current:
        return None
    if lock["upstream_commit"] != payload["source_sha"] or json.loads((root / "image-lock.json").read_text()) != image_pins(payload):
        raise ValueError("Equal checker release has incompatible immutable pins")
    state = root / "distribution-release.json"
    if not state.exists():
        return {"action_tag": None, "upstream": payload}  # manually published existing checker
    value = json.loads(state.read_text())
    if set(value) != {"action_tag", "upstream"}:
        raise ValueError("Existing downstream release state does not match exact dispatch")
    version(value["action_tag"])
    prior = validate(value["upstream"])
    if version(prior["tag"]) < current:
        # A maintainer manually advanced the pins; do not invent its action tag.
        # The earlier immutable tag can still be resumed independently.
        return {"action_tag": None, "upstream": payload}
    if prior != payload:
        raise ValueError("Existing downstream release state does not match exact dispatch")
    return value


def manifest_json(value):
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def dockerfile_update(content, old, payload):
    replacements = {
        f'io.lucash.checker.version="{old["checker_version"]}"':
            f'io.lucash.checker.version="{payload["tag"]}"',
        f'io.lucash.checker.revision="{old["upstream_commit"]}"':
            f'io.lucash.checker.revision="{payload["source_sha"]}"',
        f"'lsc {old['checker_version'][1:]}'": f"'lsc {payload['tag'][1:]}'",
    }
    for previous, changed in replacements.items():
        if content.count(previous) != 1:
            raise ValueError("Dockerfile release pin changed - review before syncing")
        content = content.replace(previous, changed)
    return content


def update(root, source, payload, action_tag):
    """Only update reviewed metadata/pins and immutable release state."""
    if current_state(root, payload) is not None:
        raise ValueError("Only a strictly newer verified release can be generated")
    version(action_tag)
    old = json.loads((root / "upstream-lock.json").read_text())
    wrapper, lock = generate(source, payload["tag"], payload["tag"], False)
    generated = json.loads(lock)
    if generated["upstream_commit"] != payload["source_sha"] or generated["checker_version"] != payload["tag"]:
        raise ValueError("Generated upstream pins differ from verified payload")
    dockerfile = dockerfile_update((root / "Dockerfile").read_text(), old, payload)
    files = {
        "action.yml": wrapper, "upstream-lock.json": lock,
        "image-lock.json": manifest_json(image_pins(payload)), "Dockerfile": dockerfile,
        "distribution-release.json": manifest_json({"action_tag": action_tag, "upstream": payload}),
    }
    for name, content in files.items():
        (root / name).write_text(content)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", required=True, action="store_true", help="No repo mutation")
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--archive-dir", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        verify_public(json.loads(args.payload.read_text()), Path(temp), args.archive_dir)

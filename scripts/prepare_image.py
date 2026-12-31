"""Prepare a minimal build context with attested binaries and exact upstream scanner."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
REPO = "lucash-org/lucash"
SCANNER = ("audit.py", "discovery.py", "reporting.py")
ARCHES = {"amd64": "x86_64", "arm64": "aarch64"}


def run(*args):
    subprocess.run(args, check=True, timeout=180)


def extract(archive, destination, digest):
    with archive.open("rb") as data:
        if hashlib.file_digest(data, "sha256").hexdigest() != digest:
            raise ValueError(f"Pinned archive digest mismatch: {archive.name}")
    with tarfile.open(archive, "r:gz") as tar:
        members = [m for m in tar.getmembers() if Path(m.name).name == "lsc"]
        if len(members) != 1 or not members[0].isfile() or not 0 < members[0].size <= 128 * 1024 * 1024:
            raise ValueError("Archive must contain exactly one regular, bounded lsc executable")
        with tar.extractfile(members[0]) as source, destination.open("xb") as output:
            shutil.copyfileobj(source, output)
    destination.chmod(0o755)


def load_pins(root=ROOT):
    upstream = json.loads((root / "upstream-lock.json").read_text())
    image = json.loads((root / "image-lock.json").read_text())
    version = upstream["checker_version"]
    sha = upstream["upstream_commit"]
    if upstream["preview"] is not False or not re.fullmatch(r"v\d+\.\d+\.\d+", version):
        raise ValueError("Image requires a stable exact release")
    if image["checker_version"] != version or not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError("Image and upstream pin mismatch")
    if set(image["archives"]) != set(ARCHES) or any(not re.fullmatch(r"[a-f0-9]{64}", d) for d in image["archives"].values()):
        raise ValueError("Image requires both architecture digests")
    dockerfile = (root / "Dockerfile").read_text()
    if f'io.lucash.checker.version="{version}"' not in dockerfile or f'io.lucash.checker.revision="{sha}"' not in dockerfile:
        raise ValueError("Image label pins must match upstream lock")
    return version, sha, image["archives"]


def prepare(output, source, archive_dir):
    version, sha, digests = load_pins()
    observed = subprocess.check_output(["gh", "api", f"repos/{REPO}/commits/tags/{version}", "--jq", ".sha"], text=True, timeout=30).strip()
    if observed != sha:
        raise ValueError("Published release tag does not match locked upstream revision")
    if output.exists():
        raise ValueError("Use a fresh build input directory")
    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory)
        if source is None:
            source = temp / "source"
            run("git", "init", "-q", str(source))
            run("git", "-C", str(source), "fetch", "--depth=1", f"https://github.com/{REPO}.git", sha)
        scanner = temp / "scanner"
        scanner.mkdir()
        for name in SCANNER:
            content = subprocess.check_output(["git", "-C", str(source), "show", f"{sha}:lucash/github-action/{name}"], timeout=30)
            (scanner / name).write_bytes(content)
        for arch, rustarch in ARCHES.items():
            name = f"lucash-{rustarch}-unknown-linux-gnu.tar.gz"
            archive = (archive_dir or temp) / name
            if archive_dir is None:
                run("gh", "release", "download", version, "--repo", REPO, "--pattern", name, "--dir", str(temp))
            run("gh", "attestation", "verify", str(archive), "--repo", REPO,
                "--signer-workflow", f"{REPO}/.github/workflows/lucash-release.yml",
                "--source-ref", f"refs/tags/{version}", "--source-digest", sha, "--deny-self-hosted-runners")
            extract(archive, temp / f"lsc-{arch}", digests[arch])
        output.mkdir()
        shutil.copytree(scanner, output / "scanner")
        for arch in ARCHES:
            shutil.copy2(temp / f"lsc-{arch}", output / f"lsc-{arch}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--archive-dir", type=Path, help="Optional existing archives, still attest and hash")
    args = parser.parse_args()
    prepare(ROOT / ".image-inputs", args.source, args.archive_dir)

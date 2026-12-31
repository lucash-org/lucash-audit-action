"""Run the optional immutable production OCI image with limited host access."""
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
IMAGE = re.compile(r"ghcr\.io/lucash-org/lucash-audit-action@sha256:[0-9a-f]{64}\Z")


def selected_root(workspace, directory):
    base = Path(workspace).resolve(strict=True)
    if Path(directory).is_absolute():
        raise ValueError("working-directory must be relative to GITHUB_WORKSPACE")
    root = (base / directory).resolve(strict=True)
    if not root.is_relative_to(base) or not root.is_dir():
        raise ValueError("working-directory must be inside GITHUB_WORKSPACE")
    if any(c in str(root) for c in ',\r\n"'):
        raise ValueError("Checkout path cannot safely be represented as a bind mount")
    observed = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--show-toplevel"], text=True, timeout=30).strip()
    if Path(observed).resolve() != root or not (root / ".git").is_dir():
        raise ValueError("Image mode requires a regular own Git checkout root, not a linked worktree")
    return root


def validate_inputs(env, lock):
    image = env["AUDIT_IMAGE"]
    if not IMAGE.fullmatch(image):
        raise ValueError("image must be an immutable ghcr.io/lucash-org/lucash-audit-action@sha256:... reference")
    if platform.system() != "Linux":
        raise ValueError("Image mode supports only Linux Docker runners; omit image for native macOS")
    if env.get("LSC_PATH") or env["LSC_VERSION"] != lock["checker_version"]:
        raise ValueError("Image mode requires the wrapper's exact pinned checker version and no lsc-path override")
    for flag in ("AUDIT_VERIFY", "AUDIT_SHELLCHECK"):
        if env[flag] not in ("true", "false"):
            raise ValueError(f"{flag} must be true or false")
    if env["AUDIT_LEVEL"] not in ("basic", "strict", "strong"):
        raise ValueError("Invalid lsc level")
    return image


def verify_labels(image, lock):
    labels = json.loads(subprocess.check_output(["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", image], text=True, timeout=30))
    if labels.get("io.lucash.checker.version") != lock["checker_version"] or labels.get("io.lucash.checker.revision") != lock["upstream_commit"]:
        raise ValueError("Image labels do not match the pinned checker and scanner revision")


def docker_args(image, root, env):
    return ["docker", "run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=256m",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--mount", f"type=bind,source={root},target=/workspace,readonly",
            "--workdir", "/workspace", "--env", "HOME=/tmp", "--env", "GITHUB_WORKSPACE=/workspace",
            "--env", "AUDIT_DIRECTORY=.", "--env", "LSC_BINARY=/usr/local/bin/lsc",
            # Explicitly pin the safe directory to the validated bind mount;
            # do not trust or mount the host's Git configuration.
            "--env", "GIT_CONFIG_COUNT=1", "--env", "GIT_CONFIG_KEY_0=safe.directory", "--env", "GIT_CONFIG_VALUE_0=/workspace",
            *[part for key in ("AUDIT_EXCLUDE", "AUDIT_VERIFY", "AUDIT_SHELLCHECK", "AUDIT_LEVEL")
              for part in ("--env", f"{key}={env[key]}")],
            image, "python3", "-B", "/opt/lucash-audit/audit.py"]


def main():
    env = os.environ
    lock = json.loads((ROOT / "upstream-lock.json").read_text())
    image = validate_inputs(env, lock)
    root = selected_root(env["GITHUB_WORKSPACE"], env["AUDIT_DIRECTORY"])
    subprocess.run(["docker", "pull", image], check=True, timeout=300)
    verify_labels(image, lock)
    # No token, Docker socket or host PATH is passed into the container.
    return subprocess.run(docker_args(image, root, env), timeout=900).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Lucash image mode failed: {error}", file=sys.stderr)
        sys.exit(1)

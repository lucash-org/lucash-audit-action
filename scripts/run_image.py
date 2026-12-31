"""Run the optional immutable production OCI image with limited host access."""
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys
import uuid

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
    git_dir = root / ".git"
    if Path(observed).resolve() != root or not git_dir.is_dir() or git_dir.is_symlink():
        raise ValueError("Image mode requires a regular own Git checkout root, not a linked worktree")
    reject_persisted_credentials(root)
    return root


def config_matches(root, regexp, names=False):
    command = ["git", "-C", str(root), "config", "--local"]
    if names:
        command.append("--name-only")
    result = subprocess.run(command + ["--get-regexp", regexp], capture_output=True, text=True, timeout=30)
    if result.returncode not in (0, 1):
        raise ValueError("Could not safely inspect local checkout configuration")
    return result.stdout if result.returncode == 0 else ""


def reject_persisted_credentials(root):
    # Do not expose ordinary actions/checkout HTTP auth or credential-backed URLs
    # in the read-only bind mount. This is not a general secret scanner.
    if config_matches(root, r"^(include|includeif)\.", names=True):
        raise ValueError("Image mode requires an ordinary checkout without local Git config includes; set persist-credentials: false")
    if config_matches(root, r"\.extraheader$", names=True):
        raise ValueError("Set persist-credentials: false on actions/checkout before using image mode")
    for line in config_matches(root, r"^remote\..*\.(url|pushurl)$").splitlines():
        _, separator, value = line.partition(" ")
        if separator:
            # Do not parse or report the secret-bearing value; even URL parser
            # errors may contain credentials. Only detect HTTP(S) userinfo.
            if re.match(r"^https?://[^/\s]+@", value, re.IGNORECASE):
                raise ValueError("Checkout remote URL contains HTTP credentials; image mode refuses to mount it")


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
    labels = labels or {}
    if labels.get("io.lucash.checker.version") != lock["checker_version"] or labels.get("io.lucash.checker.revision") != lock["upstream_commit"]:
        raise ValueError("Image labels do not match the pinned checker and scanner revision")


def docker_args(image, root, env):
    return ["docker", "run", "--rm", "--init", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=256m",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--mount", f"type=bind,source={root},target=/workspace,readonly",
            "--workdir", "/workspace", "--env", "HOME=/tmp", "--env", "GITHUB_WORKSPACE=/workspace",
            "--env", "AUDIT_DIRECTORY=.", "--env", "LSC_BINARY=/usr/local/bin/lsc",
            # Explicitly pin the safe directory to the validated bind mount;
            # do not trust or mount the host's Git configuration.
            "--env", "GIT_CONFIG_COUNT=3", "--env", "GIT_CONFIG_KEY_0=safe.directory", "--env", "GIT_CONFIG_VALUE_0=/workspace",
            "--env", "GIT_CONFIG_KEY_1=core.fsmonitor", "--env", "GIT_CONFIG_VALUE_1=false",
            "--env", "GIT_CONFIG_KEY_2=core.hooksPath", "--env", "GIT_CONFIG_VALUE_2=/dev/null",
            *[part for key in ("AUDIT_EXCLUDE", "AUDIT_VERIFY", "AUDIT_SHELLCHECK", "AUDIT_LEVEL")
              for part in ("--env", f"{key}={env[key]}")],
            image, "python3", "-B", "/opt/lucash-audit/audit.py"]


def run_isolated(image, root, env, capture_output=False):
    # No token, Docker socket or host PATH is passed into the container.
    name = "lucash-audit-" + uuid.uuid4().hex
    args = docker_args(image, root, env)
    args[2:2] = ["--name", name]
    # Docker client timeouts do not necessarily stop the container. Give the
    # isolated container a unique name and remove only that exact container.
    def terminate(signum, frame):
        raise SystemExit(128 + signum)
    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        return subprocess.run(args, timeout=900, text=True, capture_output=capture_output)
    finally:
        previous_interrupt = signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=60)
        finally:
            signal.signal(signal.SIGINT, previous_interrupt)
            signal.signal(signal.SIGTERM, previous)


def main():
    env = os.environ
    lock = json.loads((ROOT / "upstream-lock.json").read_text())
    image = validate_inputs(env, lock)
    root = selected_root(env["GITHUB_WORKSPACE"], env["AUDIT_DIRECTORY"])
    subprocess.run(["docker", "pull", image], check=True, timeout=300)
    verify_labels(image, lock)
    return run_isolated(image, root, env).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Lucash image mode failed: {error}", file=sys.stderr)
        sys.exit(1)

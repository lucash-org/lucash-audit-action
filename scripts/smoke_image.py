"""Run exact candidate OCI image against positive/negative integration fixtures."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from run_image import ROOT, docker_args, verify_labels


def smoke(image):
    verify_labels(image, json.loads((ROOT / "upstream-lock.json").read_text()))
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        env = {"AUDIT_EXCLUDE": "dist/**\nvendor/generated/**", "AUDIT_VERIFY": "true",
               "AUDIT_SHELLCHECK": "true", "AUDIT_LEVEL": "basic"}
        shell = root / "shell-script"
        shell.write_text("#!/usr/bin/env sh\necho hello\ntouch marker\n")
        typed = root / "contract.lsh"
        good = "# typed: strong\nfunction check(n: integer): boolean\n  requires n >= 1\n  ensures n > 0\n{\n  return 0\n}\n"
        typed.write_text(good)
        for name in ("dist/generated.sh", "vendor/generated/generated.sh"):
            path = root / name
            path.parent.mkdir(parents=True)
            path.write_text("#!/bin/sh\ncp $src /tmp\n")
        subprocess.run(["git", "-C", str(root), "add", "--", "."], check=True)

        def check(case, code, findings=(), options=env):
            start = time.monotonic()
            result = subprocess.run(docker_args(image, root, options), text=True, capture_output=True, timeout=120)
            elapsed = time.monotonic() - start
            output = result.stdout + result.stderr
            if result.returncode != code or any(f not in output for f in findings) or (root / "marker").exists():
                raise AssertionError(f"{case}: {result.returncode}\n{output}")
            print(f"{case}: expected exit {code}; {elapsed:.2f}s\n{output}")

        check("safe, contract proven and explicit generated exclusions", 0,
              ("proven", "ShellCheck checked 1", "Lucash checked 2"))
        check("excluded tracked unsafe scripts are found if exclusions removed", 1,
              ("unsafe-split", "dist/generated.sh", "vendor/generated/generated.sh"),
              env | {"AUDIT_EXCLUDE": "", "AUDIT_VERIFY": "false"})
        typed.write_text(good.replace("requires n >= 1", "requires n >= 0"))
        check("invalid contract refuted", 1, ("counterexample:", "n=0"))
        check("optional verification disabled", 0, (), env | {"AUDIT_VERIFY": "false"})
        typed.write_text('function wait_for(seconds: number) { sleep "$seconds"; }\nwait_for soon\n')
        shell.write_text("#!/usr/bin/env sh\ncp $src /tmp\n")
        check("unsafe ordinary and invalid typed scripts", 1, ("unsafe-split", "must be a number"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", help="Locally built image under test; this is not the public action entry point")
    args = parser.parse_args()
    smoke(args.image)

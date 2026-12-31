# Lucash shell static analysis

Static analysis for Bash and Lucash scripts in GitHub Actions. Automatically discover Git-tracked shell scripts without executing them, report shell hazards, and type-check Lucash code. Optionally use Z3 to verify supported Lucash contracts.

Use Lucash alongside ShellCheck, not as a replacement for it. ShellCheck provides linting for ordinary shell scripts; Lucash adds its own shell audit, gradual type checking, and optional contract verification. Enable ShellCheck in the same action to run both on the appropriate files.

This action wraps the reviewed [Lucash implementation](https://github.com/lucash-org/lucash/tree/main/lucash/github-action) at an immutable commit. No forked checker or copy of the audit engine is maintained here.

Use this action in an ordinary pull request workflow:

```yaml
name: Lucash shell static analysis
on: [pull_request]
permissions:
  contents: read
  attestations: read
jobs:
  audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: lucash-org/lucash-audit-action@v1.0.0
        with:
          shellcheck: "true"
          # verify: "true"
```

Use a reviewed full action commit SHA for maximum supply-chain stability. The default downloads an exact Lucash release and validates its checksum, tag-bound signed provenance from the official hosted-runner release workflow, and executable version. The default checker version is pinned to a specific upstream release; the release gate refuses a preview configuration. Optional tools must be present on the runner if enabled. Source mode remains an explicit option (compiles the pinned upstream checkout with its lockfile), or use an absolute path to a compatible trusted local lsc.

| Input | Default | Purpose |
| --- | --- | --- |
| version | v0.11.0 | Exact stable compatible Lucash release, or source |
| lsc-path | empty | Caller-provided compatible checker (takes precedence) |
| working-directory | . | Git root relative to workspace |
| exclude | empty | Newline-separated relative glob patterns |
| level | basic | Minimum type-checking level |
| shellcheck | false | ShellCheck on ordinary shell scripts |
| verify | false | Verify supported contracts with Z3 |

The binary output contains the installed checker path. Linux and macOS x86-64/ARM64 are supported in release mode. Python 3.10+, Git and GitHub CLI are required; optional tools are not silently skipped. See upstream documentation for discovery and verification limits; this is static analysis, not a proof of arbitrary runtime behavior or a sandbox. Use unprivileged PR workflows, never secret-bearing pull_request_target.

## Maintenance

`scripts/sync.py` generates the single root action metadata and lock from a local reviewed Lucash checkout. The generator owns this wrapper’s Marketplace name and description so upstream synchronization cannot silently revert the listing copy. Python 3.11+ with PyYAML is needed for maintenance/tests only. No write credentials or publishing automation are needed. For an actual release (after checking the exact tag and release CI):

```bash
python3 scripts/sync.py --source /path/to/lucash --ref v0.11.0 --version v0.11.0
python3 scripts/sync.py --source /path/to/lucash --ref v0.11.0 --version v0.11.0 --check
python3 -B -m unittest discover -s tests -v
python3 scripts/release_gate.py
```

Review the generated diff, pin the tag's exact commit, then open a normal action-repo PR. The binary smoke workflow exercises the root action on four hosted Linux/macOS architectures using the real release and rejects a preview configuration. No automated cross-repository write or credential grant is included. Future synchronization can run this same generator in a maintainer-approved PR workflow; never float the nested action reference or bypass provenance verification.

See RELEASE-CHECKLIST.md for the one-time listing and verification sequence.

For local integration before the actual release, use an already-built compatible
checker and a local Lucash checkout whose action implementation matches the lock:
```bash
python3 -B scripts/smoke_local.py --source /path/to/lucash --checker /absolute/path/to/lsc
```
This simulates input/output wiring to the pinned implementation offline; it is
not a replacement for the hosted composite-action download/provenance smoke.

# Lucash shell static analysis

Static analysis for Bash and Lucash scripts in GitHub Actions. Automatically discover Git-tracked shell scripts without executing them, report shell hazards, and type-check Lucash code. Optionally use Z3 to verify supported Lucash contracts.

Use Lucash alongside ShellCheck, not as a replacement for it. ShellCheck provides linting for ordinary shell scripts; Lucash adds its own shell audit, gradual type checking, and optional contract verification. Enable ShellCheck in the same action to run both on the appropriate files.

This action wraps the reviewed [Lucash implementation](https://github.com/lucash-org/lucash/tree/main/lucash/github-action) at an immutable commit. No forked checker or copy of the audit engine is maintained here. The optional image embeds the same exact immutable scanner files at build time.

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
| version | pinned in `action.yml` | Exact stable compatible Lucash release, or source |
| lsc-path | empty | Caller-provided compatible checker (takes precedence) |
| working-directory | . | Git root relative to workspace |
| exclude | empty | Newline-separated relative glob patterns |
| level | basic | Minimum type-checking level |
| shellcheck | false | ShellCheck on ordinary shell scripts |
| verify | false | Verify supported contracts with Z3 |
| image | empty | Immutable prebuilt Linux image reference (optional) |

The binary output contains the installed checker path in native mode and is empty in image mode (the binary lives inside the container). Linux and macOS x86-64/ARM64 are supported in release mode. Python 3.10+, Git and GitHub CLI are required; optional tools are not silently skipped. See upstream documentation for discovery and verification limits; this is static analysis, not a proof of arbitrary runtime behavior or a sandbox. Use unprivileged PR workflows, never secret-bearing pull_request_target.

## Generated-file exclusions

Use explicit Git-root-relative multiline globs for tracked generated files you do not intend to audit. For example:

```yaml
with:
  exclude: |
    dist/**
    vendor/generated/**
```

Tracked generated files are not excluded by default; any file header can be supplied by an untrusted author. Do not use broad exclusions that hide scripts you want checked.

## Optional prebuilt Linux image

Native mode remains the default. To use a published image instead, pin the actual digest from a tested release's **Prebuilt Linux CI image** workflow summary:

```yaml
- uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
  with:
    persist-credentials: false
- uses: lucash-org/lucash-audit-action@<reviewed-action-release>
  with:
    image: ghcr.io/lucash-org/lucash-audit-action@sha256:<verified-manifest-digest>
    shellcheck: "true"
    verify: "true"
    exclude: |
      dist/**
      vendor/generated/**
```

This is illustrative until a tested image release is published; substitute real release and digest, never a floating tag. Before selecting the digest, independently verify provenance with `gh attestation verify oci://ghcr.io/lucash-org/lucash-audit-action@sha256:<verified-manifest-digest> --repo lucash-org/lucash-audit-action --signer-workflow lucash-org/lucash-audit-action/.github/workflows/image.yml --source-ref refs/tags/<reviewed-action-release> --deny-self-hosted-runners`; image mode itself pins the digest and checks its locked version/revision labels. Debian slim includes Lucash's pinned native Linux `lsc`, Python, Git, CA certificates, ShellCheck and Z3 on amd64 and arm64. This repository is MIT-licensed; bundled Debian packages retain their individual licenses and copyright notices. The image does not force ShellCheck or verification on: toggle each as desired. Image mode is Linux Docker only (macOS uses native mode), requires a regular Git checkout root (not a linked worktree), and rejects source mode, version mismatches and `lsc-path`. It pulls before running a read-only, no-network, capability-dropped container as the runner UID/GID, with only the selected checkout bind-mounted and explicit audit settings passed in. It rejects local Git config includes, persisted HTTP extra headers, and credential-bearing HTTP remote URLs, but is not a secret scanner. Do not include sensitive files in the checkout or use a privileged or secret-bearing PR workflow. The container does not execute discovered scripts. Warm image startup avoids installation; cold pulls may cost more than native execution, especially with Z3 included.

## Maintenance

`scripts/sync.py` generates the single root action metadata and lock from a local reviewed Lucash checkout. The generator owns this wrapper’s Marketplace name and description so upstream synchronization cannot silently revert the listing copy. Python 3.11+ with PyYAML is needed for maintenance/tests only. Native action synchronization needs no write credentials; the separate protected-tag image publisher uses only its release-scoped GitHub token and attestation permissions. For an actual release (after checking the exact tag and release CI):

```bash
release=vMAJOR.MINOR.PATCH # substitute the verified release tag
python3 scripts/sync.py --source /path/to/lucash --ref "$release" --version "$release"
python3 scripts/sync.py --source /path/to/lucash --ref "$release" --version "$release" --check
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

### Build and test an image locally

After reviewing a new Lucash release, update `image-lock.json` archive SHA-256 pins and the Dockerfile's checker version/revision labels along with the wrapper lock. The prepare script checks the published tag, pinned archive digests and signed upstream provenance, and reads scanner sources at the exact locked commit. It refuses stale build input directories; use a fresh checkout or remove only the generated `.image-inputs` after inspection. It needs authenticated `gh` for verification but no write privileges. Build and smoke the exact image:

```bash
python3 -B scripts/prepare_image.py
# Run separately for linux/amd64 and linux/arm64 on compatible Docker runners.
docker build --platform linux/arm64 -t lucash-ci:test .
python3 -B scripts/smoke_image.py lucash-ci:test
```

The image builds on both native architecture runners in CI. Before enabling publishing, restrict creation of `v*` tags to the approved release owner/bot and block updates/deletions via repository rules. A protected semver release tag can publish the exact tested architecture artifacts, attest their combined manifest and promote its digest to the release tag without rebuilding. No PR publishes. The first GHCR package starts private even if this repository is public; a maintainer must explicitly set this specific package to public and verify anonymous pulls of both platform manifests before documenting or pinning its digest in consumers. Never overwrite the release image tag; consumers should use the immutable manifest digest.

### Automatic downstream release synchronization

The upstream Lucash release workflow may call the named `lucash-distribute.yml` workflow on `main` using a **repository-scoped Actions-write** token and one `manifest` JSON input containing `tag`, `source_sha` and `sha256` for exactly the four native archive targets. No cross-repository Contents write is needed. Actions-write permissions are scoped to this repository, not a single named workflow: the credential could also dispatch/cancel other workflows here, so restrict its lifetime and repository selection. Within this repository, the workflow's own scoped `GITHUB_TOKEN` independently verifies the public stable tag, commit, all archive digests and hosted release attestations. It generates only the approved wrapper/image pin files and immutable release state in a predictable candidate branch. It dispatches existing native CI (all four hosted targets) and image CI (both native Linux architectures) at that exact candidate commit and waits for both to pass, including the two dispatch aggregates. If main changed in the meantime, sync fails safely rather than overwriting it. On success, it atomically advances main and creates the next SemVer patch tag. It explicitly dispatches the protected-tag image workflow, waits for a successful publication job, then creates the GitHub Release. GITHUB_TOKEN pushes do not trigger ordinary workflow runs, but `workflow_dispatch` does. No tag/image overwrite or downgrade is allowed. The upstream publisher serializes dispatch and waits for its exact run. Manual concurrent dispatches use GitHub’s single-pending concurrency behavior; if a pending run is canceled, re-dispatch its exact verified manifest. Re-dispatch the same verified manifest to resume an interrupted release; an exact historical tag may finish without moving main backward, and a newer release completes the prior promoted state first. Candidate branches include the base SHA so retried fixes on main stage a fresh branch; existing unexpected branches/tags/releases fail closed instead of forcing changes.

Protect `main` with the two required GitHub Actions contexts `audit-ci-gate` and `audit-image-gate` (no bypass). Both run even when a PR dependency fails or is skipped and succeed only when every dependency succeeds. The tag-only `publish` job is not a main-branch requirement. A normal push or PR produces these required check names. Explicit dispatch runs instead use distinct `audit-ci-dispatch-gate` and `audit-image-dispatch-gate` names to avoid collisions between GitHub check runs and commit statuses. After the publisher verifies the exact candidate SHA, repository, branch, workflow/run/job identities, every native and image job and both dispatch aggregates, and confirms main and the candidate are unchanged, its job-scoped `statuses: write` permission reports the two required commit statuses for that same SHA with links to the verified runs. No other context is reported and no status is written for tag-only publication. The main update and immutable tag creation remain a single non-forced atomic push. Do not require pull requests in this publisher repository; do not grant admin or bot bypass. Confirm that the platform accepts these commit statuses from GitHub Actions under the intended no-bypass rules before enforcing on main. If GitHub rejects the atomic push, no new release tag is created and the workflow stops. Preserve the independent immutable `v*` tag rules. The existing Marketplace listing and GHCR package must be public and configured by the owner. The supported GitHub Releases API publishes an installable action version but does not have a Marketplace-publish checkbox; after release the run performs a best-effort anonymous read of the public Marketplace listing for the exact tag. If not confirmed, its summary and warning identify the release UI follow-up. Do not claim an API release updated the Marketplace until the public listing shows that version.

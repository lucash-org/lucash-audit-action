"""Release the exact verified and tested generated downstream commit; dispatch is repeatable."""
import json
from http.client import HTTPException
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.request import Request, urlopen

from release_sync import (ROOT, PIN_FILES, current_state, fetch_source, next_patch,
                          output, run, update, validate, verify_public, version, SEMVER)

REPOSITORY = "lucash-org/lucash-audit-action"
IMAGE = "ghcr.io/" + REPOSITORY
MANIFEST = re.compile(r"sha256:[a-f0-9]{64}\Z")
WORKFLOWS = ("ci.yml", "image.yml")
GATES = {"ci.yml": "audit-ci-gate", "image.yml": "audit-image-gate"}
DISPATCH_GATES = {workflow: context.replace("-gate", "-dispatch-gate") for workflow, context in GATES.items()}
AUTH = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")


def git(*args):
    return output("git", *args, cwd=ROOT)


def git_write(*args):
    run("git", *AUTH, *args, cwd=ROOT)


def event_payload(env):
    if (env.get("GITHUB_REPOSITORY") != REPOSITORY or env.get("GITHUB_REF") != "refs/heads/main"
            or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"):
        raise ValueError("Release sync may only run on the intended repository default branch dispatch")
    event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
    inputs = event.get("inputs")
    if not isinstance(inputs, dict) or set(inputs) != {"manifest"} or not isinstance(inputs["manifest"], str):
        raise ValueError("Expected the named workflow's manifest JSON input")
    return validate(json.loads(inputs["manifest"]))


def refresh():
    git_write("fetch", "--tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    return git("rev-parse", "refs/remotes/origin/main")


def remote_branch(branch):
    ref = f"refs/heads/{branch}"
    found = git("ls-remote", "--heads", "origin", ref)
    if not found:
        return None
    git_write("fetch", "origin", f"{ref}:refs/remotes/origin/{branch}")
    return git("rev-parse", f"refs/remotes/origin/{branch}")


def prepare_commit(payload, base, temporary):
    branch = f"automation/lucash-release-{payload['tag']}-{base}"
    existing = remote_branch(branch)
    action_tag = next_patch(git("tag", "--list", "v*").splitlines())
    source = temporary / "upstream"
    fetch_source(payload, source)
    update(ROOT, source, payload, action_tag)
    git_write("diff", "--check")
    git_write("add", "--", *PIN_FILES)
    tree = git("write-tree")
    if existing:
        # A staged retry may only use exactly the generated tree and same base.
        parents = git("rev-list", "--parents", "-n", "1", existing).split()
        if parents != [existing, base] or git("rev-parse", f"{existing}^{{tree}}") != tree:
            raise ValueError("Existing candidate branch differs; refusing overwrite, review branch")
        commit = existing
    else:
        git_write("-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                  "commit", "-m", f"chore: sync Lucash {payload['tag']} for {action_tag}")
        commit = git("rev-parse", "HEAD")
        git_write("push", "origin", f"{commit}:refs/heads/{branch}")
    print(f"Generated exact downstream candidate {commit}, pending {action_tag}.", flush=True)
    return branch, commit, action_tag


def exact_run(run_data, workflow, ref, sha):
    return (run_data.get("head_sha") == sha and run_data.get("head_branch") == ref
            and run_data.get("event") == "workflow_dispatch"
            and run_data.get("path") == f".github/workflows/{workflow}"
            and (run_data.get("repository") or {}).get("full_name") == REPOSITORY
            and (run_data.get("head_repository") or {}).get("full_name") == REPOSITORY)


def workflow_runs(workflow, ref, sha):
    response = json.loads(output("gh", "api", "--method", "GET",
        f"repos/{REPOSITORY}/actions/workflows/{workflow}/runs",
        "-f", f"head_sha={sha}", "-f", "event=workflow_dispatch", "-F", "per_page=100"))
    return sorted((r for r in response["workflow_runs"] if exact_run(r, workflow, ref, sha)),
                  key=lambda r: r["id"], reverse=True)


def jobs_for(run_id, sha=None):
    # GitHub's default `filter=latest` reports the newest execution of each
    # individual job, including successful jobs retained by a partial rerun.
    pages = json.loads(output("gh", "api", f"repos/{REPOSITORY}/actions/runs/{run_id}/jobs?filter=latest",
                              "--paginate", "--slurp"))
    observed = {}
    for page in pages:
        for job in page["jobs"]:
            if (job.get("run_id") != run_id or (sha is not None and job.get("head_sha") != sha)
                    or job.get("status") != "completed"):
                raise ValueError("Job identity or completion mismatch")
            if job["name"] in observed:
                raise ValueError("Duplicate job name; refusing ambiguous CI evidence")
            observed[job["name"]] = job["conclusion"]
    return observed


def published_job(run_id):
    return jobs_for(run_id).get("publish") == "success"


def require_test_jobs(workflow, run_id, sha=None, require_aggregate=True):
    required = {
        "ci.yml": {"metadata", "binary-smoke (ubuntu-24.04)", "binary-smoke (ubuntu-24.04-arm)",
                   "binary-smoke (macos-26-intel)", "binary-smoke (macos-26)"},
        "image.yml": {"build (ubuntu-24.04, amd64)", "build (ubuntu-24.04-arm, arm64)"},
    }[workflow]
    # Older immutable image tags may predate the aggregate check. Their
    # protected-tag publication still requires both builds and the publish job.
    if require_aggregate:
        required.add(DISPATCH_GATES[workflow])
    observed = jobs_for(run_id, sha)
    if any(observed.get(name) != "success" for name in required):
        raise ValueError(f"{workflow} reports green but did not pass every required exact-head test job")


def trigger(workflow, ref, sha, require_publish=False):
    runs = workflow_runs(workflow, ref, sha)
    # A previous successful run must not mask a newer failed or queued run.
    latest = runs[0] if runs else None
    if latest and latest["status"] != "completed":
        return latest["id"]
    if latest and latest["conclusion"] == "success" and (not require_publish or published_job(latest["id"])):
        return latest["id"]
    seen = {r["id"] for r in runs}
    run("gh", "workflow", "run", workflow, "--repo", REPOSITORY, "--ref", ref)
    until = time.monotonic() + 180
    while time.monotonic() < until:
        new = next((r for r in workflow_runs(workflow, ref, sha) if r["id"] not in seen), None)
        if new:
            return new["id"]
        time.sleep(5)
    raise TimeoutError(f"No exact-head {workflow} dispatch run appeared for {ref}")


def wait_green(ids, sha, ref, require_aggregate=True):
    pending = dict(ids)
    checked = {}
    deadline = time.monotonic() + 40 * 60
    while pending and time.monotonic() < deadline:
        for workflow, run_id in list(pending.items()):
            actual = json.loads(output("gh", "api", f"repos/{REPOSITORY}/actions/runs/{run_id}"))
            if actual.get("id") != run_id or not exact_run(actual, workflow, ref, sha):
                raise ValueError("Run identity mismatch")
            if actual["status"] == "completed":
                if actual["conclusion"] != "success":
                    raise RuntimeError(f"{workflow} failed on exact candidate: {actual['html_url']}")
                attempt = actual.get("run_attempt")
                if type(attempt) is not int or attempt < 1:
                    raise ValueError("Missing or invalid workflow run attempt")
                require_test_jobs(workflow, run_id, sha, require_aggregate)
                checked[workflow] = (run_id, attempt)
                print(f"{workflow} green on {sha}: {actual['html_url']}", flush=True)
                del pending[workflow]
        if pending:
            time.sleep(15)
    if pending:
        raise TimeoutError(f"Timed out waiting for exact test workflows: {', '.join(pending)}")
    return checked


def require_latest_runs(checked, sha, branch):
    for workflow, (run_id, attempt) in checked.items():
        runs = workflow_runs(workflow, branch, sha)
        latest = runs[0] if runs else None
        if (not latest or latest.get("id") != run_id or latest.get("run_attempt") != attempt
                or latest.get("status") != "completed" or latest.get("conclusion") != "success"):
            raise RuntimeError(f"{workflow} latest exact candidate run or attempt changed")


def report_gate(commit, context, run_id, state):
    # Construct URL from the verified run identity; never allow manifest inputs
    # to choose the context, state, target SHA, or URL.
    description = ("All required exact-candidate jobs passed" if state == "success"
                   else "CI evidence changed during promotion; retry required")
    response = json.loads(output("gh", "api", "--method", "POST", f"repos/{REPOSITORY}/statuses/{commit}",
        "-f", f"state={state}", "-f", f"context={context}", "-f", f"description={description}",
        "-f", f"target_url=https://github.com/{REPOSITORY}/actions/runs/{run_id}"))
    if response.get("state") != state or response.get("context") != context:
        raise ValueError("GitHub did not acknowledge the requested gate status")


def report_candidate_gates(ids, base, commit, branch, tag):
    """Bridge verified dispatch checks to required commit status contexts."""
    if set(ids) != set(WORKFLOWS) or not branch.startswith("automation/lucash-release-"):
        raise ValueError("Only the complete generated branch CI evidence may report gate statuses")
    checked = wait_green(ids, commit, branch)
    # Dispatch jobs alone may not satisfy required status rules for a direct
    # push. A narrowly scoped writer reports the same exact evidence only after
    # BOTH workflows and ALL required jobs succeeded. No tag gets a status.
    if refresh() != base or remote_branch(branch) != commit:
        raise RuntimeError("Candidate or main changed since CI validation; refusing gate statuses")
    if git("ls-remote", "--tags", "origin", f"refs/tags/{tag}"):
        raise ValueError("Action release tag already exists; refusing gate statuses")
    require_latest_runs(checked, commit, branch)
    attempted = []
    try:
        for workflow, context in GATES.items():
            require_latest_runs(checked, commit, branch)
            attempted.append((context, ids[workflow]))
            report_gate(commit, context, ids[workflow], "success")
        require_latest_runs(checked, commit, branch)
    except Exception:
        # If a newer run or rerun is observed after any write, close every
        # attempted context (including an ambiguous HTTP response). Never push
        # or tag after an evidence race, even when revocation itself fails.
        for context, run_id in attempted:
            try:
                report_gate(commit, context, run_id, "failure")
            except Exception as error:
                print(f"::error::Could not revoke candidate status {context}: {type(error).__name__}", flush=True)
        raise


def promote(base, commit, tag):
    if refresh() != base:
        raise RuntimeError("Main changed since candidate validation; refusing stale update")
    if git("ls-remote", "--tags", "origin", f"refs/tags/{tag}"):
        raise ValueError("Action release tag already exists; refusing overwrite")
    # A single atomic push cannot update main without its immutable release tag.
    # Do not force or bypass repository rules. A restrictive rule may block sync.
    git_write("push", "--atomic", "origin", f"{commit}:refs/heads/main", f"{commit}:refs/tags/{tag}")
    if refresh() != commit or git("rev-parse", f"refs/tags/{tag}^{{commit}}") != commit:
        raise ValueError("Promoted main and tag do not match verified candidate")


def tag_commit(tag, state):
    commit = git("rev-parse", f"refs/tags/{tag}^{{commit}}")
    recorded = json.loads(git("show", f"{commit}:distribution-release.json"))
    if recorded != state:
        raise ValueError("Release tag does not contain expected immutable state")
    # Historicals may finish publication without moving main backward; the
    # existing tag must still be an ancestor of current main.
    git_write("merge-base", "--is-ancestor", commit, "refs/remotes/origin/main")
    return commit


def historical_state(payload):
    """Find exact immutable prior promotion, never retag an older checker."""
    matches = []
    for tag in sorted((t for t in git("tag", "--list", "v*").splitlines()
                       if SEMVER.fullmatch(t)), key=version, reverse=True):
        ref = f"refs/tags/{tag}:distribution-release.json"
        exists = subprocess.run(["git", "cat-file", "-e", ref], cwd=ROOT, capture_output=True, timeout=30)
        if exists.returncode != 0:
            continue
        state = json.loads(git("show", ref))
        if state == {"action_tag": tag, "upstream": payload}:
            matches.append(state)
    if len(matches) > 1:
        raise ValueError("More than one downstream tag records this upstream release")
    return matches[0] if matches else None


def ensure_image(tag, commit):
    # GITHUB_TOKEN tag pushes do not start workflows. Explicit workflow_dispatch
    # is a documented exception, and runs the protected-tag publisher at this tag.
    run_id = trigger("image.yml", tag, commit, require_publish=True)
    wait_green({"image.yml": run_id}, commit, tag, require_aggregate=False)
    if not published_job(run_id):
        raise ValueError("Image workflow passed without an actual successful protected-tag publish job")
    # The publisher writes only after promotion verifies the exact manifest.
    # This runner has never logged in to GHCR: public anonymous resolution is a
    # required release gate, not merely a successful authenticated push.
    digest = json.loads(output("docker", "buildx", "imagetools", "inspect", f"{IMAGE}:{tag}",
                               "--format", "{{json .Manifest.Digest}}"))
    if not isinstance(digest, str) or not MANIFEST.fullmatch(digest):
        raise ValueError("Public image tag did not resolve to an immutable manifest digest")
    raw = json.loads(output("docker", "buildx", "imagetools", "inspect", f"{IMAGE}@{digest}", "--raw"))
    platforms = {(m.get("platform", {}).get("os"), m.get("platform", {}).get("architecture")) for m in raw["manifests"]}
    if platforms != {("linux", "amd64"), ("linux", "arm64")}:
        raise ValueError("Public image must resolve exactly both tested Linux architectures")
    # Short-lived artifact cross-check when available. If it expired, the exact
    # successful protected-tag run + live digest attestation still binds a retry.
    with tempfile.TemporaryDirectory() as directory:
        try:
            run("gh", "run", "download", str(run_id), "--repo", REPOSITORY,
                "--name", "image-release-digest", "--dir", directory)
        except subprocess.CalledProcessError:
            print("Release image artifact unavailable; verifying live immutable manifest provenance.", flush=True)
        else:
            result = json.loads((Path(directory) / "image-release.json").read_text())
            if result != {"tag": tag, "source_sha": commit, "digest": digest}:
                raise ValueError("Image release artifact differs from live public manifest")
    run("gh", "attestation", "verify", f"oci://{IMAGE}@{digest}", "--repo", REPOSITORY,
        "--signer-workflow", f"{REPOSITORY}/.github/workflows/image.yml", "--source-ref", f"refs/tags/{tag}",
        "--source-digest", commit, "--deny-self-hosted-runners")
    print(f"Image publish job and attestation verified: {IMAGE}@{digest}, run {run_id}", flush=True)
    return digest


MARKETPLACE = "https://github.com/marketplace/actions/lucash-shell-static-analysis"


def parse_marketplace(html, tag):
    # Best-effort public page data, not a supported mutation or API contract.
    match = re.search(r'<script type="application/json" data-target="react-app\.embeddedData">(.*?)</script>', html, re.S)
    if not match:
        return None
    page = json.loads(match[1])["payload"]
    repo = page["repository"]
    if f'{repo["owner"]}/{repo["name"]}' != REPOSITORY:
        return None
    return any(item["tagName"] == tag and item["isPrerelease"] is False for item in page["releaseData"]["releases"])


def marketplace_status(tag):
    # Read anonymously and never send GH_TOKEN to a webpage. Listing data can
    # lag behind release creation; only exact observed published versions count.
    try:
        with urlopen(Request(MARKETPLACE, headers={"User-Agent": "Lucash release verification"}), timeout=15) as response:
            if response.geturl() != MARKETPLACE:
                return None
            content = response.read(4 * 1024 * 1024 + 1)
            if len(content) > 4 * 1024 * 1024:
                return None
        return parse_marketplace(content.decode("utf-8"), tag)
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        return None


def release(tag, payload, commit, digest, latest):
    marker = f"<!-- lucash-release-sync:{payload['source_sha']}:{commit}:{digest} -->"
    tags = output("gh", "api", "--paginate", f"repos/{REPOSITORY}/releases?per_page=100", "--jq", ".[].tag_name").splitlines()
    if tag in tags:
        existing = json.loads(output("gh", "release", "view", tag, "--repo", REPOSITORY,
                                     "--json", "tagName,isDraft,isPrerelease,body,url"))
        if existing["tagName"] != tag or existing["isDraft"] or existing["isPrerelease"] or marker not in existing["body"]:
            raise ValueError("Unexpected existing release; refusing overwrite")
    else:
        notes = (f"Pins Lucash {payload['tag']} with verified native archive digests.\n\n"
                 f"The tested and attested OCI image is `{IMAGE}@{digest}`.\n\n"
                 "GitHub Marketplace publication checkbox is a separate UI operation if the listing does not update automatically.\n\n" + marker)
        flags = [] if latest else ["--latest=false"]
        run("gh", "release", "create", tag, "--repo", REPOSITORY, "--verify-tag", "--title", tag, "--notes", notes, *flags)
    summary = f"GitHub release: https://github.com/{REPOSITORY}/releases/tag/{tag}\n"
    listed = marketplace_status(tag)
    if listed is True:
        summary += f"Verified exact public Marketplace listing version: {tag} ({MARKETPLACE})\n"
    else:
        summary += (f"Marketplace listing version {tag} was not confirmed. The supported Releases API has no Marketplace-publish flag; "
                    f"check the listing ({MARKETPLACE}) and select the Marketplace checkbox on this release if needed.\n")
        print(f"::warning::Marketplace version {tag} not yet verified; verify release UI separately.", flush=True)
    print(summary, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as handle:
            handle.write(summary)


def finish(state):
    tag = state["action_tag"]
    commit = tag_commit(tag, state)
    digest = ensure_image(tag, commit)
    current = json.loads((ROOT / "upstream-lock.json").read_text())["checker_version"]
    latest_tag = max((t for t in git("tag", "--list", "v*").splitlines() if SEMVER.fullmatch(t)), key=version)
    release(tag, state["upstream"], commit, digest, latest=(tag == latest_tag and current == state["upstream"]["tag"]))


def main():
    payload = event_payload(os.environ)
    with tempfile.TemporaryDirectory() as temp:
        temporary = Path(temp)
        verify_public(payload, temporary)
        base = refresh()
        git_write("switch", "--detach", base)
        old_tag = historical_state(payload)
        if old_tag:
            finish(old_tag)
            return  # no pin rollback, even after newer releases
        state = current_state(ROOT, payload)
        if state:
            if state["action_tag"] is None:
                print("Upstream checker already pinned by manual release; nothing to change.", flush=True)
                return
            raise ValueError("Current release state has no matching immutable tag")
        prior_file = ROOT / "distribution-release.json"
        if prior_file.exists():
            prior = json.loads(prior_file.read_text())
            prior_payload = validate(prior["upstream"])
            lock_version = version(json.loads((ROOT / "upstream-lock.json").read_text())["checker_version"])
            prior_version = version(prior_payload["tag"])
            if (prior_version > lock_version or historical_state(prior_payload) != prior
                    or (prior_version == lock_version and current_state(ROOT, prior_payload) != prior)):
                raise ValueError("Previous current release state cannot be resumed safely")
            # Complete any previously promoted release before advancing to the
            # next checker; already published releases are idempotent checks.
            finish(prior)
            if refresh() != base:
                raise RuntimeError("Main changed while completing prior release")
        branch, commit, tag = prepare_commit(payload, base, temporary)
        ids = {workflow: trigger(workflow, branch, commit) for workflow in WORKFLOWS}
        report_candidate_gates(ids, base, commit, branch, tag)
        promote(base, commit, tag)
        finish({"action_tag": tag, "upstream": payload})


if __name__ == "__main__":
    main()

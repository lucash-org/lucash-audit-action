"""Release the exact verified and tested generated downstream commit; dispatch is repeatable."""
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time

from release_sync import (ROOT, PIN_FILES, current_state, fetch_source, next_patch,
                          output, run, update, validate, verify_public)

REPOSITORY = "lucash-org/lucash-audit-action"
IMAGE = "ghcr.io/" + REPOSITORY
MANIFEST = re.compile(r"sha256:[a-f0-9]{64}\Z")
WORKFLOWS = ("ci.yml", "image.yml")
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
    branch = f"automation/lucash-release-{payload['tag']}"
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


def workflow_runs(workflow, ref, sha):
    response = json.loads(output("gh", "api", "--method", "GET",
        f"repos/{REPOSITORY}/actions/workflows/{workflow}/runs",
        "-f", f"head_sha={sha}", "-f", "event=workflow_dispatch", "-F", "per_page=100"))
    return [r for r in response["workflow_runs"] if r["head_sha"] == sha and r["head_branch"] == ref
            and r["event"] == "workflow_dispatch"]


def trigger(workflow, ref, sha):
    runs = workflow_runs(workflow, ref, sha)
    good = next((r for r in runs if r["status"] == "completed" and r["conclusion"] == "success"), None)
    pending = next((r for r in runs if r["status"] != "completed"), None)
    if good or pending:
        return (good or pending)["id"]
    seen = {r["id"] for r in runs}
    run("gh", "workflow", "run", workflow, "--repo", REPOSITORY, "--ref", ref)
    until = time.monotonic() + 180
    while time.monotonic() < until:
        new = next((r for r in workflow_runs(workflow, ref, sha) if r["id"] not in seen), None)
        if new:
            return new["id"]
        time.sleep(5)
    raise TimeoutError(f"No exact-head {workflow} dispatch run appeared for {ref}")


def wait_green(ids, sha, ref):
    pending = dict(ids)
    deadline = time.monotonic() + 40 * 60
    while pending and time.monotonic() < deadline:
        for workflow, run_id in list(pending.items()):
            actual = json.loads(output("gh", "api", f"repos/{REPOSITORY}/actions/runs/{run_id}"))
            if actual["head_sha"] != sha or actual["head_branch"] != ref or actual["event"] != "workflow_dispatch":
                raise ValueError("Run identity mismatch")
            if actual["status"] == "completed":
                if actual["conclusion"] != "success":
                    raise RuntimeError(f"{workflow} failed on exact candidate: {actual['html_url']}")
                print(f"{workflow} green on {sha}: {actual['html_url']}", flush=True)
                del pending[workflow]
        if pending:
            time.sleep(15)
    if pending:
        raise TimeoutError(f"Timed out waiting for exact test workflows: {', '.join(pending)}")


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
    # If main moved forward, only retry the existing release while it remains
    # the current checker, and only if its tag is an ancestor of main.
    git_write("merge-base", "--is-ancestor", commit, "refs/remotes/origin/main")
    return commit


def ensure_image(tag, commit):
    # GITHUB_TOKEN tag pushes do not start workflows. Explicit workflow_dispatch
    # is a documented exception, and runs the protected-tag publisher at this tag.
    run_id = trigger("image.yml", tag, commit)
    wait_green({"image.yml": run_id}, commit, tag)
    jobs = json.loads(output("gh", "api", f"repos/{REPOSITORY}/actions/runs/{run_id}/jobs", "--paginate", "--slurp"))
    if not any(job["name"] == "publish" and job["conclusion"] == "success"
               for page in jobs for job in page["jobs"]):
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


def release(tag, payload, commit, digest):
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
        run("gh", "release", "create", tag, "--repo", REPOSITORY, "--verify-tag", "--title", tag, "--notes", notes)
    summary = f"GitHub release: https://github.com/{REPOSITORY}/releases/tag/{tag}\n"
    summary += "Verify Marketplace listing version separately; the public Releases API has no Marketplace-publish flag.\n"
    print(summary, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as handle:
            handle.write(summary)


def main():
    payload = event_payload(os.environ)
    with tempfile.TemporaryDirectory() as temp:
        temporary = Path(temp)
        verify_public(payload, temporary)
        base = refresh()
        git_write("switch", "--detach", base)
        state = current_state(ROOT, payload)
        if state and state["action_tag"] is None:
            print("Upstream checker already pinned by manual release; nothing to change.", flush=True)
            return
        if state:
            tag = state["action_tag"]
            commit = tag_commit(tag, state)
        else:
            branch, commit, tag = prepare_commit(payload, base, temporary)
            ids = {workflow: trigger(workflow, branch, commit) for workflow in WORKFLOWS}
            wait_green(ids, commit, branch)
            promote(base, commit, tag)
        digest = ensure_image(tag, commit)
        release(tag, payload, commit, digest)


if __name__ == "__main__":
    main()

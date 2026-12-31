"""Local deterministic release lifecycle controls; no external mutations."""
import hashlib
import os
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import release_sync as sync
import orchestrate_release as orchestration
from prepare_image import load_pins

# Explicit fixture pins must not depend on the real wrapper's current version;
# otherwise a successful version bump breaks this test suite on the candidate.
LIVE = json.loads((ROOT / "upstream-lock.json").read_text())
CURRENT = {"checker_version": "v0.11.0", "upstream_commit": "a" * 40,
           "preview": False, "upstream_metadata_sha256": "d" * 64}
IMAGE = {"checker_version": CURRENT["checker_version"],
         "archives": {"amd64": "e" * 64, "arm64": "f" * 64}}
PAYLOAD = {"tag": "v0.12.0", "source_sha": "b" * 40,
           "sha256": {target: hashlib.sha256(target.encode()).hexdigest() for target in sync.TARGETS}}
OLD_PAYLOAD = {"tag": CURRENT["checker_version"], "source_sha": CURRENT["upstream_commit"],
               "sha256": PAYLOAD["sha256"] | {
                   "x86_64-unknown-linux-gnu": IMAGE["archives"]["amd64"],
                   "aarch64-unknown-linux-gnu": IMAGE["archives"]["arm64"]}}


def fixture_root(folder):
    root = Path(folder) / "wrapper"
    root.mkdir()
    for name in sync.PIN_FILES[:-1]:
        shutil.copy2(ROOT / name, root / name)
    (root / "upstream-lock.json").write_text(json.dumps(CURRENT))
    (root / "image-lock.json").write_text(json.dumps(IMAGE))
    dockerfile = root / "Dockerfile"
    dockerfile.write_text(sync.dockerfile_update(dockerfile.read_text(), LIVE, OLD_PAYLOAD))
    return root


class ManifestTests(unittest.TestCase):
    def test_strict_manifest(self):
        self.assertEqual(PAYLOAD, sync.validate(PAYLOAD))
        for payload in (PAYLOAD | {"tag": "v0.12.0-rc.1"}, PAYLOAD | {"tag": "v00.12.0"},
                        PAYLOAD | {"tag": "$(touch anything)"}, PAYLOAD | {"source_sha": "main"},
                        PAYLOAD | {"sha256": {}}, PAYLOAD | {"extra": "x"},
                        PAYLOAD | {"sha256": {k: "not-hash" for k in sync.TARGETS}}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                sync.validate(payload)

    def test_release_evidence_verified_for_all_four_targets(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for target in sync.TARGETS:
                (folder / f"lucash-{target}.tar.gz").write_bytes(target.encode())
            release = {"tag_name": PAYLOAD["tag"], "draft": False, "prerelease": False, "published_at": "now",
                       "assets": [{"name": f"lucash-{t}.tar.gz", "digest": f"sha256:{d}"}
                                  for t, d in PAYLOAD["sha256"].items()]}
            with patch.object(sync, "output", side_effect=[PAYLOAD["source_sha"], json.dumps(release)]), \
                    patch.object(sync, "run") as run:
                sync.verify_public(PAYLOAD, folder, folder)
                self.assertEqual(4, run.call_count)
                for c in run.call_args_list:
                    self.assertEqual(("gh", "attestation", "verify"), c.args[:3])
                    self.assertIn(PAYLOAD["source_sha"], c.args)
                    self.assertIn("--deny-self-hosted-runners", c.args)
            with patch.object(sync, "output", return_value="c" * 40), self.assertRaisesRegex(ValueError, "commit differs"):
                sync.verify_public(PAYLOAD, folder, folder)
            changed = next(iter(sync.TARGETS))
            (folder / f"lucash-{changed}.tar.gz").write_bytes(b"tampered")
            with patch.object(sync, "output", side_effect=[PAYLOAD["source_sha"], json.dumps(release)]), \
                    patch.object(sync, "run"), self.assertRaisesRegex(ValueError, "archive digest mismatch"):
                sync.verify_public(PAYLOAD, folder, folder)
            with patch.object(sync, "output", side_effect=[PAYLOAD["source_sha"], json.dumps(release | {"draft": True})]), \
                    patch.object(sync, "run") as run, self.assertRaisesRegex(ValueError, "published stable"):
                sync.verify_public(PAYLOAD, folder, folder)
            run.assert_not_called()

    def test_version_and_retry(self):
        self.assertEqual("v1.2.4", sync.next_patch(["v1.2.3", "v1.0.0", "v9.0.0-rc.1", "v1"]))
        with self.assertRaises(ValueError):
            sync.next_patch(["v1"])
        with tempfile.TemporaryDirectory() as temp:
            root = fixture_root(temp)
            self.assertIsNone(sync.current_state(root, PAYLOAD))
            self.assertIsNone(sync.current_state(root, OLD_PAYLOAD)["action_tag"])
            with self.assertRaisesRegex(ValueError, "downgrade"):
                sync.current_state(root, OLD_PAYLOAD | {"tag": "v0.10.0"})
            with self.assertRaisesRegex(ValueError, "incompatible"):
                sync.current_state(root, OLD_PAYLOAD | {"source_sha": "c" * 40})
            expected = {"action_tag": "v1.0.3", "upstream": OLD_PAYLOAD}
            (root / "distribution-release.json").write_text(json.dumps(expected))
            self.assertEqual(expected, sync.current_state(root, OLD_PAYLOAD))
            tampered = OLD_PAYLOAD | {"sha256": OLD_PAYLOAD["sha256"] | {"aarch64-apple-darwin": "a" * 64}}
            with self.assertRaisesRegex(ValueError, "state does not match"):
                sync.current_state(root, tampered)

    def test_generator_real_git_fixture_and_image_pins(self):
        with tempfile.TemporaryDirectory() as temp:
            root = fixture_root(temp)
            source = Path(temp) / "source"
            source.mkdir()
            subprocess.run(["git", "init", "-q", str(source)], check=True)
            metadata = {"inputs": {name: {"description": name, "default": "source"}
                                   for name in sync.generate.__globals__["INPUTS"]},
                        "outputs": {"binary": {"description": "binary"}},
                        "runs": {"using": "composite"}}
            (source / "lucash/github-action").mkdir(parents=True)
            (source / "lucash/github-action/action.yml").write_text(yaml.safe_dump(metadata))
            (source / "lucash/lsc").mkdir(parents=True)
            (source / "lucash/lsc/Cargo.toml").write_text('[package]\nversion = "0.12.0"\n')
            subprocess.run(["git", "-C", str(source), "add", "."], check=True)
            subprocess.run(["git", "-C", str(source), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture"], check=True)
            subprocess.run(["git", "-C", str(source), "-c", "tag.gpgSign=false", "tag", "v0.12.0"], check=True)
            sha = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
            payload = PAYLOAD | {"source_sha": sha}
            sync.update(root, source, payload, "v1.0.3")
            wrapper = yaml.safe_load((root / "action.yml").read_text())
            self.assertEqual("v0.12.0", wrapper["inputs"]["version"]["default"])
            self.assertTrue(wrapper["runs"]["steps"][0]["uses"].endswith(sha))
            self.assertEqual(("v0.12.0", sha, sync.image_pins(payload)["archives"]), load_pins(root))
            self.assertEqual({"action_tag": "v1.0.3", "upstream": payload}, sync.current_state(root, payload))
            self.assertEqual(set(sync.PIN_FILES), {p.name for p in root.iterdir()})
            self.assertIn("'lsc 0.12.0'", (root / "Dockerfile").read_text())
            with self.assertRaisesRegex(ValueError, "strictly newer"):
                sync.update(root, source, payload, "v1.0.4")


class OrchestrationTests(unittest.TestCase):
    @staticmethod
    def run_evidence(workflow, run_id, sha, branch):
        return {"id": run_id, "head_sha": sha, "head_branch": branch, "event": "workflow_dispatch",
                "status": "completed", "conclusion": "success", "html_url": "https://example.invalid/run", "run_attempt": 1,
                "path": f".github/workflows/{workflow}",
                "repository": {"full_name": orchestration.REPOSITORY},
                "head_repository": {"full_name": orchestration.REPOSITORY}}

    def test_newer_failed_run_not_masked_by_old_green_run(self):
        successful = self.run_evidence("ci.yml", 1, PAYLOAD["source_sha"], "candidate")
        failed = successful | {"id": 2, "conclusion": "failure"}
        retry = successful | {"id": 3, "status": "queued", "conclusion": None}
        with patch.object(orchestration, "workflow_runs", side_effect=[[failed, successful], [retry, failed, successful]]), \
                patch.object(orchestration, "run") as run:
            self.assertEqual(3, orchestration.trigger("ci.yml", "candidate", PAYLOAD["source_sha"]))
            run.assert_called_once()

    def test_missing_duplicate_wrong_head_or_incomplete_job_evidence_rejected(self):
        sha = PAYLOAD["source_sha"]
        job = {"run_id": 1, "head_sha": sha, "status": "completed", "name": "metadata", "conclusion": "success"}
        for jobs in ([job, job], [job | {"head_sha": "a" * 40}], [job | {"run_id": 2}],
                     [job | {"status": "queued"}]):
            with self.subTest(jobs=jobs), patch.object(orchestration, "output", return_value=json.dumps([{"jobs": jobs}])):
                with self.assertRaises(ValueError):
                    orchestration.jobs_for(1, sha)
        with patch.object(orchestration, "output", return_value=json.dumps([{"jobs": [job]}])):
            self.assertEqual({"metadata": "success"}, orchestration.jobs_for(1, sha))

    def test_main_exact_ci_evidence_gates_promotion_and_release(self):
        sha, branch, base, tag = "b" * 40, "automation/lucash-release-v0.12.0-base", "base", "v1.0.3"
        native = ["metadata", "binary-smoke (ubuntu-24.04)", "binary-smoke (ubuntu-24.04-arm)",
                  "binary-smoke (macos-26-intel)", "binary-smoke (macos-26)", "audit-ci-dispatch-gate"]
        images = ["build (ubuntu-24.04, amd64)", "build (ubuntu-24.04-arm, arm64)", "audit-image-dispatch-gate"]
        for fault in (None, "wrong_workflow", "skipped_job", "skipped_gate", "wrong_job_head",
                      "failed_run", "stale_base", "stale_branch", "existing_tag", "status_rejected",
                      "newer_failed", "newer_queued", "new_attempt", "race_after_reporting"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temp:
                root = fixture_root(temp)
                event = Path(temp) / "event.json"
                event.write_text(json.dumps({"inputs": {"manifest": json.dumps(PAYLOAD)}}))
                env = {"GITHUB_REPOSITORY": orchestration.REPOSITORY, "GITHUB_REF": "refs/heads/main",
                       "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_EVENT_PATH": str(event)}
                workflows = {1: "ci.yml", 2: "image.yml"}
                posted = []

                def latest(workflow, ref, head):
                    run_id = 1 if workflow == "ci.yml" else 2
                    result = self.run_evidence(workflow, run_id, head, ref)
                    if run_id == 2:
                        if fault == "newer_failed":
                            result |= {"id": 3, "conclusion": "failure"}
                        if fault == "newer_queued":
                            result |= {"id": 3, "status": "queued", "conclusion": None}
                        if fault == "new_attempt" or (fault == "race_after_reporting" and len(posted) == 2):
                            result |= {"run_attempt": 2}
                    return [result]

                def api(*args, **kwargs):
                    self.assertEqual(("gh", "api"), args[:2])
                    if args[2:4] == ("--method", "POST"):
                        self.assertEqual(f"repos/{orchestration.REPOSITORY}/statuses/{sha}", args[4])
                        context = next(x.removeprefix("context=") for x in args if x.startswith("context="))
                        state = next(x.removeprefix("state=") for x in args if x.startswith("state="))
                        run_id = 1 if context == "audit-ci-gate" else 2
                        self.assertIn(f"target_url=https://github.com/{orchestration.REPOSITORY}/actions/runs/{run_id}", args)
                        posted.append((context, state))
                        return json.dumps({"state": "failure" if fault == "status_rejected" else state, "context": context})
                    endpoint = args[2]
                    self.assertIn(orchestration.REPOSITORY, endpoint)
                    run_id = 1 if "/runs/1" in endpoint else 2
                    if "/jobs?" in endpoint:
                        jobs = [{"name": name, "run_id": run_id, "head_sha": sha,
                                 "status": "completed", "conclusion": "success"}
                                for name in (native if run_id == 1 else images)]
                        if run_id == 2 and fault == "skipped_job":
                            jobs[0]["conclusion"] = "skipped"
                        if run_id == 2 and fault == "skipped_gate":
                            jobs[-1]["conclusion"] = "skipped"
                        if run_id == 2 and fault == "wrong_job_head":
                            jobs[0]["head_sha"] = "a" * 40
                        return json.dumps([{"jobs": jobs}])
                    result = self.run_evidence(workflows[run_id], run_id, sha, branch)
                    if run_id == 2 and fault == "wrong_workflow":
                        result["path"] = ".github/workflows/untrusted.yml"
                    if run_id == 2 and fault == "failed_run":
                        result["conclusion"] = "failure"
                    return json.dumps(result)

                with patch.dict(os.environ, env), patch.object(orchestration, "ROOT", root), \
                        patch.object(orchestration, "verify_public"), patch.object(orchestration, "refresh", side_effect=[base, "stale" if fault == "stale_base" else base]), \
                        patch.object(orchestration, "remote_branch", return_value="a" * 40 if fault == "stale_branch" else sha), \
                        patch.object(orchestration, "git", return_value="existing" if fault == "existing_tag" else ""), \
                        patch.object(orchestration, "git_write"), patch.object(orchestration, "historical_state", return_value=None), \
                        patch.object(orchestration, "prepare_commit", return_value=(branch, sha, tag)), \
                        patch.object(orchestration, "trigger", side_effect=[1, 2]), patch.object(orchestration, "output", side_effect=api), \
                        patch.object(orchestration, "workflow_runs", side_effect=latest), \
                        patch.object(orchestration, "promote") as promote, patch.object(orchestration, "finish") as finish:
                    if fault:
                        with self.assertRaises((ValueError, RuntimeError)):
                            orchestration.main()
                        promote.assert_not_called()
                        finish.assert_not_called()
                        expected = []
                        if fault == "status_rejected":
                            expected = [("audit-ci-gate", "success"), ("audit-ci-gate", "failure")]
                        if fault == "race_after_reporting":
                            expected = [("audit-ci-gate", "success"), ("audit-image-gate", "success"),
                                        ("audit-ci-gate", "failure"), ("audit-image-gate", "failure")]
                        self.assertEqual(expected, posted)
                    else:
                        orchestration.main()
                        self.assertEqual([("audit-ci-gate", "success"), ("audit-image-gate", "success")], posted)
                        promote.assert_called_once_with(base, sha, tag)
                        finish.assert_called_once_with({"action_tag": tag, "upstream": PAYLOAD})

    def test_gate_jobs_fail_closed_and_dispatch_has_distinct_context(self):
        for workflow, job_name, results in (("ci.yml", "audit-ci-gate", ["METADATA", "BINARY_SMOKE"]),
                                            ("image.yml", "audit-image-gate", ["BUILD"])):
            definition = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
            job = definition["jobs"][job_name]
            self.assertIn(f"'{orchestration.DISPATCH_GATES[workflow]}'", job["name"])
            self.assertIn(f"'{job_name}'", job["name"])
            self.assertEqual("always()", job["if"])
            self.assertEqual({}, job["permissions"])
            for outcome in ("success", "failure", "cancelled", "skipped"):
                env = dict(os.environ) | {key: "success" for key in results}
                for failing in results:
                    with self.subTest(job=job_name, outcome=outcome, failing=failing):
                        result = subprocess.run(["bash", "-c", job["steps"][0]["run"]], env=env | {failing: outcome})
                        self.assertEqual(outcome == "success", result.returncode == 0)
        with patch.object(orchestration, "wait_green") as wait, patch.object(orchestration, "output") as api:
            for invalid_ids, ref in (({"ci.yml": 1}, "automation/lucash-release-1-base"),
                                     ({"ci.yml": 1, "image.yml": 2}, "v1.0.3")):
                with self.assertRaises(ValueError):
                    orchestration.report_candidate_gates(invalid_ids, "base", "b" * 40, ref, "v1.0.3")
            wait.assert_not_called()
            api.assert_not_called()

    def test_named_workflow_manifest_only(self):
        with tempfile.TemporaryDirectory() as temp:
            event = Path(temp) / "event.json"
            event.write_text(json.dumps({"inputs": {"manifest": json.dumps(PAYLOAD)}}))
            env = {"GITHUB_REPOSITORY": orchestration.REPOSITORY, "GITHUB_REF": "refs/heads/main",
                   "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_EVENT_PATH": str(event)}
            self.assertEqual(PAYLOAD, orchestration.event_payload(env))
            for override in ({"GITHUB_REF": "refs/heads/not-main"}, {"GITHUB_EVENT_NAME": "pull_request"},
                             {"GITHUB_REPOSITORY": "other/repo"}):
                with self.assertRaises(ValueError):
                    orchestration.event_payload(env | override)
            event.write_text(json.dumps({"inputs": {"manifest": json.dumps(PAYLOAD), "extra": "x"}}))
            with self.assertRaises(ValueError):
                orchestration.event_payload(env)

    def test_exact_head_ci_filter_and_retry(self):
        exact = self.run_evidence("ci.yml", 1, PAYLOAD["source_sha"], "candidate")
        wrong = [exact | {"head_sha": "a" * 40}, exact | {"head_branch": "main"}, exact | {"event": "push"},
                 exact | {"path": ".github/workflows/other.yml"},
                 exact | {"head_repository": {"full_name": "other/repo"}}]
        with patch.object(orchestration, "output", return_value=json.dumps({"workflow_runs": wrong + [exact]})):
            self.assertEqual([exact], orchestration.workflow_runs("ci.yml", "candidate", PAYLOAD["source_sha"]))
        with patch.object(orchestration, "workflow_runs", return_value=[exact]), patch.object(orchestration, "run") as run:
            self.assertEqual(1, orchestration.trigger("ci.yml", "candidate", PAYLOAD["source_sha"]))
            run.assert_not_called()
        with patch.object(orchestration, "workflow_runs", side_effect=[[], [exact]]), patch.object(orchestration, "run") as run:
            self.assertEqual(1, orchestration.trigger("ci.yml", "candidate", PAYLOAD["source_sha"]))
            run.assert_called_once_with("gh", "workflow", "run", "ci.yml", "--repo", orchestration.REPOSITORY, "--ref", "candidate")

    def test_failed_or_wrong_head_never_promoted(self):
        result = self.run_evidence("ci.yml", 1, PAYLOAD["source_sha"], "candidate") | {"conclusion": "failure"}
        with patch.object(orchestration, "output", return_value=json.dumps(result)), self.assertRaises(RuntimeError):
            orchestration.wait_green({"ci.yml": 1}, PAYLOAD["source_sha"], "candidate")
        with patch.object(orchestration, "output", return_value=json.dumps(result | {"head_sha": "a" * 40})), self.assertRaises(ValueError):
            orchestration.wait_green({"ci.yml": 1}, PAYLOAD["source_sha"], "candidate")
        with patch.object(orchestration, "refresh", return_value="different"), patch.object(orchestration, "git_write") as push, self.assertRaises(RuntimeError):
            orchestration.promote("base", "head", "v1.0.3")
        push.assert_not_called()
        with patch.object(orchestration, "refresh", return_value="base"), patch.object(orchestration, "git", return_value="existing tag"), \
                patch.object(orchestration, "git_write") as push, self.assertRaises(ValueError):
            orchestration.promote("base", "head", "v1.0.3")
        push.assert_not_called()
        with patch.object(orchestration, "refresh", side_effect=["base", "head"]), patch.object(orchestration, "git", side_effect=["", "head"]), \
                patch.object(orchestration, "git_write") as push:
            orchestration.promote("base", "head", "v1.0.3")
        push.assert_called_once_with("push", "--atomic", "origin", "head:refs/heads/main", "head:refs/tags/v1.0.3")

    def test_image_publish_must_run(self):
        with patch.object(orchestration, "trigger", return_value=5), patch.object(orchestration, "wait_green"), \
                patch.object(orchestration, "published_job", return_value=False), \
                self.assertRaisesRegex(ValueError, "publish job"):
            orchestration.ensure_image("v1.0.3", "head")

    def test_exact_public_image_digest_attestation_and_artifact(self):
        tag, commit = "v1.0.3", "b" * 40
        digest = "sha256:" + "c" * 64
        jobs = [{"jobs": [{"name": "publish", "conclusion": "success"}]}]
        index = {"manifests": [{"platform": {"os": "linux", "architecture": arch}} for arch in ("amd64", "arm64")]}
        def call(*args):
            if args[:3] == ("gh", "run", "download"):
                destination = Path(args[args.index("--dir") + 1])
                (destination / "image-release.json").write_text(json.dumps({"tag": tag, "source_sha": commit, "digest": digest}))
        with patch.object(orchestration, "trigger", return_value=5), patch.object(orchestration, "wait_green"), \
                patch.object(orchestration, "published_job", return_value=True), \
                patch.object(orchestration, "output", side_effect=list(map(json.dumps, [digest, index]))), \
                patch.object(orchestration, "run", side_effect=call) as commands:
            self.assertEqual(digest, orchestration.ensure_image(tag, commit))
        self.assertEqual(("gh", "attestation", "verify"), commands.call_args_list[-1].args[:3])
        self.assertIn(commit, commands.call_args_list[-1].args)
        self.assertIn("refs/tags/v1.0.3", commands.call_args_list[-1].args)
        with patch.object(orchestration, "trigger", return_value=5), patch.object(orchestration, "wait_green"), \
                patch.object(orchestration, "published_job", return_value=True), \
                patch.object(orchestration, "output", side_effect=list(map(json.dumps, [digest, {"manifests": index["manifests"][:1]}]))), \
                patch.object(orchestration, "run") as commands, self.assertRaisesRegex(ValueError, "both tested"):
            orchestration.ensure_image(tag, commit)
        commands.assert_not_called()

    def test_real_local_atomic_lifecycle_and_idempotent_staging(self):
        # This 'remote' is an isolated local bare test repository. No network,
        # account, user checkout or external service is mutated.
        with tempfile.TemporaryDirectory() as temp:
            root = fixture_root(temp)
            remote = Path(temp) / "remote.git"
            source = Path(temp) / "source"
            source.mkdir()
            def git(repo, *args):
                return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
            def initialize(repo):
                git(repo, "init", "-q", "-b", "main")
                git(repo, "config", "user.name", "Fixture")
                git(repo, "config", "user.email", "fixture@example.invalid")
                git(repo, "config", "commit.gpgsign", "false")
                git(repo, "config", "tag.gpgsign", "false")
            initialize(root)
            initialize(source)
            git(root, "add", ".")
            git(root, "commit", "-qm", "Base")
            git(root, "tag", "v1.0.2")
            subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "main", "--tags")
            (source / "lucash/github-action").mkdir(parents=True)
            (source / "lucash/lsc").mkdir(parents=True)
            metadata = {"inputs": {name: {"description": name, "default": "source"} for name in sync.generate.__globals__["INPUTS"]},
                        "outputs": {"binary": {"description": "binary"}}, "runs": {"using": "composite"}}
            (source / "lucash/github-action/action.yml").write_text(yaml.safe_dump(metadata))
            (source / "lucash/lsc/Cargo.toml").write_text('[package]\nversion = "0.12.0"\n')
            git(source, "add", ".")
            git(source, "commit", "-qm", "Source")
            git(source, "tag", "v0.12.0")
            payload = PAYLOAD | {"source_sha": git(source, "rev-parse", "HEAD")}
            def fetch(manifest, destination):
                self.assertEqual(payload, manifest)
                shutil.copytree(source, destination)
            with patch.object(orchestration, "ROOT", root), patch.object(orchestration, "fetch_source", side_effect=fetch):
                base = orchestration.refresh()
                git(root, "switch", "--detach", base)
                work = Path(temp) / "stage"
                work.mkdir()
                branch, commit, tag = orchestration.prepare_commit(payload, base, work)
                self.assertEqual("v1.0.3", tag)
                self.assertEqual(base, git(remote, "rev-parse", "refs/heads/main"))
                self.assertEqual(commit, git(remote, "rev-parse", f"refs/heads/{branch}"))
                retry = Path(temp) / "retry"
                retry.mkdir()
                git(root, "switch", "--detach", base)
                self.assertEqual((branch, commit, tag), orchestration.prepare_commit(payload, base, retry))
                orchestration.promote(base, commit, tag)
                self.assertEqual(commit, git(remote, "rev-parse", "refs/heads/main"))
                self.assertEqual(commit, git(remote, "rev-parse", f"refs/tags/{tag}"))
                self.assertEqual(commit, orchestration.tag_commit(tag, {"action_tag": tag, "upstream": payload}))
                self.assertEqual({"action_tag": tag, "upstream": payload}, orchestration.historical_state(payload))
                self.assertIsNone(orchestration.historical_state(payload | {"source_sha": "a" * 40}))

    def test_tag_retry_rejects_green_but_skipped_publish(self):
        stale = {"id": 1, "status": "completed", "conclusion": "success"}
        new = {"id": 2, "status": "queued", "conclusion": None}
        with patch.object(orchestration, "workflow_runs", side_effect=[[stale], [new, stale]]), \
                patch.object(orchestration, "published_job", return_value=False), patch.object(orchestration, "run") as run:
            self.assertEqual(2, orchestration.trigger("image.yml", "v1.0.3", "head", require_publish=True))
        run.assert_called_once_with("gh", "workflow", "run", "image.yml", "--repo", orchestration.REPOSITORY, "--ref", "v1.0.3")

    def test_public_marketplace_page_release_identity(self):
        listing = {"payload": {"repository": {"owner": "lucash-org", "name": "lucash-audit-action"},
                               "releaseData": {"releases": [{"tagName": "v1.0.3", "isPrerelease": False}]}}}
        def html(value):
            return '<script type="application/json" data-target="react-app.embeddedData">' + json.dumps(value) + '</script> content v9.9.9'
        self.assertTrue(orchestration.parse_marketplace(html(listing), "v1.0.3"))
        self.assertFalse(orchestration.parse_marketplace(html(listing), "v9.9.9"))
        self.assertIsNone(orchestration.parse_marketplace("No release data", "v1.0.3"))
        listing["payload"]["repository"]["owner"] = "other"
        self.assertIsNone(orchestration.parse_marketplace(html(listing), "v1.0.3"))

    def test_green_run_requires_every_observed_native_and_image_job(self):
        native = {"metadata": "success", "binary-smoke (ubuntu-24.04)": "success",
                  "binary-smoke (ubuntu-24.04-arm)": "success", "binary-smoke (macos-26-intel)": "success",
                  "binary-smoke (macos-26)": "success", "audit-ci-dispatch-gate": "success"}
        images = {"build (ubuntu-24.04, amd64)": "success", "build (ubuntu-24.04-arm, arm64)": "success",
                  "audit-image-dispatch-gate": "success", "publish": "skipped"}
        for name, jobs in (("ci.yml", native), ("image.yml", images)):
            with patch.object(orchestration, "jobs_for", return_value=jobs):
                orchestration.require_test_jobs(name, 1)
            with patch.object(orchestration, "jobs_for", return_value=jobs | {next(iter(jobs)): "skipped"}), self.assertRaisesRegex(ValueError, "every required"):
                orchestration.require_test_jobs(name, 1)

    def test_main_can_complete_older_state_after_manual_pin_advance(self):
        with tempfile.TemporaryDirectory() as temp:
            root = fixture_root(temp)
            prior = {"action_tag": "v1.0.3", "upstream": PAYLOAD}
            manual_payload = PAYLOAD | {"tag": "v0.13.0", "source_sha": "c" * 40}
            manually_updated = CURRENT | {"checker_version": manual_payload["tag"], "upstream_commit": manual_payload["source_sha"]}
            (root / "upstream-lock.json").write_text(json.dumps(manually_updated))
            (root / "image-lock.json").write_text(json.dumps(sync.image_pins(manual_payload)))
            (root / "distribution-release.json").write_text(json.dumps(prior))
            self.assertIsNone(sync.current_state(root, manual_payload)["action_tag"])
            upcoming = PAYLOAD | {"tag": "v0.14.0", "source_sha": "d" * 40}
            with patch.object(orchestration, "ROOT", root), patch.object(orchestration, "event_payload", return_value=upcoming), \
                    patch.object(orchestration, "verify_public"), patch.object(orchestration, "refresh", return_value="base"), \
                    patch.object(orchestration, "git_write"), patch.object(orchestration, "historical_state", side_effect=[None, prior]), \
                    patch.object(orchestration, "finish") as finish, \
                    patch.object(orchestration, "prepare_commit", return_value=("branch", "head", "v1.0.5")), \
                    patch.object(orchestration, "trigger", return_value=1), patch.object(orchestration, "report_candidate_gates"), \
                    patch.object(orchestration, "promote") as promote:
                orchestration.main()
            self.assertEqual([prior, {"action_tag": "v1.0.5", "upstream": upcoming}], [c.args[0] for c in finish.call_args_list])
            promote.assert_called_once_with("base", "head", "v1.0.5")

    def test_historical_release_never_relabels_latest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = fixture_root(temp)
            state = {"action_tag": "v1.0.3", "upstream": OLD_PAYLOAD}
            with patch.object(orchestration, "ROOT", root), patch.object(orchestration, "tag_commit", return_value="head"), \
                    patch.object(orchestration, "ensure_image", return_value="sha256:" + "a" * 64), \
                    patch.object(orchestration, "git", return_value="v1.0.4\nv1.0.3"), patch.object(orchestration, "release") as release:
                orchestration.finish(state)
            self.assertFalse(release.call_args.kwargs["latest"])

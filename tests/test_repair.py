"""Exercise upstream adaptation with disposable Git repositories and mocked GitHub."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import repair
import audit
from pr import latest_jobs, download_review_evidence, accepted, accepted_run, audit_reference, proposal_diff, merged_master_pin, proposal_version, recipe_identity, refresh_head, reviewed_delivery, linear_commits, commit_message, series_hash

REPOSITORY = "example/ffmpeg"
PIN = {"version": "9.2-dev-1", "ref": "a" * 40, "sha512": "b" * 128}
MASTER_SOURCE = {"repository": "ffmpeg/ffmpeg", "ref": PIN["ref"], "sha512": PIN["sha512"]}
STABLE_SOURCE = {"repository": "ffmpeg/ffmpeg", "ref": "n9.1.1", "sha512": "c" * 128}
REPORT = "## Root cause\nFixture diagnostic\n\n## Changes\nFixture patch\n\n## Validation\nFixture build"


def init_repo(repo):
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    return git


def recipes(repo, git):
    (repo / "ffmpeg").mkdir()
    (repo / "ffmpeg/base.yaml").write_text("build:\n  base_options: --enable-pic\n  debug:\n    options: --disable-optimizations\nfeatures:\n  codec:\n    depends: [zlib]\n    flag: --enable-codec\n")
    (repo / "ffmpeg/9.1.yaml").write_text("extends: base\npatches: []\n")
    (repo / "ffmpeg/master.yaml").write_text(
        'extends: base\nsource:\n  repo: ffmpeg/ffmpeg\n  ref: "${FFMPEG_REF}"\n  head_ref: master\npatches: []\n')
    (repo / "patches/9.x").mkdir(parents=True)
    (repo / "patches/9.x/existing.patch").write_text("existing patch fixture")
    (repo / "README.md").write_text("base\n")
    (repo / "scripts/cmake").mkdir(parents=True)
    (repo / "scripts/cmake/usage.in").write_text("fixture")
    (repo / "scripts/cmake/ffmpeg-portfile.cmake").write_text("# fixture")
    root = Path(__file__).resolve().parents[1]
    shutil.copytree(root / "triplets", repo / "triplets")
    (repo / ".github").mkdir()
    shutil.copyfile(root / ".github/ci.env", repo / ".github/ci.env")
    (repo / "vcpkg-configuration.json").write_text("{}")
    git("add", ".")
    git("commit", "-qm", "base")
    return git("rev-parse", "HEAD")


def stable_recipe(repo):
    path = repo / "ffmpeg/9.1.1.yaml"
    path.write_text('extends: "9.1"\npatches: []\nsource:\n  repo: ffmpeg/ffmpeg\n'
                    '  ref: "n${VERSION}"\n  sha512: ' + STABLE_SOURCE["sha512"] + "\n")
    return path


def proposal(pr_head, main, version="9.1.1"):
    branch = "auto/repair-101" if version == "master" else f"auto/ffmpeg-{version}"
    return {"number": 7, "state": "open", "draft": False, "user": {"login": "ffmpeg-dev[bot]"},
            "base": {"ref": "main", "sha": main},
            "head": {"repo": {"full_name": REPOSITORY}, "sha": pr_head, "ref": branch},
            "labels": [{"name": "version:" + version}],
            "body": "Original report" + ("\n\nMaster-Pin: " + json.dumps(PIN) if version == "master" else "")}


def export_bundle(repo, git, candidate, base, main, *, title="fix: fixture correction", split=False):
    git("reset", "--mixed", main)
    parent = main
    if split:
        git("add", "--", "patches")
        parent = git("commit-tree", git("write-tree"), "-p", main, "-m", "fix: prepare source patches")
    git("add", ".")
    head = git("commit-tree", git("write-tree"), "-p", parent, "-m", title,
               "-m", "Original agent commit body.")
    git("update-ref", "refs/heads/repair-candidate", head)
    git("bundle", "create", str(candidate / "repair.bundle"), "refs/heads/repair-candidate", "^" + main)
    git("reset", "--hard", base)
    return head


def audit_report():
    return "## Independent Audit\n\n" + "\n".join("- [x] " + item for item in audit.required_checks()) + "\n\nDecision: PASS\n"


class RepairTests(unittest.TestCase):
    def test_audit_requires_every_check_and_explicit_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.md"
            valid = audit_report()
            path.write_text(valid, encoding="utf-8")
            self.assertEqual(audit.approved_audit(path), valid.strip())
            for invalid in (valid.replace("Decision: PASS", "Decision: FAIL"),
                            valid.replace("- [x]", "- [ ]", 1),
                            valid.replace("- [x] " + audit.required_checks()[0], ""),
                            valid + "Unexpected conclusion", "Decision: FAIL\n" + valid, ""):
                path.write_text(invalid, encoding="utf-8")
                with self.assertRaises(ValueError):
                    audit.approved_audit(path)

    def test_repair_workflow_checkouts_include_main_ancestry(self):
        import yaml
        workflow = yaml.safe_load((Path(__file__).resolve().parents[1] /
                                   ".github/workflows/auto-heal.yml").read_text(encoding="utf-8"))
        for stage in ("repair", "audit", "deliver"):
            checkout = next(step["with"] for step in workflow["jobs"][stage]["steps"]
                            if step.get("uses", "").startswith("actions/checkout@"))
            self.assertEqual(checkout["fetch-depth"], 0, stage)
        export = next(step for step in workflow["jobs"]["repair"]["steps"] if step.get("id") == "candidate")
        self.assertEqual(export["env"]["MAIN"], "${{ needs.collect.outputs.main }}")
        self.assertIn('git bundle create', export["run"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            git = init_repo(repo)
            main = recipes(repo, git)
            stable_recipe(repo)
            git("add", ".")
            git("commit", "-qm", "feat(ffmpeg): add 9.1.1 build spec")
            head = git("rev-parse", "HEAD")
            runner = root / "runner"
            runner_git = init_repo(runner)
            runner_git("remote", "add", "origin", repo.as_uri())
            runner_git("fetch", "--depth", "1", "origin", head)
            runner_git("checkout", "--detach", "FETCH_HEAD")
            self.assertNotEqual(subprocess.run(["git", "diff", main, head], cwd=runner,
                                               capture_output=True).returncode, 0)
            runner_git("fetch", "--unshallow", "origin")
            self.assertEqual(runner_git("diff", "--name-status", main, head), "A\tffmpeg/9.1.1.yaml")

    def test_bundle_imports_final_commits_into_an_independent_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, runner, candidate = [root / name for name in ("repo", "runner", "candidate")]
            git = init_repo(repo)
            main = recipes(repo, git)
            spec = stable_recipe(repo)
            git("add", ".")
            git("commit", "-qm", "feat(ffmpeg): add 9.1.1 build spec")
            base = git("rev-parse", "HEAD")
            # Audit runner starts with only the trusted failed checkout.
            subprocess.run(["git", "clone", "--no-local", str(repo), str(runner)], check=True,
                           capture_output=True)
            (repo / "patches/9.x/fix.patch").write_text("new patch")
            spec.write_text(spec.read_text().replace("patches: []", "patches: [9.x/fix.patch]"))
            candidate.mkdir()
            head = export_bundle(repo, git, candidate, base, main, split=True)
            (candidate / "report.md").write_text("# fix(9.1.1): fixture repair\n\n" + REPORT)
            info = {"base": base, "main": main, "version": "9.1.1", "proposal": {"head": base},
                    "source": STABLE_SOURCE, "pin": None, "incidents": [{"kind": "patch"}]}
            previous = Path.cwd()
            os.chdir(runner)
            try:
                with patch.object(repair, "ROOT", runner):
                    self.assertNotEqual(subprocess.run(["git", "cat-file", "-e", head],
                                                      capture_output=True).returncode, 0)
                    self.assertEqual(repair.check_candidate(info, candidate), head)
                    self.assertEqual(len(linear_commits(main, head)), 2)
                    self.assertEqual(repair.git("rev-parse", "HEAD"), base)
                    self.assertEqual(repair.git("status", "--porcelain"), "")
                    self.assertFalse((runner / "patches/9.x/fix.patch").exists())
            finally:
                os.chdir(previous)

    def test_publish_validated_multi_commit_rebase(self):
        import generate
        import release
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            git = init_repo(repo)
            main = recipes(repo, git)
            git("switch", "-c", "candidate")
            stable_recipe(repo)
            git("add", ".")
            git("commit", "-qm", "feat(ffmpeg): add 9.1.1 build spec")
            spec = repo / "ffmpeg/9.1.1.yaml"
            spec.write_text(spec.read_text().replace("patches: []", "patches: [9.x/fix.patch]"))
            (repo / "patches/9.x/fix.patch").write_text("fixture patch")
            git("add", ".")
            git("commit", "-qm", "fix(9.1.1): adapt source", "-m", "Repair-Audit: 102")
            head = git("rev-parse", "HEAD")
            tree = git("rev-parse", "HEAD^{tree}")
            receipt = {"run": "101", "pr": 7, "head": head, "base": main,
                       "commit": head, "tree": tree, "date": "2026-12-07",
                       "plan": {"version": "9.1.1", "pin": None, "source": STABLE_SOURCE}}
            event = {"workflow_run": {"id": 101, "run_attempt": 1, "name": "Validate",
                       "event": "pull_request", "conclusion": "success",
                       "head_repository": {"full_name": REPOSITORY}, "pull_requests": [
                           {"number": 7, "head": {"sha": head}, "base": {"sha": main}}]}}
            previous = Path.cwd()
            os.chdir(repo)
            try:
                commits = linear_commits(main, head)
                git("switch", "--detach", main)
                with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}):
                    git("cherry-pick", *commits)
                merged = git("rev-parse", "HEAD")
                self.assertNotEqual(merged, head)
                self.assertEqual(series_hash(main, merged), series_hash(main, head))
                git("update-ref", "refs/remotes/origin/main", merged)
                real_recipe = generate.recipe
                with patch.dict(os.environ, {"GITHUB_REPOSITORY": REPOSITORY}), \
                     patch.object(generate, "recipe", side_effect=lambda v, directory=repo / "ffmpeg": real_recipe(v, directory)), \
                     patch.object(release, "publish") as publish:
                    release.publish_validated(receipt, root, root, root, event)
                    self.assertEqual(publish.call_args.kwargs["commit"], merged)
                    git("commit", "--amend", "-qm", "changed message after review")
                    self.assertEqual(git("rev-parse", "HEAD^{tree}"), tree)
                    with self.assertRaisesRegex(ValueError, "Merged checkout differs"):
                        release.publish_validated(receipt, root, root, root, event)
                    publish.assert_called_once()
            finally:
                os.chdir(previous)

    def test_main_collection_only_repairs_master_and_collects_all_eligible_targets(self):
        main = "d" * 40
        run = {"id": 100, "run_attempt": 2, "name": "Build All", "conclusion": "failure",
               "head_branch": "main", "head_sha": main, "head_repository": {"full_name": REPOSITORY}}
        slots = ["x64-windows-shared-lgpl", "arm64-windows-static-gpl", "x86-windows-shared-gpl",
                 "arm-windows-shared-lgpl"]
        jobs = [{"id": i, "name": f"build / build-{version} / build-{slot}", "conclusion": "failure",
                 "run_attempt": 1 if i == 1 else 2,
                 "steps": [{"name": "Build FFmpeg", "conclusion": "failure"},
                           {"name": "Upload build failures", "conclusion": "success"}]}
                for i, (version, slot) in enumerate(zip(("master", "master", "master", "9.1"), slots), 1)]
        jobs.append({"id": 5, "name": "build / build-master / build-arm-windows-static-gpl",
                     "run_attempt": 2, "conclusion": "failure",
                     "steps": [{"name": "Test and package SDK", "conclusion": "failure"}]})
        jobs += [
            {**jobs[1], "id": 6, "run_attempt": 1},
            {**jobs[4], "id": 7, "run_attempt": 1, "steps": [{"name": "Build FFmpeg", "conclusion": "failure"},
                           {"name": "Upload build failures", "conclusion": "success"}]},
            {"id": 8, "name": "build / build-master / build-arm-windows-shared-gpl", "run_attempt": 1,
             "conclusion": "failure", "steps": [{"name": "Build FFmpeg", "conclusion": "failure"},
                           {"name": "Upload build failures", "conclusion": "success"}]},
            {"id": 9, "name": "build / build-master / build-arm-windows-shared-gpl", "run_attempt": 2,
             "conclusion": "success", "steps": [{"name": "Build FFmpeg", "conclusion": "success"}]},
        ]
        logs = []
        def response(args, **kwargs):
            if "--paginate" in args:
                self.assertTrue(args[-1].endswith("/jobs?filter=all&per_page=100"))
                return json.dumps([{"jobs": jobs[:5]}, {"jobs": jobs[5:]}])
            if args[:3] == ["gh", "api", "--allow-escape-sequences"] and args[3].endswith("/logs"):
                job = int(args[3].split("/")[-2])
                self.assertEqual(args, ["gh", "api", "--allow-escape-sequences", f"repos/{REPOSITORY}/actions/jobs/{job}/logs"])
                self.assertEqual(kwargs["encoding"], "utf-8-sig")
                logs.append(job)
                return "\x1b[31merror: building " + ("zlib" if job == 3 else "ffmpeg") + ":x64-windows failed with: BUILD_FAILED\x1b[0m\n"
            raise AssertionError(args)
        def download(args, **kwargs):
            folder = Path(args[args.index("--dir") + 1])
            slot = folder.name
            (folder / "target.json").write_text(json.dumps({"slot": slot, "triplet": slot.split("-")[0] + "-windows"}))
            (folder / "source.json").write_text(json.dumps(MASTER_SOURCE))
            (folder / "pin.json").write_text(json.dumps(PIN))
            (folder / "build.log").write_text("compiler diagnostic fixture")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"GITHUB_REPOSITORY": REPOSITORY}), \
             patch.object(repair, "git", return_value=main), patch.object(repair, "api", return_value=run), \
             patch.object(repair.subprocess, "check_output", side_effect=response), \
             patch.object(repair.subprocess, "run", side_effect=download) as fetch, \
             patch.object(repair, "existing_master_proposal", return_value=None) as pending:
            result = repair.collect(Path(tmp), 100)
            self.assertEqual(result["version"], "master")
            self.assertEqual(result["pin"], PIN)
            self.assertEqual(result["source"], MASTER_SOURCE)
            self.assertEqual([i["slot"] for i in result["incidents"]], slots[:2])
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual([call.args[0][call.args[0].index("--name") + 1] for call in fetch.call_args_list],
                             [f"build-logs-master-{slots[0]}-1", f"build-logs-master-{slots[1]}-2"])
            self.assertEqual(logs, [1, 2, 3])
            self.assertEqual(result["base"], main)
            self.assertEqual(result, json.loads((Path(tmp) / "context.json").read_text()))
            for incident in result["incidents"]:
                log = (Path(tmp) / incident["folder"] / "job.log").read_text()
                self.assertNotIn("\x1b", log)
                self.assertIn("building ffmpeg", log)
            pending.return_value = {"number": 7}
            self.assertEqual(repair.collect(Path(tmp) / "duplicate", 100)["incidents"], [])
            pending.assert_called_with(REPOSITORY, PIN)

    def test_renewed_review_collects_successful_build_evidence_across_attempts(self):
        slots = ["x64-windows-shared-lgpl", "arm64-windows-static-gpl"]
        targets = [{"slot": slot, "recipe_hash": "recipe-" + slot} for slot in slots]
        plan = {"version": "master", "source": MASTER_SOURCE, "targets": targets}
        jobs = [
            {"name": f"build / build-master / build-{slots[0]}", "id": 10, "run_attempt": 1, "conclusion": "success"},
            {"name": f"build / build-master / build-{slots[1]}", "id": 20, "run_attempt": 1, "conclusion": "failure"},
            {"name": f"build / build-master / build-{slots[1]}", "id": 21, "run_attempt": 2, "conclusion": "success"},
        ]
        with patch.object(subprocess, "check_output", return_value=json.dumps([{"jobs": jobs[:2]}, {"jobs": jobs[2:]}])) as query:
            effective = latest_jobs(REPOSITORY, 100)
            self.assertEqual([j["id"] for j in effective], [10, 21])
            self.assertTrue(query.call_args.args[0][-1].endswith("/jobs?filter=all&per_page=100"))
        logs = []
        def command(args, **kwargs):
            if args[:3] == ["gh", "run", "download"]:
                name = args[args.index("--name") + 1]
                self.assertNotIn("--pattern", args)
                target = next(t for t in targets if name == "master-" + t["slot"])
                folder = Path(args[args.index("--dir") + 1])
                self.assertEqual(folder.name, name)
                folder = folder / "audit"
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "target.json").write_text(json.dumps(target))
                (folder / "source.json").write_text(json.dumps(MASTER_SOURCE))
                (folder / "sbom.spdx.json").write_text("{}")
            else:
                job_id = int(args[-1].split("/")[-2])
                logs.append(job_id)
                kwargs["stdout"].write(f"Build {job_id} succeeded\n".encode())
        with tempfile.TemporaryDirectory() as tmp, patch.object(subprocess, "run", side_effect=command):
            root = Path(tmp)
            download_review_evidence(REPOSITORY, 100, plan, effective, root)
            self.assertEqual(logs, [10, 21])
            content = (root / "build.log").read_text()
            self.assertIn("(job 10)", content)
            self.assertIn("(job 21)", content)
            self.assertNotIn("job 20", content)
            with patch.dict(effective[0], {"name": "unrelated / " + effective[0]["name"]}):
                with self.assertRaises(KeyError):
                    download_review_evidence(REPOSITORY, 100, plan, effective, root)
            with patch.dict(plan, {"source": STABLE_SOURCE}):
                with self.assertRaisesRegex(ValueError, "License evidence differs"):
                    download_review_evidence(REPOSITORY, 100, plan, effective, root)

    def test_patch_failure_collection_preserves_one_version_level_incident(self):
        main = "d" * 40
        run = {"id": 100, "run_attempt": 2, "name": "Check Patches", "conclusion": "failure",
               "head_branch": "main", "head_sha": main, "head_repository": {"full_name": REPOSITORY}}
        job = {"id": 1, "name": "check", "run_attempt": 1, "conclusion": "failure", "steps": [
            {"name": "Check Patches", "conclusion": "failure"},
            {"name": "Upload patch failures", "conclusion": "success"}]}
        failure_version = "master"
        def download(args, **kwargs):
            self.assertEqual(args[:8], ["gh", "run", "download", "100", "--repo", REPOSITORY,
                                      "--name", "patch-failures-1"])
            folder = Path(args[args.index("--dir") + 1]) / failure_version
            folder.mkdir()
            (folder / "failure.json").write_text(json.dumps({"version": failure_version, "patch": "001-test.patch"}))
            (folder / "patch.log").write_text("error: patch does not apply")
            (folder / "source.json").write_text(json.dumps(MASTER_SOURCE))
            (folder / "pin.json").write_text(json.dumps(PIN))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"GITHUB_REPOSITORY": REPOSITORY}), \
             patch.object(repair, "git", return_value=main), patch.object(repair, "api", return_value=run), \
             patch.object(repair.subprocess, "check_output", side_effect=lambda *a, **k: json.dumps([{"jobs": [job]}])), \
             patch.object(repair.subprocess, "run", side_effect=download) as fetch, \
             patch.object(repair, "existing_master_proposal", return_value=None):
            root = Path(tmp)
            context = repair.collect(root / "master", 100)
            self.assertEqual(context["incidents"], [{"kind": "patch", "job": 1, "folder": "patch", "patch": "001-test.patch"}])
            self.assertEqual(context["pin"], PIN)
            self.assertEqual(context["source"], MASTER_SOURCE)
            self.assertTrue((root / "master/patch/patch.log").is_file())
            failure_version = "9.1"
            self.assertEqual(repair.collect(root / "stable", 100)["incidents"], [])
            job["steps"][1]["conclusion"] = "skipped"
            self.assertEqual(repair.collect(root / "infrastructure", 100)["incidents"], [])
            self.assertEqual(fetch.call_count, 2)
            job["steps"][1]["conclusion"] = "success"
            run.update(name="Build Release", event="workflow_dispatch", display_title="Dry Run: Build Release",
                       head_branch="ci", head_sha="e" * 40)
            with patch.object(repair, "existing_master_proposal") as pending:
                dry = repair.collect(root / "automatic-test", 100)
                self.assertTrue(dry["dry_run"])
                self.assertEqual(dry["version"], "9.1")
                self.assertEqual(dry["base"], main)
                self.assertIsNone(dry["proposal"])
                self.assertEqual(len(dry["incidents"]), 1)
                pending.assert_not_called()
            run["display_title"] = "Build Release"
            self.assertEqual(repair.collect(root / "non-main", 100)["incidents"], [])
            manual = repair.collect(root / "manual-test", 100, dry_run=True)
            self.assertTrue(manual["dry_run"])
            self.assertEqual(manual["version"], "9.1")
            run["head_repository"] = {"full_name": "other/repo"}
            with self.assertRaisesRegex(ValueError, "failed build in this repository"):
                repair.collect(root / "foreign", 100, dry_run=True)

    def test_only_native_build_failure_is_eligible(self):
        job = {"name": "build / build-9.1 / build-x64-windows-shared-lgpl",
               "conclusion": "failure", "steps": [{"name": "Build FFmpeg", "conclusion": "failure"},
                           {"name": "Upload build failures", "conclusion": "success"}]}
        self.assertEqual([(v, s) for _, v, s in repair.failed_jobs([job])],
                         [("9.1", "x64-windows-shared-lgpl")])
        job["steps"][0]["name"] = "Test and package SDK"
        self.assertEqual(list(repair.failed_jobs([job])), [])

    def test_stable_pr_collection_requires_a_new_recipe_and_current_bot_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            git = init_repo(repo)
            main = recipes(repo, git)
            git("switch", "-c", "auto/ffmpeg-9.1.1")
            stable_recipe(repo)
            git("add", ".")
            git("commit", "-qm", "new version")
            head = git("rev-parse", "HEAD")
            pr = proposal(head, main)
            run = {"id": 101, "run_attempt": 1, "name": "Validate", "event": "pull_request",
                   "conclusion": "failure", "head_branch": "auto/ffmpeg-9.1.1",
                   "head_sha": head, "head_repository": {"full_name": REPOSITORY},
                   "pull_requests": [{"number": 7, "head": {"sha": head}, "base": {"sha": main}}]}
            git("switch", "--detach", main)
            original_cwd = Path.cwd()
            os.chdir(repo)
            try:
                def fetch(*args):
                    if args[0] == "fetch":
                        return ""
                    if args == ("rev-parse", "FETCH_HEAD"):
                        return head
                    return git(*args)
                with patch.object(repair, "git", side_effect=fetch), patch.object(repair, "api", return_value=pr):
                    self.assertEqual(repair.proposal_context(run, REPOSITORY, main)["version"], "9.1.1")
                    slot = "x64-windows-shared-lgpl"
                    jobs = [{"id": 1, "run_attempt": 1, "name": f"build / build-9.1.1 / build-{slot}",
                             "conclusion": "failure", "steps": [{"name": "Build FFmpeg", "conclusion": "failure"},
                           {"name": "Upload build failures", "conclusion": "success"}]}]
                    real_output, real_run = subprocess.check_output, subprocess.run

                    def output(args, **kwargs):
                        if args[0] != "gh":
                            return real_output(args, **kwargs)
                        if "--paginate" in args:
                            return json.dumps([{"jobs": jobs}])
                        self.assertEqual(args, ["gh", "api", "--allow-escape-sequences", f"repos/{REPOSITORY}/actions/jobs/1/logs"])
                        return "error: building ffmpeg:x64-windows failed with: BUILD_FAILED\n"

                    def download(args, **kwargs):
                        if args[0] != "gh":
                            return real_run(args, **kwargs)
                        folder = Path(args[args.index("--dir") + 1])
                        (folder / "target.json").write_text(json.dumps({"slot": slot, "triplet": "x64-windows"}))
                        (folder / "source.json").write_text(json.dumps(STABLE_SOURCE))
                        return subprocess.CompletedProcess(args, 0)

                    with patch.object(repair, "ROOT", repo), patch.dict(os.environ, {"GITHUB_REPOSITORY": REPOSITORY}), \
                         patch.object(repair, "api", side_effect=[run, pr]), \
                         patch.object(subprocess, "check_output", side_effect=output), \
                         patch.object(subprocess, "run", side_effect=download):
                        result = repair.collect(root / "incidents", 101)
                    self.assertEqual(result["source"], STABLE_SOURCE)
                    self.assertEqual(result["base"], head)
                    self.assertEqual(result["version"], "9.1.1")
                    self.assertEqual([item["slot"] for item in result["incidents"]], [slot])
                    self.assertTrue((root / "incidents/original-pr.patch").is_file())
                    pr["user"]["login"] = "ordinary-user"
                    self.assertIsNone(repair.proposal_context(run, REPOSITORY, main))
                    pr["user"]["login"] = "ffmpeg-dev[bot]"
                    pr["labels"].append({"name": "version:master"})
                    self.assertIsNone(repair.proposal_context(run, REPOSITORY, main))
                    pr["labels"].pop()
                git("switch", "--detach", main)
                (repo / "ffmpeg/9.1.yaml").write_text("extends: base\npatches: [9.x/existing.patch]\n")
                git("add", ".")
                git("commit", "-qm", "historical recipe edit")
                old = git("rev-parse", "HEAD")
                with self.assertRaisesRegex(ValueError, "Unauthorized"):
                    proposal_version(main, old, "9.1")
                git("switch", "--detach", main)
                head = old
                pr = proposal(head, main, "9.1")
                run["head_sha"] = head
                run["pull_requests"][0]["head"]["sha"] = head
                with patch.object(repair, "git", side_effect=fetch), patch.object(repair, "api", return_value=pr):
                    self.assertIsNone(repair.proposal_context(run, REPOSITORY, main))
            finally:
                os.chdir(original_cwd)

    def test_version_discovery_never_adopts_orphan_branch(self):
        import versions
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            git = init_repo(repo)
            main = recipes(repo, git)
            remote = root / "remote.git"
            git("init", "--bare", str(remote))
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "main")
            branch = "auto/ffmpeg-9.1.1"
            created = []
            commands = []
            real_run = subprocess.run
            def run(args, **kwargs):
                commands.append(tuple(args))
                if args[:3] == ["gh", "pr", "list"]:
                    return subprocess.CompletedProcess(args, 0, stdout=json.dumps(created))
                if args[:3] == ["gh", "pr", "create"]:
                    if not created and sum(c[:3] == ("gh", "pr", "create") for c in commands) == 1:
                        raise subprocess.CalledProcessError(1, args)
                    created.append({"number": 7, "state": "OPEN", "url": "https://github.com/example/ffmpeg/pull/7"})
                    return subprocess.CompletedProcess(args, 0)
                if args[0] == "gh":
                    return subprocess.CompletedProcess(args, 0)
                return real_run(args, **kwargs)
            def git_call(*args, **kwargs):
                if args[:3] == ("ls-remote", "--exit-code", "--tags"):
                    return "upstream tag fixture"
                return git(*args)
            docs = {"9.1.1": {"extends": "9.1", "source": {"repo": "ffmpeg/ffmpeg",
                     "ref": "n${VERSION}", "sha512": STABLE_SOURCE["sha512"]}}}
            previous = Path.cwd()
            os.chdir(repo)
            try:
                with patch.object(versions, "ROOT", repo), patch.object(versions, "git", side_effect=git_call), \
                     patch.object(versions, "versions", return_value=["9.1"]), \
                     patch.object(versions, "proposal", return_value=docs), \
                     patch.object(subprocess, "run", side_effect=run):
                    with self.assertRaises(subprocess.CalledProcessError):
                        versions.apply("9.1.1", STABLE_SOURCE["sha512"], root)
                    orphan = git("ls-remote", "origin", branch).split()[0]
                    self.assertFalse(created)
                    self.assertEqual(git("rev-parse", "HEAD"), main)
                    git("branch", "-D", branch)
                    before = len(commands)
                    with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                        versions.apply("9.1.1", STABLE_SOURCE["sha512"], root)
                    self.assertFalse(created)
                    self.assertEqual(git("ls-remote", "origin", branch).split()[0], orphan)
                    self.assertEqual(sum(c[:2] == ("git", "push") for c in commands[before:]), 1)
                    self.assertFalse(any(c[:3] == ("gh", "pr", "create") for c in commands[before:]))
                    self.assertEqual(git("rev-parse", "main"), main)
            finally:
                os.chdir(previous)

    def test_version_labels_are_created_only_when_missing(self):
        from pr import version_label
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as invoke:
            self.assertEqual(version_label("master"), "version:master")
            self.assertEqual(invoke.call_count, 1)
        with patch.object(subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 1, stderr="gh: Not Found (HTTP 404)"),
                subprocess.CompletedProcess([], 0)]) as invoke:
            self.assertEqual(version_label("9.1.1"), "version:9.1.1")
            self.assertEqual(invoke.call_args_list[1].args[0],
                             ["gh", "label", "create", "version:9.1.1", "--color", "1d76db"])
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stderr="HTTP 403")) as invoke:
            with self.assertRaises(subprocess.CalledProcessError):
                version_label("master")
            self.assertEqual(invoke.call_count, 1)

    def test_merge_requires_exact_current_bot_pr_and_successful_gate(self):
        main, head = "a" * 40, "b" * 40
        run = {"name": "Validate", "event": "pull_request", "conclusion": "success",
               "pull_requests": [{"number": 7, "head": {"sha": head}, "base": {"sha": main}}]}
        pr = proposal(head, main)
        jobs = [{"name": "all-checks-passed", "conclusion": "success"}]
        self.assertTrue(accepted(run, pr, jobs, REPOSITORY, main))
        self.assertFalse(accepted(run, pr, [], REPOSITORY, main))
        self.assertFalse(accepted(run, pr, jobs, REPOSITORY, "c" * 40))
        pr["head"]["sha"] = "d" * 40
        self.assertFalse(accepted(run, pr, jobs, REPOSITORY, main))

    def test_validated_artifacts_gate_and_publish_rebased_commit(self):
        import generate
        import release
        from package import asset_names, file_hash
        from plan import targets
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            git = init_repo(repo)
            main = recipes(repo, git)
            git("switch", "-c", "auto/ffmpeg-9.1.1")
            stable_recipe(repo)
            git("add", ".")
            git("commit", "-qm", "feat(ffmpeg): add 9.1.1 build spec")
            head = git("rev-parse", "HEAD")
            tree = git("rev-parse", "HEAD^{tree}")
            build_commit = git("commit-tree", tree, "-p", main, "-p", head, "-m", "PR validation merge")
            version, day = "9.1.1", "2026-12-07"
            rows = targets(version, generate.generate(version, root / "port", root=repo), root=repo)
            for row in rows:
                row["reuse"] = None
            entry = {"version": version, "pin": None, "source": STABLE_SOURCE,
                     "targets": rows, "jobs": rows}
            receipt = {"run": "101", "commit": build_commit, "tree": tree, "date": day,
                       "pr": 7, "head": head, "base": main, "plan": entry}
            artifact_rows = [{"id": 1000, "name": "publication-plan", "expired": False}]
            artifacts = root / "artifacts"
            for i, row in enumerate(rows, 1001):
                name = f"{version}-{row['slot']}"
                artifact_rows.append({"id": i, "name": name, "expired": False})
                folder = artifacts / name
                folder.mkdir(parents=True)
                (folder / "build.json").write_text(json.dumps({key: receipt[key] for key in ("run", "commit", "tree")}))
                variant = {"format": 1, "date": day, "recipe_hash": row["recipe_hash"], "source_pin": STABLE_SOURCE}
                for kind, filename in asset_names(version, row["slot"], day).items():
                    path = folder / filename
                    path.write_bytes(name.encode() + kind.encode())
                    variant[kind] = {"file": filename, "size": path.stat().st_size, "sha256": file_hash(path)}
                (folder / "variant.json").write_text(json.dumps(variant))
            remote = root / "remote.git"
            git("init", "--bare", str(remote))
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "main", f"{head}:refs/pull/7/head")
            git("switch", "--detach", main)
            pr = proposal(head, main, version)
            run = {"id": 101, "run_attempt": 2, "updated_at": "2026-12-07T12:00:00Z", "name": "Validate", "event": "pull_request",
                   "conclusion": "success", "head_repository": {"full_name": REPOSITORY},
                   "pull_requests": [{"number": 7, "head": {"sha": head}, "base": {"sha": main}}]}
            jobs = [{"name": "all-checks-passed", "run_attempt": 2, "conclusion": "success"},
                    {"name": "all-checks-passed", "run_attempt": 1, "conclusion": "failure"}]
            previous = Path.cwd()
            os.chdir(repo)
            try:
                real_output, real_run = subprocess.check_output, subprocess.run

                def api(args, **kwargs):
                    if args[0] != "gh":
                        return real_output(args, **kwargs)
                    path = args[-1]
                    if "/jobs?" in path:
                        self.assertTrue(path.endswith("/jobs?filter=all&per_page=100"))
                        return json.dumps([{"jobs": jobs}])
                    if "/artifacts?" in path:
                        return json.dumps([{"artifacts": artifact_rows}])
                    if path.endswith("/pulls/7"):
                        return json.dumps(pr)
                    if path.endswith("/git/ref/heads/main"):
                        return json.dumps({"object": {"sha": main}})
                    if path.endswith("/actions/runs/101"):
                        return json.dumps(run)
                    raise AssertionError(args)

                def command(args, **kwargs):
                    if args[0] != "gh":
                        return real_run(args, **kwargs)
                    self.assertEqual(args[:3], ["gh", "run", "download"])
                    self.assertIn("publication-plan", args)
                    folder = Path(args[args.index("--dir") + 1])
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / "publication.json").write_text(json.dumps(receipt))
                    return subprocess.CompletedProcess(args, 0)

                env = {"GITHUB_REPOSITORY": REPOSITORY, "GITHUB_OUTPUT": str(root / "outputs"),
                       "GITHUB_SHA": main, "GITHUB_RUN_ID": "999", "GITHUB_RUN_ATTEMPT": "1"}
                with patch.dict(os.environ, env), patch.object(subprocess, "check_output", side_effect=api), \
                     patch.object(subprocess, "run", side_effect=command):
                    with patch.dict(artifact_rows[-1], {"expired": True}):
                        with self.assertRaises(KeyError):
                            accepted_run(101, root / "review")
                    with patch.dict(receipt, {"tree": "0" * 40}):
                        with self.assertRaisesRegex(ValueError, "does not match"):
                            accepted_run(101, root / "review")
                    with patch.dict(entry, {"jobs": rows[:-1]}):
                        with self.assertRaisesRegex(ValueError, "every freshly built"):
                            accepted_run(101, root / "review")
                    self.assertFalse((root / "outputs").exists())
                    accepted_run(101, root / "review")
                outputs = dict(line.split("=", 1) for line in (root / "outputs").read_text().splitlines())
                self.assertEqual(outputs["plan_id"], "1000")
                self.assertEqual(outputs["artifact_ids"], ",".join(str(i) for i in range(1001, 1017)))
                # A real cherry-pick reproduces GitHub's one-commit rebase with a different SHA.
                with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}):
                    git("cherry-pick", head)
                merged = git("rev-parse", "HEAD")
                self.assertNotEqual(merged, head)
                self.assertNotEqual(merged, build_commit)
                self.assertEqual(git("rev-parse", "HEAD^{tree}"), tree)
                git("push", "origin", "HEAD:main")
                git("fetch", "origin", "main:refs/remotes/origin/main")
                data = root / "data"
                data.mkdir()
                (data / "index.json").write_text('{"schema":1,"releases":[],"master":[]}')
                real_recipe = generate.recipe
                def local_command(*args, **kwargs):
                    if args[:3] == ("gh", "auth", "setup-git"):
                        return
                    self.assertEqual(args[0], "git")
                    real_run(args, check=True, **kwargs)
                with patch.dict(os.environ, env), \
                     patch.object(generate, "recipe", side_effect=lambda v, directory=repo / "ffmpeg": real_recipe(v, directory)), \
                     patch.object(release, "run", side_effect=local_command), \
                     patch.object(release, "upload_release") as upload, patch.object(release, "push_data") as push:
                    bad = next(artifacts.rglob("build.json"))
                    original = bad.read_text()
                    bad.write_text(json.dumps({"run": "999"}))
                    with self.assertRaisesRegex(ValueError, "validated PR checkout"):
                        release.publish_validated(receipt, artifacts, data, root / "out", {"workflow_run": run})
                    bad.write_text(original)
                    with patch.dict(receipt, {"tree": "0" * 40}):
                        with self.assertRaisesRegex(ValueError, "Merged checkout differs"):
                            release.publish_validated(receipt, artifacts, data, root / "out", {"workflow_run": run})
                    upload.assert_not_called()
                    push.assert_not_called()
                    self.assertFalse(git("ls-remote", "--tags", "origin"))
                    release.publish_validated(receipt, artifacts, data, root / "out", {"workflow_run": run})
                    tag = f"ffmpeg-{version}-261207"
                    self.assertEqual(git("rev-parse", tag + "^{commit}"), merged)
                    self.assertEqual(git("ls-remote", "origin", f"refs/tags/{tag}^{{}}").split()[0], merged)
                    annotation = json.loads(git("for-each-ref", "--format=%(contents)", "refs/tags/" + tag))
                    self.assertEqual(annotation["repository_commit"], merged)
                    self.assertEqual(len(annotation["release"]["variants"]), 16)
                    self.assertEqual(len(list((root / "out").glob("*.zip"))), 24)
                    self.assertEqual(upload.call_args.kwargs["commit"], merged)
                    self.assertIn("/actions/runs/101", upload.call_args.args[3])
                    push.assert_called_once_with(data, tag)
                    self.assertEqual(git("tag", "--list"), tag)
                    self.assertEqual(len(json.loads((data / "releases" / f"{version}.json").read_text())["releases"]), 1)
            finally:
                os.chdir(previous)

    def test_merged_master_repair_reuses_original_source(self):
        commit = "c" * 40
        pr = {**proposal("d" * 40, "e" * 40, "master"),
              "merged_at": "2026-12-07", "merge_commit_sha": commit}
        self.assertEqual(merged_master_pin([pr], REPOSITORY, commit), PIN)
        self.assertIsNone(merged_master_pin([pr], REPOSITORY, "d" * 40))
        self.assertIsNone(merged_master_pin([{**pr, "merged_at": None}], REPOSITORY, commit))
        with self.assertRaisesRegex(ValueError, "one exact"):
            merged_master_pin([{**pr, "body": "missing"}], REPOSITORY, commit)

    def test_refresh_preserves_new_version_patch_and_rejects_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            git = init_repo(repo)
            base = recipes(repo, git)
            spec = stable_recipe(repo)
            git("add", ".")
            git("commit", "-qm", "feat(ffmpeg): add 9.1.1 build spec")
            head = git("rev-parse", "HEAD")
            git("switch", "--detach", base)
            (repo / "README.md").write_text("new main\n")
            git("add", ".")
            git("commit", "-qm", "unrelated main update")
            main = git("rev-parse", "HEAD")
            previous = Path.cwd()
            os.chdir(repo)
            try:
                refreshed = refresh_head(main, head, "9.1.1")
                self.assertEqual(git("rev-parse", refreshed + "^"), main)
                self.assertEqual(git("show", "-s", "--format=%B", refreshed), "feat(ffmpeg): add 9.1.1 build spec")
                self.assertEqual(git("diff", "--binary", base, head), git("diff", "--binary", main, refreshed))
                self.assertEqual(git("rev-parse", "HEAD"), main)
                self.assertEqual(git("status", "--porcelain"), "")
                self.assertIsNone(refresh_head(main, refreshed, "9.1.1"))
                spec.write_text("patches: [9.x/other.patch]\n")
                git("add", ".")
                git("commit", "-qm", "conflicting main update")
                self.assertIsNone(refresh_head(git("rev-parse", "HEAD"), head, "9.1.1"))
            finally:
                os.chdir(previous)

    def test_candidate_preserves_dependencies_and_pins_and_binds_all_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, context, candidate, review = [root / n for n in ("repo", "context", "candidate", "audit")]
            for folder in (context, candidate, review):
                folder.mkdir()
            git = init_repo(repo)
            main = recipes(repo, git)
            spec = stable_recipe(repo)
            original = spec.read_text()
            git("add", ".")
            git("commit", "-qm", "new version proposal")
            base = git("rev-parse", "HEAD")
            info = {"base": base, "main": main, "version": "9.1.1", "proposal": {"head": base},
                    "source": STABLE_SOURCE, "pin": None, "incidents": [{"slot": "x64-windows-shared-lgpl"}]}
            (context / "context.json").write_text(json.dumps(info))
            report = "# fix(9.1.1): correct alignment declaration\n\n" + REPORT
            (candidate / "report.md").write_text(report)
            (candidate / "native.log").write_text("fixture build evidence")
            (context / "job.log").write_text("fixture original failure")
            (review / "audit.md").write_text(audit_report(), encoding="utf-8")
            previous = Path.cwd()
            os.chdir(repo)
            try:
                with patch.object(repair, "ROOT", repo):
                    # Changing a compiler definition or feature flag is allowed
                    # when source identity and the generated contract are preserved.
                    spec.write_text(original.replace("patches: []", "patches: [9.x/fix.patch]") +
                                    "\nbuild:\n  cmake_defines:\n    COMPATIBILITY_FIX: ON\n"
                                    "features:\n  codec:\n    flag: --enable-codec-new\n")
                    (repo / "patches/9.x/fix.patch").write_text("new patch fixture")
                    export_bundle(repo, git, candidate, base, main)
                    record = audit.approval(context, candidate, review)
                    (review / "approval.json").write_text(json.dumps(record))
                    self.assertEqual(audit.verify(context, candidate, review)["version"], "9.1.1")
                    self.assertEqual(git("status", "--porcelain"), "")
                    for file in (candidate / "report.md", candidate / "native.log", context / "job.log"):
                        content = file.read_text()
                        file.write_text(content + "\nChanged after review")
                        with self.assertRaisesRegex(ValueError, "changed after review"):
                            audit.verify(context, candidate, review)
                        file.write_text(content)
                    for content, message in [
                        (original.replace(STABLE_SOURCE["sha512"], "d" * 128), "Source"),
                        (original + "\nbuild:\n  cmake_defines:\n    FFMPEG_REF: wrong\n", "Source override"),
                        (original + "\nbuild:\n  host_deps: [new-dependency]\n", "dependency contract"),
                        (original + "\nfeatures:\n  codec:\n    depends: []\n", "dependency contract"),
                    ]:
                        spec.write_text(content)
                        export_bundle(repo, git, candidate, base, main)
                        with self.assertRaisesRegex(ValueError, message):
                            repair.check_candidate(info, candidate)
                    for file in (repo / "ffmpeg/9.1.yaml", repo / "patches/9.x/existing.patch", repo / "README.md"):
                        spec.write_text(original.replace("patches: []", "patches: [9.x/existing.patch]"))
                        file.write_text("unauthorized edit")
                        export_bundle(repo, git, candidate, base, main)
                        with self.assertRaisesRegex(ValueError, "Unauthorized"):
                            repair.check_candidate(info, candidate)
                    (repo / "patches/9.x/unused.patch").write_text("unused experiment")
                    spec.write_text(original + "\n# candidate change\n")
                    export_bundle(repo, git, candidate, base, main)
                    with self.assertRaisesRegex(ValueError, "unused new source patches"):
                        repair.check_candidate(info, candidate)
                    export_bundle(repo, git, candidate, base, main)
                    with self.assertRaisesRegex(ValueError, "unchanged from the failed checkout"):
                        repair.check_candidate(info, candidate)
                    self.assertEqual(git("status", "--porcelain"), "")
                    with self.assertRaisesRegex(ValueError, "Only Master"):
                        repair.check_candidate({**info, "main": base, "proposal": None}, candidate)
            finally:
                os.chdir(previous)

    def test_repeated_delivery_replaces_the_complete_commit_series(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            git = init_repo(repo)
            main = recipes(repo, git)
            remote = root / "remote.git"
            git("init", "--bare", str(remote))
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "main")
            branch = "auto/ffmpeg-9.1.1"
            git("switch", "-c", branch)
            spec = stable_recipe(repo)
            git("add", ".")
            git("commit", "-qm", "feat(ffmpeg): add 9.1.1 build spec")
            git("push", "origin", branch)
            pr = proposal(git("rev-parse", "HEAD"), main)
            previous = Path.cwd()
            os.chdir(repo)
            try:
                with patch.object(repair, "ROOT", repo), \
                     patch.object(audit, "api", side_effect=lambda _: pr), \
                     patch.dict(os.environ, {"GITHUB_REPOSITORY": REPOSITORY}):
                    real_run = subprocess.run
                    def invoke(args, **kwargs):
                        if args[:3] == ["gh", "pr", "edit"]:
                            pr["body"] = Path(args[args.index("--body-file") + 1]).read_text()
                        if args[0] == "gh":
                            return subprocess.CompletedProcess(args, 0)
                        return real_run(args, **kwargs)

                    for round in (1, 2, 3):
                        base = git("rev-parse", "HEAD")
                        git("switch", "--detach", base)
                        git("branch", "-D", branch)
                        folders = [root / f"{name}-{round}" for name in ("context", "candidate", "audit")]
                        context, candidate, review = folders
                        for folder in folders:
                            folder.mkdir()
                        # Round 2 changes the existing unmerged patch, adds a second.
                        # Round 3 drops the obsolete first patch and corrects the second.
                        first = repo / "patches/9.x/first.patch"
                        second = repo / "patches/9.x/second.patch"
                        original = spec.read_text()
                        if round == 1:
                            first.write_text("first version")
                            spec.write_text(original.replace("patches: []", "patches: [9.x/first.patch]"))
                        elif round == 2:
                            first.write_text("corrected first version")
                            second.write_text("second version")
                            spec.write_text(original.replace("patches: [9.x/first.patch]",
                                                             "patches: [9.x/first.patch, 9.x/second.patch]"))
                        else:
                            first.unlink()
                            second.write_text("final second version")
                            spec.write_text(original.replace("patches: [9.x/first.patch, 9.x/second.patch]",
                                                             "patches: [9.x/second.patch]"))
                        original_head = export_bundle(repo, git, candidate, base, main,
                                                      title=f"fix(9.1.1): correct candidate {round}", split=round == 2)
                        info = {"base": base, "main": main, "version": "9.1.1", "run": 100 + round,
                                "attempt": 1, "source": STABLE_SOURCE, "pin": None,
                                "incidents": [{"slot": "x64-windows-shared-lgpl"}],
                                "proposal": {"branch": branch, "number": 7, "head": base, "body": pr["body"]}}
                        (context / "context.json").write_text(json.dumps(info))
                        (candidate / "report.md").write_text(f"# fix(9.1.1): candidate {round}\n\n" + REPORT)
                        (review / "audit.md").write_text(audit_report(), encoding="utf-8")
                        (review / "approval.json").write_text(json.dumps(audit.approval(context, candidate, review)))
                        with patch.object(subprocess, "run", side_effect=invoke), \
                             patch.dict(os.environ, {"GITHUB_RUN_ID": str(200 + round)}):
                            audit.deliver(context, candidate, review)
                        head = git("rev-parse", "HEAD")
                        self.assertEqual(len(linear_commits(main, head)), 2 if round == 2 else 1)
                        self.assertEqual(linear_commits(main, head)[:-1], linear_commits(main, original_head)[:-1])
                        self.assertEqual(commit_message(head), commit_message(original_head) + f"\nRepair-Audit: {200 + round}\n".encode())
                        self.assertEqual(git("ls-remote", "origin", branch).split()[0], head)
                        self.assertEqual(audit_reference(main, head, "9.1.1"), str(200 + round))
                        self.assertEqual(git("show", "-s", "--format=%s", head), f"fix(9.1.1): correct candidate {round}")
                        self.assertEqual(proposal_diff(main, original_head), proposal_diff(main, head))
                        self.assertNotIn("Subsequent repair", pr["body"])
                        self.assertEqual(pr["body"].count("## Root cause"), 1)
                        self.assertEqual((repo / "patches/9.x/existing.patch").read_text(), "existing patch fixture")
                        if round == 2:
                            self.assertEqual(first.read_text(), "corrected first version")
                        if round == 3:
                            self.assertFalse(first.exists())
                            self.assertEqual(second.read_text(), "final second version")
                        pr["head"]["sha"] = head
                    # An empty experimental commit must not pass the merge gate.
                    git("commit", "--allow-empty", "-qm", "obsolete intermediate commit",
                        "-m", "Repair-Audit: 203")
                    stacked = git("rev-parse", "HEAD")
                    with self.assertRaisesRegex(ValueError, "empty commit"):
                        linear_commits(main, stacked)
                    with self.assertRaisesRegex(ValueError, "empty commit"):
                        refresh_head(main, stacked, "9.1.1")
                    git("push", "origin", f"{stacked}:refs/pull/7/head")
                    git("switch", "--detach", main)
                    pr["head"]["sha"] = stacked
                    run = {"id": 999, "run_attempt": 1, "name": "Validate", "event": "pull_request",
                           "conclusion": "success", "pull_requests": [
                               {"number": 7, "head": {"sha": stacked}, "base": {"sha": main}}]}
                    real_output = subprocess.check_output
                    def api(args, **kwargs):
                        if args[0] != "gh":
                            return real_output(args, **kwargs)
                        if "--paginate" in args:
                            return json.dumps([{"jobs": [{"name": "all-checks-passed", "run_attempt": 1, "conclusion": "success"}]}])
                        if args[-1].endswith("/pulls/7"):
                            return json.dumps(pr)
                        if args[-1].endswith("/git/ref/heads/main"):
                            return json.dumps({"object": {"sha": main}})
                        return json.dumps(run)
                    outputs = root / "merge-output"
                    with patch.object(subprocess, "check_output", side_effect=api), \
                         patch.dict(os.environ, {"GITHUB_OUTPUT": str(outputs)}), \
                         patch("pr.reviewed_delivery") as review_gate:
                        accepted_run(999, root / "merge-review")
                        review_gate.assert_not_called()
                        self.assertFalse(outputs.exists())
            finally:
                os.chdir(previous)

    def test_delivery_new_master_and_existing_version_prs(self):
        for version, existing, orphan in (("master", False, False), ("master", True, False),
                                          ("master", False, True), ("9.1.1", True, False)):
            with self.subTest(version=version, existing=existing, orphan=orphan), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, context, candidate, review = [root / n for n in ("repo", "context", "candidate", "audit")]
                for folder in (context, candidate, review):
                    folder.mkdir()
                git = init_repo(repo)
                main = recipes(repo, git)
                remote = root / "remote.git"
                git("init", "--bare", str(remote))
                git("remote", "add", "origin", str(remote))
                git("push", "origin", "main")
                branch = "auto/repair-101" if version == "master" else "auto/ffmpeg-9.1.1"
                spec = repo / f"ffmpeg/{version}.yaml"
                if existing:
                    git("switch", "-c", branch)
                    if version == "master":
                        spec.write_text(spec.read_text() + "\nbuild:\n  cmake_defines:\n    PREVIOUS_FIX: ON\n")
                    else:
                        stable_recipe(repo)
                    git("add", ".")
                    git("commit", "-qm", "original proposal")
                    spec.write_text(spec.read_text().replace("patches: []", "patches: [9.x/fix.patch, 9.x/obsolete.patch]"))
                    (repo / "patches/9.x/fix.patch").write_text("previous incorrect patch")
                    (repo / "patches/9.x/obsolete.patch").write_text("obsolete experiment")
                    git("add", ".")
                    git("commit", "-qm", "fix: intermediate iteration", "-m", "Repair-Audit: 100")
                    git("push", "origin", branch)
                base = git("rev-parse", "HEAD")
                git("switch", "--detach", base)
                if orphan:
                    spec.write_text(spec.read_text().replace("patches: []", "patches: [9.x/existing.patch]"))
                    git("add", ".")
                    git("commit", "-qm", "fix(master): previous repair", "-m", "Repair-Audit: 102")
                    git("push", "origin", f"HEAD:refs/heads/{branch}")
                    orphan_head = git("rev-parse", "HEAD")
                    git("switch", "--detach", base)
                if existing:
                    git("branch", "-D", branch)
                if existing:
                    spec.write_text(spec.read_text().replace("patches: [9.x/fix.patch, 9.x/obsolete.patch]", "patches: [9.x/fix.patch]"))
                    (repo / "patches/9.x/obsolete.patch").unlink()
                else:
                    spec.write_text(spec.read_text().replace("patches: []", "patches: [9.x/fix.patch]"))
                (repo / "patches/9.x/fix.patch").write_text("patch fixture")
                title = f"fix({version}): correct alignment declaration"
                original_head = export_bundle(repo, git, candidate, base, main, title=title, split=True)
                (candidate / "report.md").write_text("# " + title + "\n\n" + REPORT)
                info = {"base": base, "main": main, "version": version, "run": 101, "attempt": 2,
                        "source": MASTER_SOURCE if version == "master" else STABLE_SOURCE,
                        "pin": PIN if version == "master" else None, "incidents": [{"slot": "x64-windows-shared-lgpl"}],
                        "proposal": {"branch": branch, "number": 7, "head": base, "body": proposal(base, main, version)["body"]}
                        if existing else None}
                (context / "context.json").write_text(json.dumps(info))
                (review / "audit.md").write_text(audit_report(), encoding="utf-8")
                commands = []
                real_run = subprocess.run
                current_pr = proposal(base, main, version)

                def invoke(args, **kwargs):
                    commands.append(tuple(args))
                    if args == ["gh", "api", f"repos/{REPOSITORY}/pulls/7"]:
                        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(current_pr))
                    if args[:3] == ["gh", "pr", "view"]:
                        raise AssertionError("GraphQL author.login uses app/ffmpeg-dev, not ffmpeg-dev[bot]")
                    if args[:3] == ["gh", "pr", "create"]:
                        return subprocess.CompletedProcess(args, 0, stdout="https://github.com/example/ffmpeg/pull/7\n")
                    if args[:3] == ["gh", "pr", "list"]:
                        return subprocess.CompletedProcess(args, 0, stdout="[]")
                    if args[:2] == ["gh", "api"]:
                        return subprocess.CompletedProcess(args, 0, stdout='[[]]')
                    if args[0] == "gh":
                        return subprocess.CompletedProcess(args, 0)
                    return real_run(args, **kwargs)

                previous = Path.cwd()
                os.chdir(repo)
                try:
                    with patch.object(repair, "ROOT", repo), \
                         patch.object(subprocess, "run", side_effect=invoke), \
                         patch.dict(os.environ, {"GITHUB_REPOSITORY": REPOSITORY, "GITHUB_RUN_ID": "102",
                                                 "GITHUB_RUN_ATTEMPT": "2"}):
                        (review / "approval.json").write_text(json.dumps(audit.approval(context, candidate, review)))
                        if existing:
                            # A real REST response has user.login and nested base/head.
                            # Verify changed authorization is rejected before editing or pushing.
                            for key, wrong in (
                                ("draft", True),
                                ("user", {"login": "ordinary-user"}),
                                ("base", {"ref": "main", "sha": "e" * 40}),
                                ("head", {**current_pr["head"], "ref": "auto/other"}),
                                ("labels", [{"name": "version:8.1.3"}]),
                            ):
                                with self.subTest(changed=key), patch.dict(current_pr, {key: wrong}):
                                    with self.assertRaises(ValueError):
                                        audit.deliver(context, candidate, review)
                            if version == "master":
                                with patch.dict(current_pr, {"body": current_pr["body"].replace(PIN["ref"], "e" * 40)}):
                                    with self.assertRaises(ValueError):
                                        audit.deliver(context, candidate, review)
                            self.assertFalse(any(c[:3] == ("gh", "pr", "edit") or c[:2] == ("git", "push")
                                                 for c in commands))
                        if orphan:
                            with patch.object(audit, "branch_pulls", return_value=[{"number": 7}]):
                                with self.assertRaisesRegex(ValueError, "Repair proposal already exists"):
                                    audit.deliver(context, candidate, review)
                            self.assertFalse(any(c[:2] == ("git", "push") for c in commands))
                            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                                audit.deliver(context, candidate, review)
                            self.assertEqual(git("ls-remote", "origin", branch).split()[0], orphan_head)
                            self.assertFalse((review / "delivery.json").exists())
                            self.assertFalse(any(c[:3] == ("gh", "pr", "create") for c in commands))
                            continue
                        audit.deliver(context, candidate, review)
                finally:
                    os.chdir(previous)
                self.assertEqual(git("show", "-s", "--format=%s"), title)
                self.assertEqual(git("show", "-s", "--format=%b"),
                                 "Original agent commit body.\n\nRepair-Audit: 102")
                self.assertEqual(git("rev-parse", "HEAD^"), git("rev-parse", original_head + "^"))
                self.assertEqual(git("rev-list", "--count", f"{main}..HEAD"), "2")
                self.assertEqual(git("rev-parse", "main"), main)
                self.assertEqual((repo / "patches/9.x/fix.patch").read_text(), "patch fixture")
                self.assertFalse((repo / "patches/9.x/obsolete.patch").exists())
                self.assertEqual((repo / "patches/9.x/existing.patch").read_text(), "existing patch fixture")
                self.assertEqual(git("ls-remote", "origin", branch).split()[0], git("rev-parse", "HEAD"))
                body = (review / "pr.md").read_text()
                self.assertIn(REPORT, body)
                self.assertIn(audit_report().strip(), body)
                self.assertIn("/actions/runs/101", body)
                self.assertIn("/actions/runs/102", body)
                self.assertEqual(body.count("Master-Pin: "), int(version == "master"))
                record = json.loads((review / "delivery.json").read_text())
                self.assertEqual(record["head"], git("rev-parse", "HEAD"))
                self.assertEqual(record["pr"], "https://github.com/example/ffmpeg/pull/7")
                self.assertNotIn("input_artifact", record)
                self.assertNotIn("candidate_artifact", record)
                self.assertEqual(len(record["recipe"]), 16)
                self.assertEqual(record["pin"], PIN if version == "master" else None)
                pr_action = "edit" if existing else "create"
                pr_call = next(c for c in commands if c[:3] == ("gh", "pr", pr_action))
                self.assertEqual(pr_call[pr_call.index("--title") + 1], title)
                if existing:
                    self.assertNotIn("Original report", body)
                    self.assertNotIn("Subsequent repair", body)
                    self.assertIn(f"--force-with-lease=refs/heads/{branch}:{base}",
                                  next(c for c in commands if c[:2] == ("git", "push")))
                    push = next(c for c in commands if c[:2] == ("git", "push"))
                    self.assertLess(commands.index(pr_call), commands.index(push))

                # Read the actual delivery receipt in the merge gate, not a mock approval.
                current = proposal(record["head"], main, version)
                current["body"] = body
                workflow = {"path": ".github/workflows/auto-heal.yml", "head_branch": "main",
                            "head_repository": {"full_name": REPOSITORY}, "conclusion": "success"}
                def api(args, **kwargs):
                    if args[0] != "gh":
                        return original_output(args, **kwargs)
                    return json.dumps(workflow)
                def download(args, **kwargs):
                    if args[:3] != ["gh", "run", "download"]:
                        return real_run(args, **kwargs)
                    name = args[args.index("--name") + 1]
                    folder = Path(args[args.index("--dir") + 1])
                    src = {"repair-delivery": review, "repair-input": context,
                           "repair-candidate": candidate}[name]
                    shutil.copytree(src, folder)
                    return subprocess.CompletedProcess(args, 0)

                original_output = subprocess.check_output
                previous = Path.cwd()
                os.chdir(repo)
                try:
                    with patch.object(subprocess, "check_output", side_effect=api), \
                         patch.object(subprocess, "run", side_effect=download):
                        reference = audit_reference(main, record["head"], version)
                        self.assertEqual(reference, "102")
                        ci = {"id": 103, "run_attempt": 1}
                        def gate(folder, base=main, head=record["head"]):
                            return reviewed_delivery(REPOSITORY, reference, current, base, head,
                                                     version, root / folder, ci, [])
                        self.assertFalse(gate("exact"))
                        with patch.object(audit, "required_checks", return_value=["Updated checklist"]):
                            self.assertFalse(gate("checklist-refresh"))
                        with patch.dict(workflow, {"conclusion": "failure"}):
                            with self.assertRaisesRegex(ValueError, "did not complete successfully"):
                                gate("failed-delivery")
                        if version == "master":
                            current["body"] = body.replace(PIN["ref"], "e" * 40)
                            with self.assertRaisesRegex(ValueError, "no longer matches"):
                                gate("wrong-pin")
                            current["body"] = body
                        if version == "9.1.1":
                            git("switch", "--detach", main)
                            (repo / "README.md").write_text("unrelated update\n")
                            git("add", ".")
                            git("commit", "-qm", "docs")
                            new_main = git("rev-parse", "HEAD")
                            refreshed = refresh_head(new_main, record["head"], version)
                            self.assertIsNotNone(refreshed)
                            self.assertFalse(gate("docs-refresh", new_main, refreshed))
                            base_recipe = repo / "ffmpeg/base.yaml"
                            base_recipe.write_text(base_recipe.read_text().replace("--enable-pic", "--enable-pic --enable-runtime-cpudetect"))
                            git("add", ".")
                            git("commit", "-qm", "change inherited build input")
                            new_main = git("rev-parse", "HEAD")
                            refreshed = refresh_head(new_main, record["head"], version)
                            self.assertEqual(proposal_diff(main, record["head"]), proposal_diff(new_main, refreshed))
                            self.assertTrue(gate("recipe-refresh", new_main, refreshed))
                            self.assertEqual(json.loads((root / "recipe-refresh/current.json").read_text())["head"], refreshed)
                            self.assertTrue((root / "recipe-refresh/generated/ffmpeg-9-1-1/portfile.cmake").is_file())
                            (candidate / "report.md").write_text("tampered")
                            with self.assertRaisesRegex(ValueError, "evidence no longer matches"):
                                gate("tampered-evidence", new_main, refreshed)
                            git("switch", "--detach", refreshed)
                            spec.write_text(spec.read_text() + "\n# changed after review\n")
                            git("add", ".")
                            git("commit", "-qm", "unreviewed change")
                            with self.assertRaisesRegex(ValueError, "no longer matches"):
                                gate("wrong-diff", new_main, git("rev-parse", "HEAD"))
                finally:
                    os.chdir(previous)


if __name__ == "__main__":
    unittest.main()

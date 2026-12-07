"""Exercise repair boundaries using disposable real Git repositories."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import repair
from audit import approval, verify


class RepairTests(unittest.TestCase):
    def test_collect_multiple_failed_targets_and_skip_dependency_failures(self):
        repo, head = "example/ffmpeg", "a" * 40
        run = {"id": 100, "run_attempt": 2, "name": "Build All", "conclusion": "failure",
               "head_branch": "main", "head_sha": head, "head_repository": {"full_name": repo}}
        slots = ["x64-windows-shared-lgpl", "arm64-windows-static-gpl", "x86-windows-shared-gpl"]
        jobs = [{"id": i, "name": f"build / build-{version} / build-{slot}", "conclusion": "failure",
                 "steps": [{"name": "Build FFmpeg", "conclusion": "failure"}]}
                for i, (version, slot) in enumerate(zip(("9.1", "8.1.3", "9.1"), slots), 1)]
        jobs.append({"id": 4, "name": "build / build-9.1 / build-arm-windows-shared-lgpl",
                     "conclusion": "failure", "steps": [{"name": "Test and package SDK", "conclusion": "failure"}]})
        def response(args, **kwargs):
            if "--paginate" in args:
                return json.dumps([{"jobs": jobs}])
            if "--job" in args:
                job = int(args[args.index("--job") + 1])
                return "error: building " + ("zlib" if job == 3 else "ffmpeg") + ":x64-windows failed with: BUILD_FAILED\n"
            raise AssertionError(args)
        def download(args, **kwargs):
            folder = Path(args[args.index("--dir") + 1])
            slot = next(s for s in slots if s in folder.name)
            (folder / "target.json").write_text(json.dumps({"slot": slot, "triplet": slot.split("-")[0] + "-windows"}))
            (folder / "source.json").write_text(json.dumps({"ref": "n" + folder.name.split("-")[0], "sha512": "b" * 128}))
            (folder / "build.log").write_text("compiler diagnostic fixture")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"GITHUB_REPOSITORY": repo}), \
                patch.object(repair, "git", return_value=head), patch.object(repair, "api", return_value=run), \
                patch.object(repair.subprocess, "check_output", side_effect=response), \
                patch.object(repair.subprocess, "run", side_effect=download) as fetch:
            result = repair.collect(Path(tmp), 100)
            self.assertEqual([(i["version"], i["slot"]) for i in result["incidents"]],
                             [("9.1", slots[0]), ("8.1.3", slots[1])])
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(result["base"], head)
            self.assertEqual(result, json.loads((Path(tmp) / "context.json").read_text()))
            for incident in result["incidents"]:
                self.assertTrue((Path(tmp) / incident["folder"] / "job.log").is_file())

    def test_only_native_build_failure_is_eligible(self):
        job = {"name": "build / build-9.1 / build-x64-windows-shared-lgpl",
               "conclusion": "failure", "steps": [{"name": "Build FFmpeg", "conclusion": "failure"}]}
        self.assertEqual([(v, s) for _, v, s in repair.failed_jobs([job])],
                         [("9.1", "x64-windows-shared-lgpl")])
        job["steps"][0]["name"] = "Test and package SDK"
        self.assertEqual(list(repair.failed_jobs([job])), [])

    def test_merge_requires_exact_current_bot_pr_and_successful_gate(self):
        from pr import accepted
        repo = "example/ffmpeg"
        main, head = "a" * 40, "b" * 40
        run = {"name": "Validate", "event": "pull_request", "conclusion": "success",
               "pull_requests": [{"number": 4, "head": {"sha": head}, "base": {"sha": main}}]}
        pr = {"number": 4, "state": "open", "draft": False, "user": {"login": "ffmpeg-dev[bot]"},
              "base": {"ref": "main", "sha": main},
              "head": {"repo": {"full_name": repo}, "sha": head, "ref": "auto/repair-1"}}
        jobs = [{"name": "all-checks-passed", "conclusion": "success"}]
        self.assertTrue(accepted(run, pr, jobs, repo, main))
        self.assertFalse(accepted(run, pr, [], repo, main))
        self.assertFalse(accepted(run, pr, jobs, repo, "c" * 40))
        pr["head"]["sha"] = "d" * 40
        self.assertFalse(accepted(run, pr, jobs, repo, main))

    def test_merged_master_repair_reuses_original_source(self):
        from pr import merged_master_pin
        pin = {"version": "9.2-dev-10-gabcdef0", "ref": "a" * 40, "sha512": "b" * 128}
        commit, repo = "c" * 40, "example/ffmpeg"
        pr = {"merged_at": "2026-12-07", "merge_commit_sha": commit,
              "user": {"login": "ffmpeg-dev[bot]"}, "base": {"ref": "main"},
              "head": {"repo": {"full_name": repo}, "ref": "auto/repair-123"},
              "labels": [{"name": "version:master"}], "body": "Master-Pin: " + json.dumps(pin)}
        self.assertEqual(merged_master_pin([pr], repo, commit), pin)
        self.assertIsNone(merged_master_pin([pr], repo, "d" * 40))
        self.assertIsNone(merged_master_pin([{**pr, "merged_at": None}], repo, commit))
        with self.assertRaisesRegex(ValueError, "one exact"):
            merged_master_pin([{**pr, "body": "missing"}], repo, commit)

    def test_refresh_preserves_exact_patch_and_requires_review_for_conflict(self):
        from pr import refresh_head
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()
            git("init", "-q")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (repo / "ffmpeg").mkdir()
            spec = repo / "ffmpeg/9.1.yaml"
            spec.write_text("patches: []\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            spec.write_text("patches: [9.x/fix.patch]\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "reviewed proposal")
            head = git("rev-parse", "HEAD")
            git("switch", "--detach", base)
            (repo / "README.md").write_text("new main\n")
            git("add", ".")
            git("commit", "-qm", "unrelated main update")
            main = git("rev-parse", "HEAD")
            previous = Path.cwd()
            os.chdir(repo)
            try:
                refreshed = refresh_head(main, head, {"9.1"})
                self.assertEqual(git("rev-parse", refreshed + "^"), main)
                self.assertEqual(git("diff", "--binary", base, head), git("diff", "--binary", main, refreshed))
                self.assertEqual(git("rev-parse", "HEAD"), main)
                self.assertEqual(git("status", "--porcelain"), "")
                self.assertIsNone(refresh_head(main, refreshed, {"9.1"}))
                spec.write_text("patches: [9.x/other.patch]\n", encoding="utf-8")
                git("add", ".")
                git("commit", "-qm", "conflicting main update")
                self.assertIsNone(refresh_head(git("rev-parse", "HEAD"), head, {"9.1"}))
            finally:
                os.chdir(previous)

    def test_candidate_review_binds_exact_patch_without_worktree_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, context, candidate, audit = [root / n for n in ("repo", "context", "candidate", "audit")]
            for p in (repo, context, candidate, audit):
                p.mkdir()
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo).decode().strip()

            git("init", "-q")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (repo / "ffmpeg").mkdir()
            file = repo / "ffmpeg/9.1.yaml"
            original = "extends: base\npatches: []\nsource:\n  sha512: abc\n"
            file.write_text(original, encoding="utf-8")
            (repo / "scripts").mkdir()
            (repo / "scripts/build.py").write_text("# original\n")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            (context / "context.json").write_text(json.dumps({"base": base, "incidents": [{"version": "9.1"}]}))
            (candidate / "report.md").write_text("Repair explanation")
            (audit / "verdict.json").write_text(json.dumps({
                "decision": "approve", "summary": "Checked", "findings": [], "limitations": []}))
            oldcwd = Path.cwd()
            os.chdir(repo)
            try:
                with patch.object(repair, "ROOT", repo):
                    def export():
                        git("add", ".")
                        (candidate / "repair.patch").write_bytes(subprocess.check_output(
                            ["git", "diff", "--cached", "--binary"], cwd=repo))
                        git("reset", "--hard", base)
                    file.write_text(original.replace("patches: []", "patches: [9.x/fix.patch]"))
                    (repo / "patches/9.x").mkdir(parents=True)
                    (repo / "patches/9.x/fix.patch").write_text("patch fixture")
                    export()
                    record = approval(context, candidate, audit)
                    (audit / "approval.json").write_text(json.dumps(record))
                    self.assertEqual(verify(context, candidate, audit)["versions"], ["9.1"])
                    self.assertEqual(git("status", "--porcelain"), "")
                    (candidate / "report.md").write_text("Changed after review")
                    with self.assertRaisesRegex(ValueError, "changed after review"):
                        verify(context, candidate, audit)
                    file.write_text(original.replace("abc", "different"))
                    export()
                    with self.assertRaisesRegex(ValueError, "Source"):
                        repair.check_candidate(json.loads((context / "context.json").read_text()), candidate)
                    self.assertEqual(git("status", "--porcelain"), "")
                    (repo / "scripts/build.py").write_text("# unauthorized\n")
                    file.write_text(original.replace("patches: []", "patches: [9.x/fix.patch]"))
                    export()
                    with self.assertRaisesRegex(ValueError, "Unauthorized"):
                        repair.check_candidate(json.loads((context / "context.json").read_text()), candidate)
            finally:
                os.chdir(oldcwd)


if __name__ == "__main__":
    unittest.main()

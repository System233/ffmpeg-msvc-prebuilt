"""Real, isolated Git trees exercise PR replay, delivery and merge freshness."""
from __future__ import annotations

import json
import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ffbuild.autoheal import audit, delivery, pr_state, repair
from ffbuild.versions import ROOT
from test_autoheal_audit import APPROVE, report_for, write_candidate, write_verdict


class MergeCheckoutTests(unittest.TestCase):
    target = "8.1.1"
    branch = "auto/ffmpeg-8.1.1"
    repository = "fixture/repo"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.repo = self.folder / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "user.name", "CI fixture")
        self.git("config", "user.email", "ci@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        origin = self.folder / "origin.git"
        self.git("init", "--bare", "-q", str(origin))
        self.git("remote", "add", "origin", str(origin))
        shutil.copytree(ROOT / "ffmpeg", self.repo / "ffmpeg")
        shutil.copytree(ROOT / "patches", self.repo / "patches")
        self.target_path = f"ffmpeg/{self.target}.yaml"
        self.recipe = (self.repo / self.target_path).read_bytes()
        (self.repo / self.target_path).unlink()
        self.write("scripts/marker.txt", "original tools\n")
        self.commit("initial")
        self.git("switch", "-c", self.branch)
        (self.repo / self.target_path).write_bytes(self.recipe)
        self.head = self.commit(f"feat(ffmpeg): propose {self.target} build spec")
        self.git("push", "origin", self.branch)
        self.git("switch", "main")
        self.write("scripts/marker.txt", "updated trusted tools\n")
        self.base = self.commit("main advances after the proposal")
        self.git("push", "origin", "main")
        self.git("switch", "--detach", self.base)
        self.git("merge", "--no-ff", "-m", "simulate GitHub merge checkout", self.head)
        self.merge = self.git("rev-parse", "HEAD")
        self.git("push", "origin", "HEAD:refs/heads/fixture-merge")
        self.report = report_for(self.head)
        self.report["source"].update(event="pull_request", run_name="Validate", request={
            "yaml": self.target, "pr_base": self.base, "pr_head": self.head,
            "repository_commit": self.merge, "production": False})
        self.report["pr"] = {"number": 42, "head": self.branch,
                             "head_sha": self.head, "author": delivery.BOT}
        self.report["automatic_version_pr"] = True
        self.report["groups"][0]["branch"] = self.branch
        self.pr = {"number": 42, "state": "open", "user": {"login": delivery.BOT},
                   "head": {"ref": self.branch, "sha": self.head,
                            "repo": {"full_name": self.repository}},
                   "base": {"ref": "main"}, "labels": [{"name": "version:" + self.target}],
                   "body": "Fixture proposal"}
        old = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, old)
        environment = mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": self.repository,
                                                  "GITHUB_RUN_ID": "6789", "GITHUB_RUN_ATTEMPT": "2"})
        environment.start()
        self.addCleanup(environment.stop)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True,
                                       encoding="utf-8").strip()

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def commit(self, subject):
        self.git("add", "-A")
        self.git("commit", "-qm", subject)
        return self.git("rev-parse", "HEAD")

    def api(self, endpoint):
        if endpoint.endswith("/git/ref/heads/main"):
            return {"object": {"sha": self.git("rev-parse", "main")}}
        if endpoint.endswith("/pulls/42"):
            return dict(self.pr, head=dict(self.pr["head"], sha=self.git(
                "ls-remote", "origin", "refs/heads/" + self.branch).split()[0]))
        if "/commits/" in endpoint:
            return {"author": {"login": delivery.BOT}}
        raise AssertionError(endpoint)

    def test_main_synchronization_is_not_a_repair_round(self):
        entries = [
            {"sha":self.head, "parents":[{"sha":"a"*40}],
             "author":{"login":delivery.BOT}, "commit":{"message":"feat(ffmpeg): propose 8.1.1 build spec"}},
            {"sha":self.merge, "parents":[{"sha":self.head},{"sha":self.base}],
             "author":{"login":"maintainer"}, "commit":{"message":"Merge main"}}]
        with mock.patch.object(pr_state, "commits", return_value=entries):
            self.assertEqual(0, pr_state.repair_count(self.pr))
        entries.append({"sha":"d"*40, "parents":[{"sha":self.merge}], "author":{"login":delivery.BOT},
                        "commit":{"message":"fix(8.1.1): restore declaration\n\nAutoheal-Source-Run: 1234"}})
        with mock.patch.object(pr_state, "commits", return_value=entries):
            self.assertEqual(1, pr_state.repair_count(self.pr))

    def test_repair_replays_actual_merge_instead_of_old_pr_head(self):
        self.git("switch", "main")
        self.assertEqual(self.merge, repair.incident_context(self.report, self.target)["base_sha"])
        with mock.patch.object(repair.github, "download_artifact"):
            repair.prepare_context(self.report, self.target)
        self.assertEqual(self.merge, self.git("rev-parse", "HEAD"))
        self.assertEqual("updated trusted tools\n", (self.repo / "scripts/marker.txt").read_text())
        invalid = json.loads(json.dumps(self.report))
        invalid["source"]["request"]["repository_commit"] = self.head
        with self.assertRaisesRegex(ValueError, "recorded merge"):
            repair.require_merge_checkout(invalid)

    def test_delivery_projects_audited_merge_tree_to_linear_bot_commit(self):
        # Inert fixture edit exercises provenance, not a real FFmpeg repair.
        (self.repo / self.target_path).write_bytes(self.recipe + b"\n# fixture repair\n")
        candidate = self.commit("fix(8.1.1): restore declaration")
        tree = self.git("rev-parse", "HEAD^{tree}")
        patch = subprocess.check_output(["git", "format-patch", "-1", "--stdout", "--binary"], cwd=self.repo)
        folder = self.folder / "candidate"
        manifest = write_candidate(folder, self.report, patch, candidate, tree)
        manifest["base_sha"] = self.merge
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.git("switch", "main")
        binding, _, _ = audit.candidate_identity(self.report, self.target, folder)
        verdict = self.folder / "audit"
        with mock.patch.object(audit, "api_config", return_value=mock.Mock(model="fixture")), mock.patch.object(audit, "review", return_value=(APPROVE, "resp_fixture")):
            self.assertTrue(audit.audit(self.report, self.target, folder, verdict, root=self.repo))

        original_run = delivery.run

        def local_run(*args, **kwargs):
            if args[:3] in (("gh", "auth", "setup-git"), ("gh", "pr", "comment")):
                return ""
            self.assertEqual("git", args[0])  # never contact GitHub
            return original_run(*args, **kwargs)

        with mock.patch.object(delivery, "run", side_effect=local_run), \
             mock.patch.object(delivery.github, "api", side_effect=self.api):
            delivery.deliver(self.report, self.target, folder, verdict)
        submitted = self.git("ls-remote", "origin", "refs/heads/" + self.branch).split()[0]
        self.assertEqual(self.head, self.git("rev-parse", submitted + "^"))
        self.assertEqual(tree, delivery.merged_tree(self.base, submitted, cwd=self.repo))
        message = self.git("show", "-s", "--format=%B", submitted)
        self.assertTrue(message.startswith(APPROVE["commit_subject"]+"\n"))
        self.assertIn("Autoheal-Audit-Run: 6789", message)
        self.assertNotIn("Autoheal-Incident:", message)

        # Retrying an already pushed PR does not push or comment again.
        with mock.patch.object(delivery, "run", side_effect=local_run) as run, \
             mock.patch.object(delivery.github, "api", side_effect=self.api):
            delivery.deliver(self.report, self.target, folder, verdict)
            self.assertFalse(any(c.args[:2] == ("gh", "pr") or c.args[:3] == ("git", "-c", "core.hooksPath=/dev/null") and "push" in c.args
                                 for c in run.call_args_list))
        self.assertEqual(submitted, self.git("ls-remote", "origin", "refs/heads/" + self.branch).split()[0])

        # Simulate a fresh complete Validate checkout and an actual independent
        # audit artifact. The approved PR can merge; changed content cannot.
        request = self.report["source"]["request"]
        tested = self.git("commit-tree", tree, "-p", self.base, "-p", submitted, "-m", "new CI checkout")
        request.update(repository_commit=tested, pr_head=submitted)
        self.report["source"]["head_sha"] = submitted
        self.report["pr"]["head_sha"] = submitted
        self.pr["head"]["sha"] = submitted
        entries = [{"sha": submitted, "parents": [{"sha": self.head}],
                    "author": {"login": delivery.BOT}, "commit": {"message": message}}]
        def download(_run, _name, dest):
            shutil.copyfile(verdict / "audit.json", dest / "audit.json")
        artifacts = [{"name": f"autoheal-audit-{self.target}-a2", "expired": False}]
        with mock.patch.object(delivery, "commits", return_value=entries), \
             mock.patch.object(delivery.github, "run_data", return_value=(
                 {"head_branch": "main", "name": "FFmpeg Auto-Heal"}, 2,
                 [{"name": "audit", "conclusion": "success"}], artifacts)), \
             mock.patch.object(delivery.github, "download_artifact", side_effect=download):
            self.assertEqual(("feat(ffmpeg): add 8.1.1", APPROVE["commit_body"]),
                             delivery.approved_pr(self.report, self.pr, self.target))
            # An existing repair PR takes the latest audited message, not its stale title.
            repair_pr = dict(self.pr, title="fix(8.1.1): initial correction",
                             head=dict(self.pr["head"], ref="autoheal/8.1.1/0123456789abcdef"))
            self.assertEqual((APPROVE["commit_subject"], APPROVE["commit_body"]),
                             delivery.approved_pr(self.report, repair_pr, self.target))
            artifacts[0]["expired"] = True
            self.assertFalse(delivery.approved_pr(self.report, self.pr, self.target))

    def test_production_retries_pr_creation_without_another_push(self):
        self.git("switch", "main")
        self.git("merge", "--ff-only", self.merge)
        self.git("push", "origin", "main")
        base = self.git("rev-parse", "HEAD")
        report = report_for(base)
        report["source"]["request"] = {"yaml": self.target, "production": True, "repository_commit": base}
        (self.repo / self.target_path).write_bytes(self.recipe + b"\n# inert fixture repair\n")
        self.git("add", self.target_path)
        tree = self.git("write-tree")
        patch = subprocess.check_output(["git", "diff", "--cached", "--binary", "--full-index", base], cwd=self.repo)
        folder, verdict = self.folder / "candidate", self.folder / "audit"
        write_candidate(folder, report, patch, tree=tree)
        self.git("reset", "--hard", base)
        with mock.patch.object(audit, "api_config", return_value=mock.Mock(model="fixture")), \
             mock.patch.object(audit, "review", return_value=(APPROVE, "resp_fixture")):
            self.assertTrue(audit.audit(report, self.target, folder, verdict, root=self.repo))
        original_run = delivery.run
        calls = []
        def local_run(*args, **kwargs):
            if args[:3] == ("gh", "auth", "setup-git"):
                return ""
            if args[:3] == ("gh", "pr", "create"):
                calls.append(args)
                if len(calls) == 1:
                    raise RuntimeError("fixture: temporary PR API failure")
                return ""
            self.assertEqual("git", args[0])
            return original_run(*args, **kwargs)
        with mock.patch.object(delivery, "run", side_effect=local_run) as run, \
             mock.patch.object(delivery.github, "api", side_effect=self.api), \
             mock.patch.object(delivery, "open_repairs", return_value=[]) as existing, \
             mock.patch.object(delivery, "ensure_label", return_value="version:" + self.target):
            with self.assertRaisesRegex(RuntimeError, "temporary PR API failure"):
                delivery.deliver(report, self.target, folder, verdict)
            branch = pr_state.repair_branch(self.target, report["source"]["run_id"], report["source"]["run_attempt"])
            head = self.git("ls-remote", "origin", "refs/heads/" + branch).split()[0]
            run.reset_mock()
            delivery.deliver(report, self.target, folder, verdict)
            self.assertFalse(any(c.args[0] == "git" and "push" in c.args for c in run.call_args_list))
            self.assertEqual(2, len(calls))
            self.assertEqual(head, self.git("ls-remote", "origin", "refs/heads/" + branch).split()[0])
            existing.return_value = [dict(self.pr, head=dict(self.pr["head"], ref=branch, sha=head))]
            delivery.deliver(report, self.target, folder, verdict)
            self.assertEqual(2, len(calls))
            # A changed branch cannot be overwritten or silently accepted.
            self.git("switch", "--detach", head)
            self.write(self.target_path, self.recipe.decode("utf-8") + "\n# different content\n")
            changed = self.commit("different fixture commit")
            self.git("push", "origin", f"HEAD:refs/heads/{branch}")
            existing.return_value = []
            with self.assertRaisesRegex(ValueError, "not the exact audited delivery"):
                delivery.deliver(report, self.target, folder, verdict)
            self.assertEqual(changed, self.git("ls-remote", "origin", "refs/heads/" + branch).split()[0])

    def test_squash_message_is_explicit_for_both_pr_types(self):
        for branch, title, message in (
                (self.branch, "Build FFmpeg 8.1.1", ("feat(ffmpeg): add 8.1.1", "")),
                (self.branch, "Build FFmpeg 8.1.1", ("feat(ffmpeg): add 8.1.1", APPROVE["commit_body"])),
                ("autoheal/8.1.1/0123456789abcdef", "fix(8.1.1): stale first repair",
                 (APPROVE["commit_subject"], APPROVE["commit_body"]))):
            pr = dict(self.pr, title=title, head=dict(self.pr["head"], ref=branch))
            with mock.patch.object(delivery, "run") as run:
                delivery._ensure_auto_merge(pr, message)
            args = run.call_args.args
            self.assertIn("--squash", args)
            self.assertEqual(message[0] + " (#42)", args[args.index("--subject") + 1])
            self.assertEqual(message[1], args[args.index("--body") + 1])
            self.assertNotIn("Autoheal-", args[args.index("--body") + 1])
            self.assertEqual(self.head, args[args.index("--match-head-commit") + 1])

    def test_original_proposal_merge_cannot_hide_extra_recipe_edits(self):
        entries = [{"sha": self.head, "parents": [{"sha": "a"*40}],
                    "author": {"login": delivery.BOT},
                    "commit": {"message": f"feat(ffmpeg): propose {self.target} build spec"}}]
        with mock.patch.object(delivery, "commits", return_value=entries):
            self.assertTrue(delivery.approved_pr(self.report, self.pr, self.target))
            self.write(self.target_path, self.recipe.decode("utf-8") + "\n# unaudited merge edit\n")
            self.git("add", self.target_path)
            tree = self.git("write-tree")
            tampered = self.git("commit-tree", tree, "-p", self.base, "-p", self.head, "-m", "tampered merge")
            self.report["source"]["request"]["repository_commit"] = tampered
            self.assertFalse(delivery.approved_pr(self.report, self.pr, self.target))

    def test_freshness_accepts_unrelated_change_but_rejects_tooling_change(self):
        self.report["verified_version_ci"] = True
        self.git("switch", "main")
        with mock.patch.object(delivery.github, "api", side_effect=self.api):
            self.assertTrue(delivery.verified_merge_current(self.report, self.pr))
            self.write("README.md", "unrelated documentation\n")
            self.write("tests/test_fixture.py", "# unrelated tool test\n")
            self.write(".github/workflows/pages.yml", "# unrelated deployment workflow\n")
            self.commit("docs, tests and website workflow")
            self.git("push", "origin", "main")
            self.assertTrue(delivery.verified_merge_current(self.report, self.pr))
            self.write("scripts/marker.txt", "changed build tools\n")
            self.commit("new tooling")
            self.git("push", "origin", "main")
            self.assertFalse(delivery.verified_merge_current(self.report, self.pr))
            self.report["source"].pop("request")
            self.assertFalse(delivery.verified_merge_current(self.report, self.pr))

"""Real, isolated Git trees exercise PR replay, delivery and merge freshness."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ffbuild.autoheal import audit, delivery, pr_history, repair
from ffbuild.autoheal.ledger import AuditReport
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
                             "head_sha": self.head, "author": pr_history.BOT}
        self.report["automatic_version_pr"] = True
        self.report["groups"][0]["branch"] = self.branch
        self.pr = {"number": 42, "state": "open", "user": {"login": pr_history.BOT},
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
        raise AssertionError(endpoint)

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
        self.assertTrue(audit.static_check(self.report, self.target, folder, root=self.repo))
        binding, _, _ = audit.candidate_identity(self.report, self.target, folder)
        verdict = self.folder / "audit"
        write_verdict(verdict, binding, APPROVE)
        original_run = delivery.run

        def local_run(*args, **kwargs):
            if args[:3] == ("gh", "auth", "setup-git"):
                return ""
            self.assertEqual("git", args[0])  # never contact GitHub
            return original_run(*args, **kwargs)

        with mock.patch.object(delivery, "run", side_effect=local_run), \
             mock.patch.object(delivery, "find_pr", return_value=self.pr), \
             mock.patch.object(delivery.github, "api", side_effect=self.api), \
             mock.patch.object(pr_history, "load_new_version_rounds", return_value=[]), \
             mock.patch.object(pr_history, "load_events", return_value=[]), \
             mock.patch.object(pr_history, "publish_event"), \
             mock.patch.object(delivery, "write_pr_body"):
            delivery.deliver(self.report, self.target, folder, verdict)
        submitted = self.git("ls-remote", "origin", "refs/heads/" + self.branch).split()[0]
        self.assertEqual(self.head, self.git("rev-parse", submitted + "^"))
        self.assertEqual(tree, delivery.merged_tree(self.base, submitted, cwd=self.repo))
        message = self.git("show", "-s", "--format=%B", submitted)
        trailer = next(line.split(": ", 1)[1] for line in message.splitlines()
                       if line.startswith("Autoheal-Audit: "))
        receipt = AuditReport.from_trailer(trailer)
        self.assertEqual(tree, receipt.tree)
        self.assertEqual(self.git("rev-parse", submitted + "^{tree}"), receipt.delivery_tree)
        self.assertNotEqual(receipt.tree, receipt.delivery_tree)

    def test_freshness_accepts_unrelated_change_but_rejects_tooling_change(self):
        self.report["verified_version_ci"] = True
        self.git("switch", "main")
        with mock.patch.object(delivery.github, "api", side_effect=self.api):
            self.assertTrue(delivery.verified_merge_current(self.report, self.pr))
            self.write("README.md", "unrelated documentation\n")
            self.commit("docs")
            self.git("push", "origin", "main")
            self.assertTrue(delivery.verified_merge_current(self.report, self.pr))
            self.write("scripts/marker.txt", "changed build tools\n")
            self.commit("new tooling")
            self.git("push", "origin", "main")
            self.assertFalse(delivery.verified_merge_current(self.report, self.pr))
            self.report["source"].pop("request")
            self.assertFalse(delivery.verified_merge_current(self.report, self.pr))

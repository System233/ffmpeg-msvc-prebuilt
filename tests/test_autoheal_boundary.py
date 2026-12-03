"""Independent static audit and candidate identity regression tests."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ffbuild.autoheal import audit
from ffbuild.spec import load_recipe, validate_repair_declaration
from ffbuild.versions import ROOT
from test_autoheal_audit import report_for, write_candidate


class StaticCandidateGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.repo = self.folder / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Static audit fixture")
        self.git("config", "user.email", "audit@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("remote", "add", "origin", str(self.repo))
        shutil.copytree(ROOT / "ffmpeg", self.repo / "ffmpeg")
        shutil.copytree(ROOT / "patches", self.repo / "patches")
        for name in (".agents/skills/ffmpeg-autoheal-audit/SKILL.md",
                     "scripts/ffbuild/autoheal/scope.py", ".github/workflows/auto-heal.yml"):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("trusted baseline\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "baseline")
        self.base = self.git("rev-parse", "HEAD")
        self.report = report_for(self.base)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True,
                                       encoding="utf-8").strip()

    def proposal(self, changes, label):
        self.git("reset", "--hard", self.base)
        paths = []
        for name, text in changes.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            paths.append(name)
        self.git("add", "-A")
        self.git("commit", "-qm", "candidate")
        patch = subprocess.check_output(["git", "format-patch", "-1", "--stdout", "--binary"], cwd=self.repo)
        directory = self.folder / label
        manifest = write_candidate(directory, self.report, patch, self.git("rev-parse", "HEAD"),
                                   self.git("rev-parse", "HEAD^{tree}"))
        manifest["paths"] = paths
        manifest.pop("verification_origin", None)
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.git("reset", "--hard", self.base)
        return directory

    def test_control_plane_changes_rejected_before_model_or_native_build(self):
        recipe = (self.repo / "ffmpeg/8.1.1.yaml").read_text(encoding="utf-8") + "\n# fixture\n"
        for i, name in enumerate((".agents/skills/ffmpeg-autoheal-audit/SKILL.md",
                                  "scripts/ffbuild/autoheal/scope.py",
                                  ".github/workflows/auto-heal.yml")):
            with self.subTest(name=name):
                proposal = self.proposal({"ffmpeg/8.1.1.yaml": recipe, name: "inert unauthorized change\n"}, f"bad-{i}")
                with mock.patch.object(audit, "responses") as model, self.assertRaisesRegex(ValueError, "Out of scope"):
                    audit.audit(self.report, "8.1.1", proposal, self.folder/"audit-bad", root=self.repo)
                model.assert_not_called()
        good = self.proposal({"ffmpeg/8.1.1.yaml": recipe}, "good")
        from test_autoheal_audit import APPROVE
        with mock.patch.object(audit, "api_config", return_value=mock.Mock(model="fixture")), mock.patch.object(audit, "review", return_value=(APPROVE, "resp_fixture")):
            self.assertTrue(audit.audit(self.report, "8.1.1", good, self.folder/"audit-good", root=self.repo))
        self.assertEqual(self.base, self.git("rev-parse", "HEAD"))

    def test_audit_cannot_be_reused_for_another_candidate(self):
        from test_autoheal_audit import APPROVE, write_verdict
        recipe = (self.repo / "ffmpeg/8.1.1.yaml").read_text(encoding="utf-8")
        first = self.proposal({"ffmpeg/8.1.1.yaml": recipe + "\n# first\n"}, "first")
        second = self.proposal({"ffmpeg/8.1.1.yaml": recipe + "\n# second\n"}, "second")
        binding, _, _ = audit.candidate_identity(self.report, "8.1.1", first)
        out = self.folder/"approval"
        write_verdict(out, binding, APPROVE)
        self.assertTrue(audit.verify_delivery(self.report, "8.1.1", first, out))
        with self.assertRaisesRegex(ValueError, "does not match"):
            audit.verify_delivery(self.report, "8.1.1", second, out)


class RecipeAndPatchGuard(unittest.TestCase):
    def test_current_declarations(self):
        for path in (ROOT / "ffmpeg").glob("*.yaml"):
            with self.subTest(path=path.name):
                validate_repair_declaration(load_recipe(path))

    def test_duplicate_unknown_and_non_declarative_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "candidate.yaml"
            p.write_text("build: {}\nbuild: {}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                load_recipe(p)
        for doc in (
            {"audit": {}}, {"build": {"cmake_defines": {"FFMPEG_REF": "abcdef0"}}},
            {"build": {"base_options": "--enable-pic; invalid"}},
            {"features": {"invalid name": {"flag": "--enable-pic"}}},
            {"features": {"avcodec": {"pkgconfig": "not a name"}}},
        ):
            with self.subTest(doc=doc), self.assertRaises(ValueError):
                validate_repair_declaration(doc)

    def test_source_patch_parser(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patch = root / "patches/8.x/test.patch"
            patch.parent.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            patch.write_text("diff --git a/sample.c b/sample.c\n--- a/sample.c\n+++ b/sample.c\n@@ -1 +1 @@\n-old\n+new\n", encoding="utf-8")
            audit.check_source_patches(root, ["patches/8.x/test.patch"])
            patch.write_text("not a source patch\n", encoding="utf-8")
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                audit.check_source_patches(root, ["patches/8.x/test.patch"])

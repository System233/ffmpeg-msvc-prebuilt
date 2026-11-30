"""Trust boundary regressions, with real Git and Windows process permissions."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ffbuild.autoheal import audit
from ffbuild.spec import load_recipe, validate_repair_declaration
from ffbuild.versions import ROOT
from ffbuild.verify_boundary import WindowsBoundary, verification_boundary
from ffbuild.process import run_bounded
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
                    audit.static_check(self.report, "8.1.1", proposal, root=self.repo)
                model.assert_not_called()
        good = self.proposal({"ffmpeg/8.1.1.yaml": recipe}, "good")
        self.assertTrue(audit.static_check(self.report, "8.1.1", good, root=self.repo))
        self.assertEqual(self.base, self.git("rev-parse", "HEAD"))

    def test_binding_prevents_verifier_replacing_original(self):
        recipe = (self.repo / "ffmpeg/8.1.1.yaml").read_text(encoding="utf-8")
        first = self.proposal({"ffmpeg/8.1.1.yaml": recipe + "\n# first\n"}, "first")
        second = self.proposal({"ffmpeg/8.1.1.yaml": recipe + "\n# second\n"}, "second")
        binding, _, _ = audit.candidate_identity(self.report, "8.1.1", first, require_independent=False)
        value = json.loads((second / "manifest.json").read_text(encoding="utf-8"))
        value["verification_origin"] = {"kind": "isolated_runner", "run_id": 1, "run_attempt": 1,
                                         "execution_boundary": "windows_low_integrity_job"}
        (second / "manifest.json").write_text(json.dumps(value), encoding="utf-8")
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_JOB": "audit",
                "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1", "FFBUILD_STATIC_BINDING": json.dumps(binding)}):
            with self.assertRaisesRegex(ValueError, "changed original proposal|changed the candidate"):
                audit.require_same_proposal(self.report, "8.1.1", first, second)
            with self.assertRaisesRegex(ValueError, "independent static audit"):
                audit.require_static_binding(dict(binding, candidate_tree="e"*40))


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


@unittest.skipUnless(os.name == "nt", "Windows token execution")
class WindowsVerificationBoundary(unittest.TestCase):
    def test_positive_and_negative_permissions_in_descendants(self):
        with tempfile.TemporaryDirectory(prefix="ffbuild-permission-test-") as tmp:
            p = Path(tmp)
            control = p / "trusted.txt"
            control.write_text("trusted", encoding="utf-8")
            with verification_boundary(p / "scratch") as b:
                b.probe(p, files=(control,))
                worker = b.root / "child.txt"
                child = ("import pathlib,sys,os\n"
                         "assert 'OPENAI_API_KEY' not in os.environ\n"
                         "pathlib.Path(sys.argv[1]).write_text('ok')\n"
                         "try:\n"
                         " with pathlib.Path(sys.argv[2]).open('r+b'): pass\n"
                         "except PermissionError: pass\n"
                         "else: raise SystemExit(9)\n")
                # Test the descendant of a sandboxed parent through the exact
                # subprocess adapter used by the SDK verifier.
                command = [sys.executable, "-I", "-S", "-c",
                           "import subprocess,sys;sys.exit(subprocess.call(sys.argv[1:]))",
                           sys.executable, "-I", "-S", "-c", child, worker, control]
                result = run_bounded(command, cwd=b.root, env=dict(os.environ, OPENAI_API_KEY="fixture"), check=True)
                self.assertEqual(0, result.returncode)
                self.assertEqual("ok", worker.read_text(encoding="utf-8"))
            self.assertEqual("trusted", control.read_text(encoding="utf-8"))

    def test_failed_boundary_never_runs_unrestricted(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            with mock.patch.object(WindowsBoundary, "_prepare_token", side_effect=OSError("fixture")):
                with self.assertRaises(OSError):
                    with verification_boundary(p / "scratch"):
                        self.fail("unrestricted fallback")


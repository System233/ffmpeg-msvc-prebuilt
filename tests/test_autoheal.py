"""Offline security and lifecycle tests for the independent multi-version Auto-Heal."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from ffbuild import github
from ffbuild.autoheal import policy, scope
from ffbuild.identity import version_name

SHA = "a" * 40
ABI = "b" * 64
SIG = "c" * 64


def plan_row(version="8.1.1", variant="var001", triplet="x64-windows"):
    return {
        "yaml": version, "id": variant, "triplet": triplet, "abi_hash": ABI,
        "port": "ffmpeg-8-1-1", "package": "ffmpeg-8-1-1[gpl]",
        "revision": 1, "version": version,
    }


def job(row, *, step="Build and test via native vcpkg", conclusion="failure"):
    return {
        "id": 100 + len(row["id"]),
        "name": f"Build All / ffbuild-{row['id']}",
        "conclusion": conclusion,
        "steps": [{"name": step, "conclusion": conclusion}],
    }


def run_data(conclusion="failure"):
    return {
        "name": "Build All FFmpeg Versions", "id": 12345, "event": "schedule",
        "head_branch": "main", "head_sha": SHA, "conclusion": conclusion,
        "html_url": "https://github.com/System233/ffmpeg-msvc-prebuilt/actions/runs/12345",
    }


def artifact(row):
    return {"name": f"build-logs-a1-{row['yaml']}-{row['id']}", "expired": False}


SOURCE_LOG = "libavcodec/my_filter.c:143: error C2065: undeclared identifier\n"
INFRA_LOG = "error: cache miss, runner returned HTTP 503\n"


class NativeFailurePolicy(unittest.TestCase):
    def test_timed_out_build_and_infrastructure_are_not_source_repair(self):
        self.assertFalse(policy.classify(job(plan_row(),conclusion="timed_out"),SOURCE_LOG)[2])
        self.assertFalse(policy.classify(job(plan_row()),INFRA_LOG)[2])
        for name in ("prepare-x64-windows","plan","download","publish"):
            self.assertFalse(policy.classify(dict(job(plan_row()),name=name),SOURCE_LOG)[2])
        self.assertFalse(policy.classify(job(plan_row()),"")[2])


class ScopeTests(unittest.TestCase):
    def setUp(self):
        import shutil
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.before = Path(self.dir.name)/"before"
        self.root = Path(self.dir.name)/"after"
        (self.before/"ffmpeg").mkdir(parents=True)
        (self.before/"patches/8.x").mkdir(parents=True)
        (self.before/"ffmpeg/base.yaml").write_text("patches: []\n")
        (self.before/"ffmpeg/8.1.yaml").write_text("extends: base\n")
        source = {"method":"git","repo":"ffmpeg/ffmpeg","ref":"n"+chr(36)+"{VERSION}","sha512":"a"*128}
        import yaml
        for version in ("8.1.1","8.1.2"):
            (self.before/"ffmpeg"/(version+".yaml")).write_text(yaml.safe_dump({"source":source,"patches":[]}))
        shutil.copytree(self.before,self.root)
        self.target = self.root/"ffmpeg/8.1.1.yaml"
        self.target.write_text(self.target.read_text().replace("patches: []","patches: [8.x/exclusive.patch]"))
        (self.root/"patches/8.x/exclusive.patch").write_text("diff --git a/x b/x\n")
        self.changes = [("M","ffmpeg/8.1.1.yaml"),("A","patches/8.x/exclusive.patch")]

    def check(self, changes=None, authorized=None):
        return scope._rules(authorized or {"8.1.1":False}, self.changes if changes is None else changes,
                            self.before,self.root)

    def test_valid_target_and_exclusive_new_patch(self):
        self.assertEqual(["ffmpeg/8.1.1.yaml","patches/8.x/exclusive.patch"],self.check())

    def test_reject_all_cross_version_and_high_privilege_files(self):
        for filename in ("ffmpeg/8.1.2.yaml","ffmpeg/base.yaml",".github/workflows/build-all.yml",
                         "ports/lame/portfile.cmake","data/file.yaml","scripts/ci/apply_fix.py",
                         "../patches/8.x/bad.patch"):
            with self.subTest(filename=filename),self.assertRaises(ValueError):
                self.check([*self.changes,("M",filename)])

    def test_missing_target_empty_changes_and_existing_patch_rejected(self):
        for changes in ([],[self.changes[1]],[self.changes[0],("M","patches/8.x/exclusive.patch")]):
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                self.check(changes)

    def test_shared_patch_cannot_be_added_for_unauthorized_version(self):
        other = self.root/"ffmpeg/8.1.2.yaml"
        other.write_text(other.read_text().replace("patches: []","patches: [8.x/exclusive.patch]"))
        with self.assertRaisesRegex(ValueError,"affects existing version"):
            self.check()

    def test_inherited_family_cannot_be_automatically_modified(self):
        family = self.root/"ffmpeg/8.1.yaml"
        # Source-backed family with an inherited build option, so a change
        # affects the existing children even if no child YAML was touched.
        source = "source: {method: git, repo: ffmpeg/ffmpeg, ref: n8.1, sha512: '"+("a"*128)+"'}\n"
        family.write_text("extends: base\n"+source+"build: {base_options: --enable-pic}\n")
        with self.assertRaisesRegex(ValueError,"affects existing version"):
            self.check([("M","ffmpeg/8.1.yaml")],{"8.1":True})

    def test_new_patch_must_be_under_target_major_family(self):
        patch = self.root/"patches/7.x/new.patch"
        patch.parent.mkdir()
        patch.write_text("diff --git a/x b/x\n")
        self.target.write_text(self.target.read_text().replace("8.x/exclusive.patch","7.x/new.patch"))
        with self.assertRaisesRegex(ValueError,"major family"):
            self.check([self.changes[0],("A","patches/7.x/new.patch")])

    def test_target_is_mandatory_and_path_traversal_denied(self):
        for version in ("","../base","8.1.1/other","8.*","BASE.yaml"):
            with self.subTest(version=version),self.assertRaises(ValueError):
                version_name(version)

    def test_rename_and_symlink_rejected(self):
        with self.assertRaises(ValueError):
            self.check([("R100","ffmpeg/8.1.1.yaml")])
        patch = self.root/"patches/8.x/exclusive.patch"
        patch.unlink()
        try:
            patch.symlink_to(self.root/"ffmpeg/8.1.2.yaml")
        except OSError:
            self.skipTest("Symlinks unavailable")
        with self.assertRaises(ValueError):
            self.check()


class TrustAndContractTests(unittest.TestCase):
    def test_unknown_or_fork_pr_is_never_trusted(self):
        from ffbuild.release_trigger import automatic_pr
        pr = {"user":{"login":"ffmpeg-dev[bot]"},
              "head":{"ref":"autoheal/8.1.1/"+"a"*16,"repo":{"full_name":"outsider/fork"}},
              "base":{"ref":"main"},"labels":[{"name":"version:8.1.1"}]}
        self.assertIsNone(automatic_pr(pr,"owner/repo"))
        pr["head"]["repo"]["full_name"]="owner/repo"
        self.assertEqual({"8.1.1":False},automatic_pr(pr,"owner/repo"))
        pr["user"]["login"]="human"
        self.assertIsNone(automatic_pr(pr,"owner/repo"))



class WorkflowWiringTests(unittest.TestCase):
    def test_global_workflow_collects_only_after_completed_root_runs(self):
        from ffbuild.versions import ROOT
        def workflow(name):
            return yaml.load((ROOT/".github/workflows"/name).read_text(encoding="utf-8"),Loader=yaml.BaseLoader)
        wf=workflow("auto-heal.yml")
        self.assertEqual(["Build All","Build Release","Build Master","Validate"],wf["on"]["workflow_run"]["workflows"])
        self.assertEqual(["completed"],wf["on"]["workflow_run"]["types"])
        self.assertNotIn("workflow_call",wf["on"])
        self.assertIn("schedule",wf["on"])
        self.assertEqual("autoheal-global",wf["concurrency"]["group"])
        self.assertEqual({"collect","repair","audit","deliver","merge","refresh-audit","refresh"},set(wf["jobs"]))
        self.assertNotIn("auto-heal",workflow("build-version.yml")["jobs"])
        self.assertNotIn("auto-heal",workflow("build-all.yml")["jobs"])
        self.assertEqual("collect",wf["jobs"]["repair"]["needs"])
        self.assertNotIn("strategy",wf["jobs"]["repair"])
        for name in ("repair","audit","deliver"):
            downloads=[step["with"]["name"] for step in wf["jobs"][name]["steps"]
                       if step.get("uses","").startswith("actions/download-artifact@")]
            self.assertIn("${{ needs.collect.outputs.artifact }}",downloads)
            for value in downloads:
                producer,output=value.removeprefix("${{ needs.").removesuffix(" }}").split(".outputs.")
                self.assertIn(producer,wf["jobs"][name]["needs"])
                self.assertIn(output,wf["jobs"][producer]["outputs"])


class PatchReplayTests(unittest.TestCase):
    def test_email_patch_is_staged_without_executing_source(self):
        import subprocess

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "ffmpeg").mkdir()
            (root / "patches" / "8.x").mkdir(parents=True)
            (root / "patches" / "8.x" / "baseline.patch").write_text("existing fixture\n")
            config = root / "ffmpeg" / "8.1.1.yaml"
            (root/"ffmpeg/base.yaml").write_text("{}\n",encoding="utf-8")
            (root/"ffmpeg/8.1.yaml").write_text("extends: base\n",encoding="utf-8")
            header = "source: {method: git, repo: ffmpeg/ffmpeg, ref: n8.1.1, sha512: '"+("a"*128)+"'}\n"
            config.write_text(header+"patches: []\n", encoding="utf-8")

            def git(*arguments):
                return subprocess.run(["git", *arguments], cwd=root,
                                      capture_output=True, check=True).stdout

            git("init", "-q")
            git("add", "--all")
            git("-c", "user.name=test", "-c", "user.email=test@example.com",
                "commit", "-qm", "baseline")
            config.write_text(header+"patches:\n - 8.x/new.patch\n", encoding="utf-8")
            (root / "patches" / "8.x" / "new.patch").write_text(
                "diff --git a/source.c b/source.c\n", encoding="utf-8")
            git("add", "--all")
            git("-c", "user.name=test", "-c", "user.email=test@example.com",
                "commit", "-qm", "fix")
            source_patch = git("format-patch", "-1", "--stdout")
            git("checkout", "-q", "HEAD~1")
            candidate = root / "candidate.mbox"
            candidate.write_bytes(source_patch)
            git("apply", "--index", "--check", str(candidate))
            git("apply", "--index", str(candidate))
            candidate.unlink()
            base=git("rev-parse","HEAD").decode().strip()
            self.assertEqual(["ffmpeg/8.1.1.yaml","patches/8.x/new.patch"],
                             scope.check_worktree({"8.1.1":False},base,root))



class CurrentTargetPolicy(unittest.TestCase):
    def test_legacy_package_names_are_not_repairable(self):
        from ffbuild.autoheal.policy import classify
        job={"name":"ffbuild-fixture","conclusion":"failure",
             "steps":[{"name":"Build and test via native vcpkg","conclusion":"failure"}]}
        for package in ("ffmpeg-master","ffmpeg-8-1-3","zlib"):
            self.assertEqual(("build","external_dependency",False),
                classify(job,f"error: building {package}:x64-windows failed\nlibavcodec/foo.c error"))
        for package in ("ffmpeg","ffmpeg-tester"):
            self.assertEqual(("build","source_patch",True),
                classify(job,f"error: building {package}:x64-windows failed\nlibavcodec/foo.c error"))


if __name__ == "__main__":
    unittest.main()

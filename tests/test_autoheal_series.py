"""Final multi-version Git candidate transport, exercised with real Git objects."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from ffbuild.process import git_text

import yaml

from ffbuild.autoheal import series, scope


PATCH = """diff --git a/libavcodec/test.c b/libavcodec/test.c
--- a/libavcodec/test.c
+++ b/libavcodec/test.c
@@ -1 +1 @@
-int old;
+int replacement;
"""


class CommitSeries(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"repo"
        self.root.mkdir()
        self.git("init","-q","-b","main")
        self.git("config","user.name","Repair Test")
        self.git("config","user.email","repair@example.invalid")
        self.git("config","commit.gpgsign","false")
        (self.root/"ffmpeg").mkdir()
        (self.root/"patches/7.x").mkdir(parents=True)
        (self.root/"patches/8.x").mkdir(parents=True)
        self.write("base",{})
        for version in ("7.1","8.1"):
            self.write(version,{"extends":"base","patches":[]})
        for version in ("7.1.5","8.1.3","8.1.2"):
            self.write(version,{"extends":".".join(version.split(".")[:2]),"source":{
                "method":"git","repo":"ffmpeg/ffmpeg","ref":"n"+chr(36)+"{VERSION}","sha512":"c"*128}})
        (self.root/"patches/7.x/0001-existing.patch").write_text(PATCH,encoding="utf-8")
        self.commit("baseline")
        self.base=self.git("rev-parse","HEAD")
        self.authorized={"7.1.5":False,"8.1.3":False}

    def git(self,*args):
        return subprocess.check_output(["git",*args],cwd=self.root,text=True,encoding="utf-8").strip()

    def write(self,version,document):
        (self.root/"ffmpeg"/(version+".yaml")).write_text(yaml.safe_dump(document),encoding="utf-8")

    def reference(self,version,patch):
        doc=yaml.safe_load((self.root/"ffmpeg"/(version+".yaml")).read_text())
        doc["patches"]=[patch]
        self.write(version,doc)

    def commit(self,message):
        self.git("add",".")
        self.git("commit","-qm",message)
        return self.git("rev-parse","HEAD")

    def first(self):
        name="7.x/0002-shared.patch"
        (self.root/"patches"/name).write_text(PATCH,encoding="utf-8")
        self.reference("7.1.5",name)
        return self.commit("fix(7.1.5): correct shared declaration")

    def test_shared_patch_one_owner_two_version_commits_bundle_roundtrip(self):
        first=self.first()
        self.reference("8.1.3","7.x/0002-shared.patch")
        second=self.commit("fix(8.1.3): apply verified shared correction")
        # Agent may work on detached HEAD as in CI.
        self.git("checkout","--detach",second)
        output=Path(self.tmp.name)/"candidate"
        result=series.export(self.root,self.base,self.authorized,output)
        self.assertEqual(["7.1.5","8.1.3"],[item["target"] for item in result["commits"]])
        self.assertEqual([first,second],[item["commit"] for item in result["commits"]])
        self.assertEqual({"ffmpeg/7.1.5.yaml","ffmpeg/8.1.3.yaml","patches/7.x/0002-shared.patch"},
                         set(scope.check_pr(self.authorized,self.base,second,self.root)))
        with self.assertRaises(ValueError):
            scope.check_pr({"7.1.5":False},self.base,second,self.root)
        # Clone only the clean base, not the candidate branch.
        self.git("branch","clean-base",self.base)
        trusted=Path(self.tmp.name)/"trusted"
        subprocess.run(["git","clone","-q","--single-branch","--branch","clean-base",
                        "--no-local",str(self.root),str(trusted)],check=True)
        refs=git_text(trusted,"show-ref")
        self.assertEqual(result,series.replay(trusted,self.base,self.authorized,output))
        self.assertEqual(self.base,git_text(trusted,"rev-parse","HEAD"))
        self.assertEqual(refs,git_text(trusted,"show-ref"))
        self.assertEqual("",git_text(trusted,"status","--porcelain"))
        # Approval is invalid after any sequence/manifest alteration.
        altered=dict(result,tree="a"*40)
        (output/"series.json").write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError,"sequence differs"):
            series.replay(trusted,self.base,self.authorized,output)

    def test_worktree_uses_single_scope_for_committed_and_uncommitted_versions(self):
        self.first()
        self.reference("8.1.3","7.x/0002-shared.patch")
        paths=scope.check_worktree(self.authorized,self.base,self.root)
        self.assertEqual({"ffmpeg/7.1.5.yaml","ffmpeg/8.1.3.yaml","patches/7.x/0002-shared.patch"},set(paths))
        self.git("add","ffmpeg/8.1.3.yaml")
        self.assertEqual(set(paths),set(scope.check_worktree(self.authorized,self.base,self.root)))
        self.reference("8.1.2","7.x/0002-shared.patch")
        with self.assertRaises(ValueError):
            scope.check_worktree(self.authorized,self.base,self.root)

    def test_partial_candidate_is_allowed(self):
        first=self.first()
        checked=scope.check_series(self.base,first,self.authorized,self.root)
        self.assertEqual(["7.1.5"],[entry["target"] for entry in checked])

    def test_unauthorized_target_is_rejected(self):
        self.first()
        self.reference("8.1.2","7.x/0002-shared.patch")
        head=self.commit("fix(8.1.2): unauthorized")
        with self.assertRaisesRegex(ValueError,"exactly one authorized"):
            scope.check_series(self.base,head,self.authorized,self.root)

    def test_duplicate_version_commit_is_rejected(self):
        self.first()
        self.reference("7.1.5","7.x/0001-existing.patch")
        head=self.commit("fix(7.1.5): second version commit")
        with self.assertRaisesRegex(ValueError,"Duplicate version"):
            scope.check_series(self.base,head,self.authorized,self.root)

    def test_existing_patch_edit_is_rejected(self):
        self.reference("7.1.5","7.x/0001-existing.patch")
        (self.root/"patches/7.x/0001-existing.patch").write_text(PATCH+"\n")
        head=self.commit("fix(7.1.5): edit original patch")
        with self.assertRaisesRegex(ValueError,"Out of scope"):
            scope.check_series(self.base,head,self.authorized,self.root)

    def test_invalid_message_and_uncommitted_candidate_rejected(self):
        self.reference("7.1.5","7.x/0001-existing.patch")
        head=self.commit("not a version fix")
        with self.assertRaisesRegex(ValueError,"commit message"):
            scope.check_series(self.base,head,self.authorized,self.root)
        self.reference("7.1.5","7.x/0002-shared.patch")
        with self.assertRaisesRegex(ValueError,"Commit the complete"):
            series.export(self.root,self.base,self.authorized,Path(self.tmp.name)/"candidate")

    def test_partial_repair_export_binds_collection_and_per_version_feedback(self):
        from unittest.mock import patch
        from ffbuild.autoheal import build
        head=self.first()
        workspace={"base_sha":self.base,"collection_sha256":"a"*64,
                   "targets":{v:{"allow_new":False} for v in self.authorized}}
        (self.root/"fix_report.md").write_text("7.1.5 fixed; 8.1.3 still under investigation.")
        output=Path(self.tmp.name)/"repair"
        feedback={"yaml":"7.1.5","ffmpeg_build":"passed",
                  "consumer_compile_link":"passed","binary_inspection":"passed"}
        with patch.object(build,"successful_feedback",return_value=[feedback]) as native:
            record=series.export_repair(self.root,workspace,output)
        native.assert_called_once_with("7.1.5",workspace)
        self.assertEqual(["8.1.3"],record["unresolved"])
        self.assertEqual({"7.1.5":[feedback]},record["completed"])
        self.git("branch","clean-base",self.base)
        trusted=Path(self.tmp.name)/"trusted-repair"
        subprocess.run(["git","clone","-q","--single-branch","--branch","clean-base",
                        "--no-local",str(self.root),str(trusted)],check=True)
        manifest,replayed=series.replay_repair(trusted,workspace,output)
        self.assertEqual(head,manifest["head"])
        self.assertEqual(record,replayed)
        self.assertEqual(self.base,git_text(trusted,"rev-parse","HEAD"))
        with self.assertRaisesRegex(ValueError,"collection or series"):
            series.replay_repair(trusted,dict(workspace,collection_sha256="b"*64),output)
        record["completed"]["8.1.3"]=[dict(feedback,yaml="8.1.3")]
        record["unresolved"]=[]
        (output/"repair.json").write_text(json.dumps(record),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"committed version set"):
            series.replay_repair(trusted,workspace,output)

    def test_repair_export_refuses_commit_without_current_native_feedback(self):
        from unittest.mock import patch
        from ffbuild.autoheal import build
        self.first()
        (self.root/"fix_report.md").write_text("Proposed correction.")
        workspace={"base_sha":self.base,"collection_sha256":"a"*64,
                   "targets":{v:{"allow_new":False} for v in self.authorized}}
        output=Path(self.tmp.name)/"repair-no-feedback"
        with patch.object(build,"successful_feedback",side_effect=ValueError("No successful native evidence")):
            with self.assertRaisesRegex(ValueError,"No successful native"):
                series.export_repair(self.root,workspace,output)
        self.assertFalse(output.exists())

    def test_bundle_tamper_and_authorization_mismatch(self):
        self.first()
        output=Path(self.tmp.name)/"candidate"
        series.export(self.root,self.base,self.authorized,output)
        with self.assertRaisesRegex(ValueError,"exactly one authorized"):
            series.replay(self.root,self.base,{"8.1.3":False},output)
        with (output/"candidate.bundle").open("ab") as stream:
            stream.write(b"modified")
        with self.assertRaisesRegex(ValueError,"bundle digest"):
            series.replay(self.root,self.base,self.authorized,output)


if __name__=="__main__":
    unittest.main()

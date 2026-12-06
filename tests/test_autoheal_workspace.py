"""Real Git baseline reconstruction and immutable Collect evidence."""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from ffbuild.targets import ci_setting
from unittest.mock import patch

import yaml
from ffbuild.autoheal import workspace, scope
from ffbuild.recipe import rows_for, tree_hash
from ffbuild.targets import load_targets
from ffbuild.generation import generate_ports
from ffbuild.planner import plan_builds
from ffbuild.state import PublishedState

PATCH = """diff --git a/libavcodec/test.c b/libavcodec/test.c
--- a/libavcodec/test.c
+++ b/libavcodec/test.c
@@ -1 +1 @@
-int old;
+int changed;
"""


class SharedBaseline(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"repo"
        self.root.mkdir()
        self.git("init","-q","-b","main")
        self.git("config","user.name","Test")
        self.git("config","user.email","test@example.invalid")
        (self.root/"ffmpeg").mkdir()
        (self.root/"patches/8.x").mkdir(parents=True)
        (self.root/"patches/7.x").mkdir(parents=True)
        (self.root/"patches/8.x/base.patch").write_text(PATCH)
        self.write("base",{})
        for family in ("6.1","7.1","8.1"):
            self.write(family,{"extends":"base","patches":[]})
        for version in ("6.1.6","7.1.5","8.1.3","8.1.2"):
            self.write(version,{"extends":".".join(version.split(".")[:2]),
                "source":{"method":"git","repo":"ffmpeg/ffmpeg","ref":"n"+chr(36)+"{VERSION}","sha512":"a"*128}})
        self.git("add",".")
        self.git("commit","-qm","baseline")
        self.main=self.git("rev-parse","HEAD")

    def git(self,*args):
        return subprocess.check_output(["git",*args],cwd=self.root,text=True,encoding="utf-8",stderr=subprocess.PIPE).strip()

    def write(self,version,data):
        (self.root/"ffmpeg"/(version+".yaml")).write_text(yaml.safe_dump(data),encoding="utf-8")

    def proposal(self,version, *, patch_path=None, text=PATCH, other=None):
        self.git("checkout","--detach",self.main)
        document=yaml.safe_load((self.root/"ffmpeg"/(version+".yaml")).read_text())
        patch_path = patch_path or (version.split(".")[0]+".x/"+version+".patch")
        file=self.root/"patches"/patch_path
        file.parent.mkdir(parents=True,exist_ok=True)
        file.write_text(text,encoding="utf-8")
        document["patches"]=[patch_path]
        self.write(version,document)
        if other:
            other_doc=yaml.safe_load((self.root/"ffmpeg"/(other+".yaml")).read_text())
            other_doc["patches"]=[patch_path]
            self.write(other,other_doc)
        self.git("add",".")
        self.git("commit","-qm","proposal "+version)
        head=self.git("rev-parse","HEAD")
        tree=self.git("rev-parse","HEAD^{tree}")
        merge=self.git("commit-tree",tree,"-p",self.main,"-p",head,"-m","fixture GitHub merge")
        self.git("checkout","main")
        self.git("branch","proposal-"+version,head)
        self.git("branch","merge-"+version,merge)
        return {"head":head,"merge":merge,"allow_new":False}

    def test_two_real_pr_merges_and_production_reconstruct_identically(self):
        a=self.proposal("7.1.5")
        b=self.proposal("8.1.3")
        proposals={"8.1.3":b,"7.1.5":a}
        refs=self.git("show-ref")
        base,accepted,deferred=workspace.assemble_base(self.root,self.main,proposals,{"6.1.6"})
        self.assertEqual(proposals,accepted)
        self.assertEqual({},deferred)
        self.assertNotEqual(self.main,base)
        self.assertEqual(base,workspace.assemble_base(self.root,self.main,dict(reversed(list(proposals.items()))),{"6.1.6"})[0])
        self.assertFalse(scope.version_recipe_changed("6.1.6",self.main,base,self.root))
        self.assertFalse(scope.version_recipe_changed("7.1.5",a["merge"],base,self.root))
        self.assertFalse(scope.version_recipe_changed("8.1.3",b["merge"],base,self.root))
        self.assertEqual(self.main,self.git("rev-parse","HEAD"))
        self.assertEqual(refs,self.git("show-ref"))
        self.assertEqual("",self.git("status","--porcelain"))
        clone=Path(self.tmp.name)/"independent"
        subprocess.run(["git","clone","-q","--no-local",str(self.root),str(clone)],check=True)
        self.assertEqual(base,workspace.assemble_base(clone,self.main,proposals,{"6.1.6"})[0])

    def test_collect_to_workspace_binds_multiple_sources_and_defers_moved_pr(self):
        from ffbuild.acceptance import target_identity
        a=self.proposal("7.1.5")
        b=self.proposal("8.1.3")
        self.git("remote","add","origin",str(self.root))
        directory=Path(self.tmp.name)/"collected"
        repo="example/ffmpeg"
        def pr(number,version,source):
            return {"number":number,"state":"open","user":{"login":"ffmpeg-dev[bot]"},
                "labels":[{"name":"version:"+version}],
                "head":{"ref":"autoheal/"+version+"/0123456789abcdef",
                        "sha":source["head"],"repo":{"full_name":repo}},
                "base":{"ref":"main","sha":self.main}}
        first,second=pr(42,"7.1.5",a),pr(43,"8.1.3",b)
        incidents=[]
        identities={}
        for number,version,proposal,source in ((10,"6.1.6",None,None),
                                               (11,"7.1.5",first,a),(12,"8.1.3",second,b)):
            port,=generate_ports([version],output=Path(self.tmp.name)/"ports")
            rows=rows_for(version,tree_hash(port),targets=load_targets(),date="2026-12-04")
            identities[version]={target_identity(r):r for r in rows}
            plan=plan_builds({"schema":3,"jobs":rows},state=PublishedState(directory=Path(self.tmp.name)/"data"),force=True)
            request={"yaml":version,"date":"2026-12-04","plan_attempt":1,
                "repository_commit":source["merge"] if source else self.main,
                "production":source is None,"vcpkg_tag":ci_setting("VCPKG_TAG")}
            if proposal:
                request.update(pr_base=self.main,pr_head=source["head"])
            request.update(ref="",commit="",sha512="")
            plan["request"]=request
            name=f"plans/{number}/1/{version}.json"
            file=directory/name
            file.parent.mkdir(parents=True)
            file.write_text(json.dumps(plan),encoding="utf-8")
            row=rows[0]
            src={"run_id":number,"run_attempt":1,"worker_attempt":1,"plan_attempt":1,
                "head_sha":source["head"] if source else self.main,"request":request,
                "plan":name,"plan_sha256":hashlib.sha256(file.read_bytes()).hexdigest(),
                "plan_artifact":{"name":"ffbuild-plans-a1","id":number,"digest":"a"*64}}
            incidents.append({"yaml":version,"pr":proposal,"repairable":True,"successful":[],
                "jobs":[{"source":src,"row":row,"job_id":number,"repairable":True,"conclusion":"failure",
                         "job":{"id":number,"name":"build / ffbuild-"+row["id"],"conclusion":"failure"},"logs":[]}]})
        index=directory/"collect.json"
        index.write_text(json.dumps({"schema":1,"main":self.main,"incidents":incidents,
                     "main_deferred":False,"deferred_versions":[]}),encoding="utf-8")
        digest=hashlib.sha256(index.read_bytes()).hexdigest()
        latest={42:first,43:second}
        def api(endpoint):
            if endpoint.endswith("/git/ref/heads/main"):
                return {"object":{"sha":self.main}}
            return latest[int(endpoint.rsplit("/",1)[-1])]
        with patch.object(workspace.github,"repository",return_value=repo), \
             patch.object(workspace.github,"collection",return_value=[first,second]), \
             patch.object(workspace.github,"api",side_effect=api), \
             patch.object(workspace,"ROOT",self.root):
            bound=workspace.bind_collection(directory,digest,root=self.root)
            self.assertEqual({"6.1.6","7.1.5","8.1.3"},set(bound["targets"]))
            self.assertEqual(a["merge"],bound["targets"]["7.1.5"]["baseline_commit"])
            self.assertEqual(self.main,bound["targets"]["6.1.6"]["baseline_commit"])
            self.assertEqual(self.main,self.git("rev-parse","HEAD"))
            # An independently reconstructed Audit must use the same base.
            self.assertEqual(bound,workspace.bind_collection(directory,digest,root=self.root))
            latest[43]=dict(second,head=dict(second["head"],sha="f"*40))
            selected=workspace.bind_collection(directory,digest,root=self.root)
            self.assertEqual({"6.1.6","7.1.5"},set(selected["targets"]))
            self.assertIn("PR changed",selected["deferred_versions"]["8.1.3"])
            # Exercise actual detached checkout, then the common native
            # preparation boundary. No native compilation is simulated as real.
            with patch("ffbuild.autoheal.collect.current_targets",
                       side_effect=lambda v,*a:identities[v]), \
                 patch("ffbuild.autoheal.repair.prepare_workspace",side_effect=lambda value:value) as prepare:
                prepared=workspace.prepare_collected(directory,digest)
                self.assertEqual(selected,prepared)
                self.assertEqual(selected["base_sha"],self.git("rev-parse","HEAD"))
                prepare.assert_called_once_with(selected)

    def test_wrong_merge_tree_and_unauthorized_pr_fail_closed(self):
        a=self.proposal("7.1.5")
        wrong=self.git("commit-tree",self.git("rev-parse",self.main+"^{tree}"),
                       "-p",self.main,"-p",a["head"],"-m","wrong tree")
        base,accepted,deferred=workspace.assemble_base(self.root,self.main,{"7.1.5":dict(a,merge=wrong)},set())
        self.assertEqual(self.main,base)
        self.assertEqual({},accepted)
        self.assertIn("merge tree does not match",deferred["7.1.5"])
        b=self.proposal("8.1.3",other="8.1.2")
        base,accepted,deferred=workspace.assemble_base(self.root,self.main,{"7.1.5":a,"8.1.3":b},set())
        self.assertEqual({"7.1.5":a},accepted)
        self.assertEqual({"8.1.3"},set(deferred))
        self.assertFalse(scope.version_recipe_changed("7.1.5",a["merge"],base,self.root))
        self.assertEqual(self.main,self.git("rev-parse","HEAD"))

    def test_conflicting_pr_blobs_are_not_silently_overwritten(self):
        a=self.proposal("8.1.3",patch_path="8.x/shared.patch")
        b=self.proposal("8.1.2",patch_path="8.x/shared.patch",text=PATCH.replace("changed","different"))
        c=self.proposal("7.1.5")
        base,accepted,deferred=workspace.assemble_base(self.root,self.main,{"8.1.3":a,"8.1.2":b,"7.1.5":c},set())
        self.assertEqual({"7.1.5":c},accepted)
        self.assertEqual({"8.1.3","8.1.2"},set(deferred))
        self.assertTrue(all("Conflicting collected PR paths" in v for v in deferred.values()))
        self.assertFalse(scope.version_recipe_changed("7.1.5",c["merge"],base,self.root))
        self.assertEqual("",self.git("status","--porcelain"))


class CollectionBinding(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.directory=self.root/"collect"
        version="8.1.3"
        port,=generate_ports([version],output=self.root/"ports")
        rows=rows_for(version,tree_hash(port),targets=load_targets(),date="2026-12-04")
        self.row=rows[0]
        self.main="a"*40
        plan=plan_builds({"schema":3,"jobs":rows},state=PublishedState(directory=self.root/"data"),force=True)
        request={"yaml":version,"plan_attempt":1,"date":"2026-12-04",
                 "repository_commit":self.main,"production":True,"ref":"","commit":"","sha512":"",
                 "vcpkg_tag":ci_setting("VCPKG_TAG")}
        plan["request"]=request
        self.plan_file=self.directory/"plans/10/1/8.1.3.json"
        self.plan_file.parent.mkdir(parents=True)
        self.plan_file.write_text(json.dumps(plan),encoding="utf-8")
        self.log=self.directory/"logs/10/1/20/job.log"
        self.log.parent.mkdir(parents=True)
        self.log.write_text("FFmpeg source build error",encoding="utf-8")
        src={"run_id":10,"run_attempt":1,"worker_attempt":1,"plan_attempt":1,
             "head_sha":self.main,"request":request,
             "plan":"plans/10/1/8.1.3.json","plan_sha256":self.hash(self.plan_file),
             "plan_artifact":{"name":"ffbuild-plans-a1","id":99,"digest":"b"*64}}
        self.incident={"yaml":version,"pr":None,"repairable":True,"successful":[],
            "jobs":[{"source":src,"row":self.row,"job_id":20,"repairable":True,"conclusion":"failure",
                "job":{"id":20,"name":"build / ffbuild-"+self.row["id"],"conclusion":"failure"},
                "logs":[{"path":"logs/10/1/20/job.log","sha256":self.hash(self.log)}]}]}
        self.index=self.directory/"collect.json"
        self.collection={"schema":1,"main":self.main,"incidents":[self.incident],
                         "main_deferred":False,"deferred_versions":[]}
        self.write_index()

    @staticmethod
    def hash(file):
        return hashlib.sha256(file.read_bytes()).hexdigest()

    def write_index(self):
        self.index.write_text(json.dumps(self.collection),encoding="utf-8")
        return self.hash(self.index)

    def test_plan_and_full_log_bound_by_trusted_index(self):
        digest=self.hash(self.index)
        self.assertEqual(self.collection,workspace.read_collection(self.directory,digest))
        self.log.write_text("changed")
        with self.assertRaisesRegex(ValueError,"log digest"):
            workspace.read_collection(self.directory,digest)
        self.log.write_text("FFmpeg source build error",encoding="utf-8")
        self.plan_file.write_text(self.plan_file.read_text()+" ")
        with self.assertRaisesRegex(ValueError,"exact Plan"):
            workspace.read_collection(self.directory,digest)
        with self.assertRaisesRegex(ValueError,"Collection digest"):
            workspace.read_collection(self.directory,"b"*64)

    def test_job_row_and_path_must_match_plan(self):
        self.incident["jobs"][0]["row"]=dict(self.row,recipe_hash="c"*64)
        with self.assertRaisesRegex(ValueError,"exact Plan"):
            workspace.read_collection(self.directory,self.write_index())
        self.incident["jobs"][0]["row"]=self.row
        self.incident["jobs"][0]["logs"][0]["path"]="logs/10/1/21/job.log"
        with self.assertRaisesRegex(ValueError,"Log differs"):
            workspace.read_collection(self.directory,self.write_index())


if __name__=="__main__":
    unittest.main()

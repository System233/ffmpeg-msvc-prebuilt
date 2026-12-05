"""Real Git projections preserve the Agent's commits and PR ownership."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from ffbuild.autoheal.scope import authorization

import yaml
from ffbuild.autoheal import projection, scope, series, workspace
import test_autoheal_workspace as fixture
from test_autoheal_workspace import PATCH

REPO = "example/ffmpeg"


class ProjectionTests(unittest.TestCase):
    setUp=fixture.SharedBaseline.setUp
    git=fixture.SharedBaseline.git
    write=fixture.SharedBaseline.write
    proposal=fixture.SharedBaseline.proposal

    def context(self, base, targets):
        return {"main":self.main,"base_sha":base,"targets":{
            version:{"pr":pr,"allow_new":new} for version,pr,new in targets}}

    def pr(self,number,version,source,*,new=False,labels=None):
        return {"number":number,"state":"open","user":{"login":"ffmpeg-dev[bot]"},
                "base":{"ref":"main","sha":self.main},
                "head":{"repo":{"full_name":REPO},"sha":source["head"],
                        "ref":f"auto/ffmpeg-{version}" if new else f"autoheal/{version}/0123456789abcdef"},
                "labels":[{"name":"version:"+v} for v in (labels or [version])]}

    def commit_fix(self,version,*,patch=None,create=False,new=False):
        file=self.root/"ffmpeg"/(version+".yaml")
        doc=yaml.safe_load(file.read_text(encoding="utf-8"))
        if patch:
            if create:
                path=self.root/"patches"/patch
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_text(PATCH,encoding="utf-8")
            doc["patches"]=[*doc.get("patches",[]),patch]
            self.write(version,doc)
        else:
            file.write_text(file.read_text()+"\n# corrected\n",encoding="utf-8")
        self.git("add",".")
        subject=f"feat(ffmpeg): add {version}" if new else f"fix({version}): correct compiler constraint"
        self.git("commit","-qm",subject,"-m","Actual native diagnosis and correction.")
        return self.git("rev-parse","HEAD")

    def check_projection(self, context):
        head=self.git("rev-parse","HEAD")
        manifest=series.binding(self.root,context["base_sha"],head,authorization(context))
        refs=self.git("show-ref")
        result=projection.project(self.root,context,manifest,repo=REPO)
        self.assertEqual(head,self.git("rev-parse","HEAD"))
        self.assertEqual(refs,self.git("show-ref"))
        self.assertEqual("",self.git("status","--porcelain"))
        for d in result["deliveries"]:
            self.assertEqual(d["commits"],scope.check_series(self.main,d["head"],d["scope"],self.root))
            for entry in d["commits"]:
                src=d["origins"][entry["target"]]
                # All author/committer/message bytes survive projection.
                raw=lambda rev:subprocess.check_output(["git","cat-file","commit",rev],cwd=self.root)
                self.assertEqual(raw(src).split(b"\n",2)[2],raw(entry["commit"]).split(b"\n",2)[2])
                self.assertFalse(scope.version_recipe_changed(entry["target"],head,d["head"],self.root))
        return result

    def test_stable_batch_preserves_original_commit_order_and_shared_patch(self):
        self.git("checkout","--detach",self.main)
        first=self.commit_fix("7.1.5",patch="7.x/shared.patch",create=True)
        second=self.commit_fix("8.1.3",patch="7.x/shared.patch")
        data=self.context(self.main,[("7.1.5",None,False),("8.1.3",None,False)])
        result=self.check_projection(data)
        self.assertEqual({},result["deferred"])
        batch,=result["deliveries"]
        self.assertEqual("stable",batch["destination"])
        self.assertEqual(second,batch["head"])
        self.assertEqual([first,second],[e["commit"] for e in batch["commits"]])

    def test_separate_pr_and_production_have_exact_independent_trees(self):
        original=self.proposal("7.1.5")
        pr=self.pr(42,"7.1.5",original)
        base,_,_=workspace.assemble_base(self.root,self.main,{"7.1.5":original},{"8.1.3"})
        self.git("checkout","--detach",base)
        one=self.commit_fix("7.1.5",patch="7.x/fix.patch",create=True)
        two=self.commit_fix("8.1.3",patch="8.x/fix.patch",create=True)
        data=self.context(base,[("7.1.5",pr,False),("8.1.3",None,False)])
        result=self.check_projection(data)
        self.assertEqual({},result["deferred"])
        self.assertEqual(["pr-42","stable"],[d["destination"] for d in result["deliveries"]])
        for d,version,source in zip(result["deliveries"],["7.1.5","8.1.3"],[one,two]):
            self.assertEqual({version:source},d["origins"])
            self.assertNotEqual(source,d["head"])
            self.assertEqual([version],[e["target"] for e in d["commits"]])
        self.assertFalse(scope.version_recipe_changed("7.1.5",self.main,result["deliveries"][1]["head"],self.root))

    def test_cross_pr_dependency_only_defers_dependent_destination(self):
        original=self.proposal("7.1.5")
        pr=self.pr(42,"7.1.5",original)
        base,_,_=workspace.assemble_base(self.root,self.main,{"7.1.5":original},{"8.1.3"})
        self.git("checkout","--detach",base)
        self.commit_fix("7.1.5",patch="7.x/shared.patch",create=True)
        self.commit_fix("8.1.3",patch="7.x/shared.patch")
        result=self.check_projection(self.context(base,[("7.1.5",pr,False),("8.1.3",None,False)]))
        self.assertEqual(["pr-42"],[d["destination"] for d in result["deliveries"]])
        self.assertIn("Cross-destination",result["deferred"]["stable"]["reason"])

    def test_new_version_proposal_becomes_one_agent_authored_add_commit(self):
        version="8.1.4"
        self.git("checkout","--detach",self.main)
        self.write(version,{"extends":"8.1","source":{"method":"git","repo":"ffmpeg/ffmpeg",
                              "ref":"n"+version,"sha512":"c"*128},"patches":[]})
        self.git("add",".")
        self.git("commit","-qm",f"feat(ffmpeg): propose {version} build spec")
        head=self.git("rev-parse","HEAD")
        merge=self.git("commit-tree",self.git("rev-parse","HEAD^{tree}"),"-p",self.main,"-p",head,"-m","fixture merge")
        self.git("checkout","main")
        original={"head":head,"merge":merge,"allow_new":True}
        pr=self.pr(44,version,original,new=True)
        base,_,_=workspace.assemble_base(self.root,self.main,{version:original},set())
        self.git("checkout","--detach",base)
        agent=self.commit_fix(version,patch="8.x/new.patch",create=True,new=True)
        result=self.check_projection(self.context(base,[(version,pr,True)]))
        self.assertEqual({},result["deferred"])
        delivery,=result["deliveries"]
        self.assertEqual({version:agent},delivery["origins"])
        self.assertEqual([f"feat(ffmpeg): add {version}"],[e["subject"] for e in delivery["commits"]])
        self.assertEqual(1,len(self.git("rev-list",self.main+".."+delivery["head"]).splitlines()))

    def test_existing_batch_keeps_unrepaired_sibling_commit(self):
        self.git("checkout","--detach",self.main)
        self.commit_fix("7.1.5",patch="7.x/original.patch",create=True)
        sibling=self.commit_fix("8.1.3",patch="8.x/original.patch",create=True)
        old_head=self.git("rev-parse","HEAD")
        merge=self.git("commit-tree",self.git("rev-parse","HEAD^{tree}"),"-p",self.main,"-p",old_head,"-m","fixture merge")
        self.git("checkout","main")
        original={"head":old_head,"merge":merge,"allow_new":False,"scope":{"7.1.5":False,"8.1.3":False}}
        pr=self.pr(42,"7.1.5",original,labels=["7.1.5","8.1.3"])
        pr["head"]["ref"]="autoheal/batch/0123456789abcdef"
        base,_,_=workspace.assemble_base(self.root,self.main,{"7.1.5":original},set())
        self.git("checkout","--detach",base)
        fix=self.commit_fix("7.1.5",patch="7.x/final.patch",create=True)
        result=self.check_projection(self.context(base,[("7.1.5",pr,False)]))
        self.assertEqual({},result["deferred"])
        delivery,=result["deliveries"]
        self.assertEqual({"7.1.5":fix,"8.1.3":sibling},delivery["origins"])
        self.assertEqual(["7.1.5"],delivery["completed"])
        self.assertEqual(2,len(delivery["commits"]))


if __name__=="__main__":
    unittest.main()

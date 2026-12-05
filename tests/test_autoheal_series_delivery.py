"""Delivery uses exact independently approved objects, with no candidate execution."""
from __future__ import annotations
import json
import os
import subprocess
import unittest
from pathlib import Path
from ffbuild.autoheal.scope import authorization
from unittest.mock import patch

from ffbuild.autoheal import delivery as writer, projection, series
import test_autoheal_projection as fixture

REPO=fixture.REPO
REVIEW={"decision":"approve","summary":"Exact source correction reviewed.","findings":[],"limitations":[]}


class DeliveryTests(unittest.TestCase):
    setUp=fixture.ProjectionTests.setUp
    git=fixture.ProjectionTests.git
    write=fixture.ProjectionTests.write
    commit_fix=fixture.ProjectionTests.commit_fix
    context=fixture.ProjectionTests.context

    def candidate(self):
        self.git("checkout","--detach",self.main)
        self.commit_fix("7.1.5",patch="7.x/approved.patch",create=True)
        self.commit_fix("8.1.3",patch="7.x/approved.patch")
        head=self.git("rev-parse","HEAD")
        workspace=self.context(self.main,[("7.1.5",None,False),("8.1.3",None,False)])
        manifest=series.binding(self.root,self.main,head,authorization(workspace))
        delivery,=projection.project(self.root,workspace,manifest,repo=REPO)["deliveries"]
        group={"delivery":delivery,"reviews":[dict(target=e["target"],commit=e["commit"],
                 delta_sha256=e["delta_sha256"],verdict=REVIEW,response_id="review") for e in delivery["commits"]]}
        record={"schema":1,"kind":"repair","audit_run":123,"audit_attempt":1,"model":"fixture","binding":{"main":self.main},
                "approved":[group],"rejected":[]}
        remote=Path(self.tmp.name)/"origin.git"
        subprocess.run(["git","init","--bare","-q",str(remote)],check=True)
        self.git("remote","add","origin",str(remote))
        self.git("push","origin",self.main+":refs/heads/main")
        return group,record

    def test_delivery_pushes_only_exact_approved_commits_and_all_labels(self):
        group,record=self.candidate()
        branch=writer.branch_for(group["delivery"],record)
        head=group["delivery"]["head"]
        with patch.object(writer.github,"repository",return_value=REPO), \
             patch.object(writer,"main_head",return_value=self.main), \
             patch.object(writer.github,"collection",return_value=[]), \
             patch.object(writer,"ensure_label",side_effect=lambda v:"version:"+v), \
             patch.object(writer,"run") as gh:
            writer._deliver_group(self.root,group,record)
            self.assertEqual(head,self.git("ls-remote","origin","refs/heads/"+branch).split()[0])
            args=gh.call_args.args
            self.assertEqual(("gh","pr","create"),args[:3])
            self.assertIn("version:7.1.5",args)
            self.assertIn("version:8.1.3",args)
            # Recover an already pushed branch only when its head is identical.
            writer._deliver_group(self.root,group,record)
            self.assertEqual(head,self.git("ls-remote","origin","refs/heads/"+branch).split()[0])
            self.assertEqual(2,gh.call_count)
            self.git("push","--force","origin",self.main+":refs/heads/"+branch)
            with self.assertRaisesRegex(ValueError,"leased head"):
                writer._deliver_group(self.root,group,record)
            self.assertEqual(2,gh.call_count)

    def test_approval_requires_real_audit_producer_and_exact_pr_head(self):
        group,record=self.candidate()
        delivery=group["delivery"]
        branch=writer.branch_for(delivery,record)
        self.git("push","origin",delivery["head"]+":refs/heads/"+branch)
        pr={"number":42,"user":{"login":"ffmpeg-dev[bot]"},"state":"open",
            "base":{"ref":"main","sha":self.main},
            "head":{"repo":{"full_name":REPO},"ref":branch,"sha":delivery["head"]},
            "labels":[{"name":"version:"+v} for v in delivery["scope"]]}
        with patch.object(writer.github,"repository",return_value=REPO):
            pr["body"]=writer.body_for(group,record)
            def download(run,name,directory):
                (directory/"audit.json").write_text(json.dumps(record),encoding="utf-8")
            workflow={"path":".github/workflows/auto-heal.yml","head_branch":"main",
                      "head_repository":{"full_name":REPO},"repository":{"full_name":REPO},"event":"workflow_run"}
            jobs=[{"name":"audit","conclusion":"success","started_at":"2026-12-04T01:00:00Z"}]
            artifact={"name":"autoheal-audit-a1","id":1,"digest":"a"*64,"expired":False,"created_at":"2026-12-04T01:10:00Z"}
            with patch.object(writer.github,"run_data",return_value=(workflow,1,jobs,[artifact])) as runs, \
                 patch.object(writer.github,"download_artifact",side_effect=download):
                self.assertEqual((record,group),writer.approved_for_pr(pr,self.root))
                with self.assertRaisesRegex(ValueError,"not the independently approved"):
                    writer.approved_for_pr(dict(pr,head=dict(pr["head"],sha="a"*40)),self.root)
                # Main can advance through an unrelated version; the prior
                # approval is valid only for the exact deterministic replay.
                self.git("checkout","main")
                self.commit_fix("6.1.6",patch="6.x/refresh.patch",create=True)
                current=self.git("rev-parse","HEAD")
                self.git("push","origin","main")
                from ffbuild.autoheal.projection import rebase_exact
                rebased=rebase_exact(self.root,self.main,delivery["head"],current,delivery["scope"])
                self.git("push","--force","origin",rebased+":refs/heads/"+branch)
                fresh=dict(pr,head=dict(pr["head"],sha=rebased),base=dict(pr["base"],sha=current))
                self.assertEqual((record,group),writer.approved_for_pr(fresh,self.root))
                runs.return_value=(dict(workflow,path=".github/workflows/validate.yml"),1,jobs,[artifact])
                with self.assertRaisesRegex(ValueError,"Untrusted"):
                    writer.approved_for_pr(pr,self.root)

    def test_existing_pr_update_uses_exact_lease(self):
        group,record=self.candidate()
        destination=group["delivery"]
        head=destination["head"]
        branch=writer.branch_for(destination,record)
        old=self.git("commit-tree",head+"^{tree}","-p",self.main,"-m","Previous proposal")
        self.git("push","origin",old+":refs/heads/"+branch)
        pr={"number":42,"state":"open","user":{"login":"ffmpeg-dev[bot]"},
            "base":{"ref":"main","sha":self.main},
            "head":{"repo":{"full_name":REPO},"ref":branch,"sha":old},
            "labels":[{"name":"version:"+v} for v in destination["scope"]]}
        destination["pr"]=pr
        with patch.object(writer.github,"repository",return_value=REPO), \
             patch.object(writer,"main_head",return_value=self.main), \
             patch.object(writer.github,"collection",return_value=[pr]), \
             patch.object(writer.github,"api",return_value=pr), \
             patch.object(writer,"run") as gh:
            writer._deliver_group(self.root,group,record)
            self.assertEqual(head,self.git("ls-remote","origin","refs/heads/"+branch).split()[0])
            self.assertEqual(("gh","pr","edit"),gh.call_args.args[:3])
            self.git("push","--force","origin",self.main+":refs/heads/"+branch)
            with self.assertRaisesRegex(ValueError,"leased head"):
                writer._deliver_group(self.root,group,record)
            self.assertEqual(1,gh.call_count)

    def test_stale_main_never_pushes_or_edits(self):
        group,record=self.candidate()
        with patch.object(writer,"main_head",return_value="a"*40),patch.object(writer,"run") as gh:
            with self.assertRaisesRegex(ValueError,"Main moved"):
                writer._deliver_group(self.root,group,record)
            gh.assert_not_called()


class MergeGate(unittest.TestCase):
    def test_strict_protection_is_required(self):
        settings={"allow_rebase_merge":True}
        rules={"required_status_checks":{"strict":True,"checks":[{"context":"all-checks-passed","app_id":15368}]},
               "enforce_admins":{"enabled":True}}
        with patch.object(writer.github,"repository",return_value=REPO), \
             patch.object(writer.github,"api",side_effect=[rules,settings]):
            self.assertTrue(writer._strict_merge_protection())
        for bad in (dict(rules,enforce_admins={"enabled":False}),
                    dict(rules,required_status_checks={"strict":False,"checks":rules["required_status_checks"]["checks"]}),
                    dict(rules,required_status_checks={"strict":True,"checks":[{"context":"all-checks-passed","app_id":None}]})):
            with patch.object(writer.github,"repository",return_value=REPO), \
                 patch.object(writer.github,"api",side_effect=[bad,settings]):
                self.assertFalse(writer._strict_merge_protection())

    def test_writer_uses_rebase_and_exact_head_with_gate_identity(self):
        base,head="a"*40,"b"*40
        identity={"pr":42,"base":base,"head":head,"scope":{"7.1.5":False},"run":123,"attempt":1}
        pr={"number":42,"state":"open","user":{"login":"ffmpeg-dev[bot]"},
            "base":{"ref":"main","sha":base},
            "head":{"ref":"autoheal/batch/0123456789abcdef","sha":head,"repo":{"full_name":REPO}},
            "labels":[{"name":"version:7.1.5"}]}
        with patch.object(writer.github,"repository",return_value=REPO), \
             patch.object(writer,"main_head",return_value=base), \
             patch.object(writer,"git_text",return_value=base), \
             patch.object(writer,"_strict_merge_protection",return_value=True), \
             patch("ffbuild.autoheal.collect.discover",return_value=([],{},[({},pr)])), \
             patch.object(writer,"_accepted_pr",return_value=identity), \
             patch.object(writer.github,"api",return_value=pr), \
             patch.dict(os.environ,{"FFBUILD_MERGE_TOKEN":"fixture-only"}), \
             patch.object(writer,"run") as run:
            gate=writer.merge_current(check=True)
            self.assertEqual(identity,json.loads(gate["identity"]))
            run.assert_not_called()
            writer.merge_current(expected=identity)
            self.assertIn("--rebase",run.call_args.args)
            self.assertNotIn("--squash",run.call_args.args)
            self.assertEqual(head,run.call_args.args[-1])
            with self.assertRaisesRegex(ValueError,"authorization changed"):
                writer.merge_current(expected=dict(identity,head="c"*40))


if __name__=="__main__":
    unittest.main()

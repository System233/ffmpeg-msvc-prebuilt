"""Real Git refresh and promotion checks; network and native workers are fixtures."""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from ffbuild.autoheal.projection import rebase_exact
from ffbuild.autoheal.scope import authorization
from ffbuild.identity import file_sha256
from unittest.mock import patch, Mock

from ffbuild.autoheal import audit, delivery, projection, promotion, refresh, scope, series
from ffbuild.recipe_plan import make_version_plan
from ffbuild.targets import load_targets
from ffbuild.state import PublishedState
from ffbuild.acceptance import target_identity
from ffbuild.worker_reuse import apply_reuse
import test_autoheal_projection as fixture

REPO=fixture.REPO
PIN={"ref":"n9.2-dev-1234-gabcdef0","commit":"a"*40,"sha512":"b"*128}


class RefreshTests(unittest.TestCase):
    setUp=fixture.ProjectionTests.setUp
    git=fixture.ProjectionTests.git
    write=fixture.ProjectionTests.write
    commit_fix=fixture.ProjectionTests.commit_fix

    def test_two_version_refresh_preserves_exact_deltas_and_metadata(self):
        self.git("checkout","--detach",self.main)
        self.commit_fix("7.1.5",patch="7.x/shared.patch",create=True)
        head=self.commit_fix("8.1.3",patch="7.x/shared.patch")
        authorized={"7.1.5":False,"8.1.3":False}
        original=scope.check_series(self.main,head,authorized,self.root)
        self.git("checkout","main")
        self.commit_fix("6.1.6",patch="6.x/unrelated.patch",create=True)
        current=self.git("rev-parse","HEAD")
        refs=self.git("show-ref")
        result=rebase_exact(self.root,self.main,head,current,authorized)
        self.assertEqual(result,rebase_exact(self.root,self.main,head,current,authorized))
        self.assertEqual(current,self.git("rev-parse","HEAD"))
        self.assertEqual(refs,self.git("show-ref"))
        entries=scope.check_series(current,result,authorized,self.root)
        self.assertEqual([e["delta_sha256"] for e in original],[e["delta_sha256"] for e in entries])
        for before,after in zip(original,entries):
            self.assertEqual(self.git("show","-s","--format=%B",before["commit"]),
                             self.git("show","-s","--format=%B",after["commit"]))
        self.assertFalse(scope.version_recipe_changed("6.1.6",current,result,self.root))
        self.assertEqual("",self.git("status","--porcelain"))

    def test_refuses_changed_inherited_recipe_or_control_plane(self):
        self.git("checkout","--detach",self.main)
        head=self.commit_fix("7.1.5",patch="7.x/fix.patch",create=True)
        self.git("checkout","main")
        self.write("7.1",{"extends":"base","build":{"base_options":["--enable-pic"]}})
        self.git("add",".")
        self.git("commit","-qm","Change inherited recipe")
        with self.assertRaisesRegex(ValueError,"effective recipe differs"):
            rebase_exact(self.root,self.main,head,self.git("rev-parse","HEAD"),{"7.1.5":False})
        (self.root/"scripts").mkdir()
        (self.root/"scripts/tool.py").write_text("# changed")
        self.git("add",".")
        self.git("commit","-qm","Change trusted tools")
        with self.assertRaisesRegex(ValueError,"contract changed"):
            rebase_exact(self.root,self.main,head,self.git("rev-parse","HEAD"),{"7.1.5":False})

    def test_refresh_scanner_preserves_proposal_commit(self):
        self.git("checkout","--detach",self.main)
        self.write("8.1.4",{"extends":"8.1","source":{"method":"git","repo":"ffmpeg/ffmpeg",
                    "ref":"n"+chr(36)+"{VERSION}","sha512":"a"*128}})
        self.git("add",".")
        self.git("commit","-qm","feat(ffmpeg): propose 8.1.4 build spec")
        proposal=self.git("rev-parse","HEAD")
        self.git("checkout","main")
        self.commit_fix("6.1.6",patch="6.x/other.patch",create=True)
        main=self.git("rev-parse","HEAD")
        new=rebase_exact(self.root,self.main,proposal,main,{"8.1.4":True},scanner=True)
        self.assertEqual(main,self.git("rev-parse",new+"^"))
        self.assertEqual(self.git("show","-s","--format=%B",proposal),self.git("show","-s","--format=%B",new))
        self.assertEqual(["ffmpeg/8.1.4.yaml"],scope.check_pr({"8.1.4":True},main,new,self.root))


class FreshReviewTests(unittest.TestCase):
    setUp=fixture.ProjectionTests.setUp
    git=fixture.ProjectionTests.git
    write=fixture.ProjectionTests.write
    commit_fix=fixture.ProjectionTests.commit_fix
    context=fixture.ProjectionTests.context
    verdict={"decision":"approve","summary":"Reviewed exact refreshed delta and current policy.",
             "findings":[],"limitations":[]}

    def proposal(self, *, changed=True):
        self.git("checkout","--detach",self.main)
        head=self.commit_fix("7.1.5",patch="7.x/repair.patch",create=True)
        workspace=self.context(self.main,[("7.1.5",None,False)])
        manifest=series.binding(self.root,self.main,head,authorization(workspace))
        group,=projection.project(self.root,workspace,manifest,repo=REPO)["deliveries"]
        old_group={"delivery":group,"reviews":[{"target":e["target"],"commit":e["commit"],
            "delta_sha256":e["delta_sha256"],"verdict":self.verdict,"response_id":"prior-review"}
            for e in group["commits"]]}
        old_record={"schema":1,"kind":"repair","audit_run":123,"audit_attempt":1,"model":"fixture",
                    "binding":{"main":self.main,"source_snapshots":{"7.1.5":{}}},
                    "approved":[old_group],"rejected":[]}
        branch=delivery.branch_for(group,old_record)
        remote=Path(self.tmp.name)/"origin.git"
        subprocess.run(["git","init","--bare","-q",str(remote)],check=True)
        self.git("remote","add","origin",str(remote))
        self.git("push","origin",head+":refs/heads/"+branch)
        self.git("checkout","main")
        if changed:
            self.write("7.1",{"extends":"base","build":{"base_options":["--enable-pic"]}})
            self.git("add",".")
            self.git("commit","-qm","Change inherited recipe")
        else:
            self.commit_fix("6.1.6",patch="6.x/unrelated.patch",create=True)
        main=self.git("rev-parse","HEAD")
        self.git("push","origin","main")
        pr={"number":42,"state":"open","user":{"login":"ffmpeg-dev[bot]"},
            "head":{"repo":{"full_name":REPO},"ref":branch,"sha":head},
            "base":{"ref":"main","sha":main},"labels":[{"name":"version:7.1.5"}]}
        with patch.object(delivery.github,"repository",return_value=REPO):
            pr["body"]=delivery.body_for(old_group,old_record)
        return main,pr,old_record,old_group

    def test_changed_recipe_gets_new_audit_before_exact_leased_delivery(self):
        main,pr,prior,prior_group=self.proposal()
        out=Path(self.tmp.name)/"refresh"
        def review(config,prompt,context):
            value=json.loads(prompt)
            self.assertEqual("refresh",value["review_context"]["kind"])
            self.assertEqual(["7.1.5"],value["review_context"]["changed_recipes"])
            self.assertEqual([],value["local_feedback_untrusted"])
            self.assertEqual("pending",value["full_pr_ci"])
            return self.verdict,"fresh-review"
        def command(*args,**kwargs):
            if args[:3]==("gh","pr","edit"):
                body=Path(args[args.index("--body-file")+1]).read_text(encoding="utf-8")
                self.assertIn("Independent refresh audit",body)
            return ""
        with patch.object(delivery,"main_head",return_value=main), \
             patch.object(delivery.github,"repository",return_value=REPO), \
             patch("ffbuild.autoheal.collect.discover",return_value=([],{},[({},pr)])), \
             patch.object(delivery,"approved_for_pr",return_value=(prior,prior_group)), \
             patch.object(audit,"api_config",return_value=Mock(model="fixture")), \
             patch.object(audit,"review",side_effect=review) as model, \
             patch.dict(os.environ,{"GITHUB_RUN_ID":"456","GITHUB_RUN_ATTEMPT":"1","FFBUILD_REFRESH_TOKEN":"fixture-only"}), \
             patch.object(delivery.github,"api",return_value=pr), \
             patch.object(delivery.github,"collection",return_value=[pr]), \
             patch.object(delivery,"run",side_effect=command) as writer:
            record=refresh.review_current(self.root,out)
            model.assert_called_once()
            self.assertEqual([],record["rejected"])
            self.assertEqual([],record["exact"])
            group,=record["approved"]
            digest=file_sha256(out/"audit.json",audit.MAX_RECORD)
            self.assertEqual(record,refresh.verify_current(self.root,out,digest))
            writer.assert_not_called()
            # Rehashing an altered record does not authorize a different Git head.
            tampered=json.loads(json.dumps(record))
            tampered["approved"][0]["delivery"]["tree"]="f"*40
            (out/"audit.json").write_text(json.dumps(tampered),encoding="utf-8")
            with self.assertRaisesRegex(ValueError,"reconstructed"):
                refresh.verify_current(self.root,out,file_sha256(out/"audit.json",audit.MAX_RECORD))
            audit.write_record(out,record)
            digest=file_sha256(out/"audit.json",audit.MAX_RECORD)
            refresh.deliver_current(self.root,out,digest)
            self.assertEqual(group["delivery"]["head"],self.git("ls-remote","origin",
                "refs/heads/"+pr["head"]["ref"]).split()[0])
        fresh=dict(pr,head=dict(pr["head"],sha=group["delivery"]["head"]))
        with patch.object(delivery.github,"repository",return_value=REPO):
            fresh["body"]=delivery.body_for(group,record)
            def run_data(run_id,attempt,**kwargs):
                kind="refresh" if run_id==456 else "repair"
                job="refresh-audit" if kind=="refresh" else "audit"
                name=f"autoheal-refresh-audit-a{attempt}" if kind=="refresh" else f"autoheal-audit-a{attempt}"
                return ({"path":".github/workflows/auto-heal.yml","head_branch":"main",
                         "event":"workflow_run","repository":{"full_name":REPO},"head_repository":{"full_name":REPO}},
                        attempt,[{"name":job,"conclusion":"success","started_at":"2026-12-04T01:00:00Z"}],
                        [{"name":name,"id":run_id,"digest":"a"*64,"created_at":"2026-12-04T01:10:00Z"}])
            def download(run_id,name,directory):
                (directory/"audit.json").write_text(json.dumps(record if run_id==456 else prior),encoding="utf-8")
            with patch.object(delivery.github,"run_data",side_effect=run_data), \
                 patch.object(delivery.github,"download_artifact",side_effect=download):
                self.assertEqual((record,group),delivery.approved_for_pr(fresh,self.root))
                # Recovery from the body-edit / leased-push interruption:
                # an old head with the new locator retains only its old approval.
                interrupted=dict(pr,body=fresh["body"])
                self.assertEqual((prior,prior_group),delivery.approved_for_pr(interrupted,self.root))

    def test_unchanged_context_does_not_invoke_model(self):
        main,pr,prior,group=self.proposal(changed=False)
        out=Path(self.tmp.name)/"refresh"
        with patch.object(delivery,"main_head",return_value=main), \
             patch.object(delivery.github,"repository",return_value=REPO), \
             patch("ffbuild.autoheal.collect.discover",return_value=([],{},[({},pr)])), \
             patch.object(delivery,"approved_for_pr",return_value=(prior,group)), \
             patch.object(audit,"api_config",side_effect=AssertionError("Exact refresh must not use a model")):
            record=refresh.review_current(self.root,out)
            self.assertEqual([],record["rejected"])
            self.assertEqual([],record["approved"])
            self.assertEqual(1,len(record["exact"]))
            self.assertEqual(record,refresh.verify_current(self.root,out,file_sha256(out/"audit.json",audit.MAX_RECORD)))

class PromotionTests(unittest.TestCase):
    setUp=fixture.ProjectionTests.setUp
    git=fixture.ProjectionTests.git
    write=fixture.ProjectionTests.write
    commit_fix=fixture.ProjectionTests.commit_fix

    def fixture(self):
        from ffbuild.versions import ROOT
        workflow=self.root/".github/workflows/validate.yml"
        workflow.parent.mkdir(parents=True,exist_ok=True)
        workflow.write_bytes((ROOT/".github/workflows/validate.yml").read_bytes())
        self.write("master",{"extends":"base","source":{"method":"git","repo":"ffmpeg/ffmpeg",
                    "ref":chr(36)+"{FFMPEG_REF}","head_ref":"master"}})
        self.git("add",".")
        self.git("commit","-qm","Master baseline")
        base=self.git("rev-parse","HEAD")
        self.git("checkout","--detach",base)
        self.write("master",{"extends":"base","source":{"method":"git","repo":"ffmpeg/ffmpeg",
                    "ref":chr(36)+"{FFMPEG_REF}","head_ref":"master"},"patches":["8.x/base.patch"]})
        self.git("add",".")
        self.git("commit","-qm","fix(master): restore upstream declaration")
        source_head=self.git("rev-parse","HEAD")
        tree=self.git("rev-parse",source_head+"^{tree}")
        merged=self.git("commit-tree",tree,"-p",base,"-m","fix(master): restore upstream declaration")
        synthetic=self.git("commit-tree",tree,"-p",base,"-p",source_head,"-m","Validate merge")
        self.git("checkout","main")
        self.git("reset","--hard",merged)
        self.commit_fix("6.1.6",patch="6.x/unrelated.patch",create=True)
        main=self.git("rev-parse","HEAD")
        pr={"number":42,"state":"closed","merged":True,"merge_commit_sha":merged,
            "head":{"ref":"autoheal/master/0123456789abcdef","sha":source_head,"repo":{"full_name":REPO}},
            "base":{"ref":"main","sha":main},"user":{"login":"ffmpeg-dev[bot]"},
            "labels":[{"name":"version:master"}]}
        record={"binding":{"source_snapshots":{"master":PIN}}}
        group={"delivery":{"base":base}}
        run={"id":123,"run_attempt":1,"head_sha":source_head,"conclusion":"success",
             "pull_requests":[{"number":42}]}
        jobs=[{"name":"all-checks-passed","conclusion":"success","steps":[
            {"name":"Verify complete acceptance matrix","conclusion":"success"}]}]
        plan={"request":dict(PIN,pr_base=base,pr_head=source_head,repository_commit=synthetic),
              "required":[{"source_pin":{"repository":"ffmpeg/ffmpeg","ref":PIN["commit"],"sha512":PIN["sha512"]}}]}
        return main,merged,pr,record,group,run,jobs,plan,synthetic

    def test_exact_merged_source_pin_and_reject_unverified_plan(self):
        main,merged,pr,record,group,run,jobs,plan,synthetic=self.fixture()
        with patch("ffbuild.versions.ROOT",self.root), \
             patch.object(promotion.github,"repository",return_value=REPO), \
             patch.object(promotion.github,"collection",return_value=[pr]), \
             patch.object(promotion.github,"api",return_value=pr), \
             patch.object(delivery,"approved_for_pr",return_value=(record,group)), \
             patch("ffbuild.github.workflow_runs",return_value=[run]), \
             patch("ffbuild.autoheal.collect.read_plans",return_value=(1,{},[],{"master":plan},[],[])), \
             patch("ffbuild.worker_reuse.trusted_pr_run",return_value=(pr,{"master":False})), \
             patch("ffbuild.worker_reuse.pr_plan_commit",return_value=synthetic), \
             patch.object(promotion.github,"run_data",return_value=(run,1,jobs,[])):
            self.assertEqual(PIN,promotion.merged_pin(main,root=self.root))
            plan["request"]["sha512"]="f"*128
            with self.assertRaisesRegex(ValueError,"differs from merged"):
                promotion.merged_pin(main,root=self.root)

    def test_published_repair_does_not_resurrect_old_pin(self):
        main,merged,*_=self.fixture()
        self.git("tag","ffmpeg-master-261204",merged)
        state=Mock()
        state.latest_release.return_value={"variants":[{"yaml":"master","version":"9.2","release_date":"2026-12-04",
                                                        "publication_tag":"ffmpeg-master-261204"}]}
        with patch.object(promotion.github,"collection",side_effect=AssertionError("Already published")):
            self.assertIsNone(promotion.merged_pin(main,root=self.root,state=state))

    def test_current_plan_uses_merged_pin_and_all_exact_workers_without_native_jobs(self):
        root=Path(self.tmp.name)/"plans"
        state=PublishedState(directory=root/"data")
        resolver=Mock(return_value=PIN)
        upstream=Mock(side_effect=AssertionError("Must use accepted repaired pin"))
        plan,_=make_version_plan("master",request={"date":"2026-12-04","repository_commit":"c"*40},
                  targets=load_targets(),state=state,force=False,destination=root,
                  overlays="d"*64,automatic=True,master_resolver=upstream,promotion_resolver=resolver)
        self.assertEqual(PIN,{k:plan["request"][k] for k in PIN})
        self.assertEqual(16,len(plan["jobs"]))
        evidence={target_identity(row):{"record":{"target":target_identity(row),"variant":row["id"]},
                    "release_date":"2026-12-03"} for row in plan["jobs"]}
        apply_reuse(plan,evidence)
        self.assertEqual(16,len(plan["required"]))
        self.assertEqual([],plan["jobs"])
        self.assertEqual(16,len(plan["reuse"]))
        self.assertTrue(plan["publication_required"])
        resolver.assert_called_once_with("c"*40)
        upstream.assert_not_called()


if __name__=="__main__":
    unittest.main()

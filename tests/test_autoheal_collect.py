"""Multi-version collection uses current source identity and latest job evidence."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ffbuild.autoheal import collect as collector
from ffbuild.acceptance import target_identity
from ffbuild.recipe_plan import make_version_plan
from ffbuild.catalog import write_json
from ffbuild.recipe import overlay_identity
from ffbuild.targets import load_targets
from ffbuild.state import PublishedState

SHA = "a"*40
REPO = "example/ffmpeg"


def production(run_id, **changes):
    return dict({"id":run_id, "run_attempt":1, "head_sha":SHA, "head_branch":"main",
                 "name":"Build All", "path":".github/workflows/build-all.yml",
                 "event":"push", "status":"completed", "conclusion":"failure",
                 "repository":{"full_name":REPO},"head_repository":{"full_name":REPO}},
                **changes)


def proposal(number=1, **changes):
    return dict({"number":number,"state":"open","user":{"login":"ffmpeg-dev[bot]"},
                 "labels":[{"name":"version:8.1.3"}],
                 "head":{"ref":"auto/ffmpeg-8.1.3","sha":"b"*40,"repo":{"full_name":REPO}},
                 "base":{"ref":"main","sha":SHA}}, **changes)


def pr_run(pr, **changes):
    return production(20, name="Validate",path=collector.VALIDATE_WORKFLOW,
                      event="pull_request",head_branch=pr["head"]["ref"],
                      head_sha=pr["head"]["sha"],pull_requests=[{"number":pr["number"]}],
                      **changes)


class CollectLifecycle(unittest.TestCase):
    def test_current_recipe_reconstruction_does_not_require_a_planner_or_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            request={"date":"2026-12-04","ref":"n9.1-1-gaaaaaaa",
                     "commit":"a"*40,"sha512":"b"*128}
            plan,_=make_version_plan("master",request=request,targets=load_targets(),
                state=PublishedState(directory=root/"data"),force=True,
                destination=root/"planned",overlays=overlay_identity())
            with patch("ffbuild.recipe_plan.make_version_plan",side_effect=AssertionError("planner")), \
                 patch("ffbuild.state.PublishedState",side_effect=AssertionError("catalog")):
                actual=collector.current_targets("master",request,root/"compiled")
            self.assertEqual({target_identity(r):r for r in plan["required"]},actual)

    def test_discovery_ignores_stale_pr_and_active_latest_head(self):
        pr = proposal()
        stale = pr_run(pr)
        stale["head_sha"] = "c"*40
        active = pr_run(pr,status="in_progress")
        def runs(path, **kwargs):
            return [active,stale] if path == collector.VALIDATE_WORKFLOW else []
        with patch.object(collector.github,"repository",return_value=REPO), \
             patch.object(collector.github,"collection",return_value=[pr,proposal(2,state="closed")]), \
             patch.object(collector.github,"workflow_runs",side_effect=runs):
            self.assertEqual(([],{"8.1.3":[pr]},[]),collector.discover())

    def test_multiple_open_prs_for_same_version_are_not_selected(self):
        first=proposal()
        second=proposal(2)
        second["head"]=dict(first["head"],ref="autoheal/8.1.3/0123456789abcdef",sha="c"*40)
        def runs(path, **kwargs):
            return [pr_run(first)] if path == collector.VALIDATE_WORKFLOW and kwargs.get("head_sha")==first["head"]["sha"] else []
        with patch.object(collector.github,"repository",return_value=REPO), \
             patch.object(collector.github,"collection",return_value=[first,second]), \
             patch.object(collector.github,"workflow_runs",side_effect=runs):
            _,opened,proposals=collector.discover()
            self.assertEqual(2,len(opened["8.1.3"]))
            self.assertEqual([],proposals)

    def test_pr_authentication_requires_current_main_and_same_repo(self):
        pr = proposal()
        run = pr_run(pr)
        with patch.object(collector.github,"repository",return_value=REPO):
            self.assertEqual({"8.1.3":True},collector.pr_authorized(run,pr,SHA))
            self.assertIsNone(collector.pr_authorized(run,pr,"c"*40))
            self.assertIsNone(collector.pr_authorized(dict(run,head_sha="c"*40),pr,SHA))
            self.assertIsNone(collector.pr_authorized(dict(run,head_repository={"full_name":"fork/ffmpeg"}),pr,SHA))
            self.assertIsNone(collector.pr_authorized(run,dict(pr,state="closed"),SHA))

    def test_one_plan_download_for_multiple_versions_and_retry_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            plan_root=root/"shared"
            state=PublishedState(directory=root/"data")
            plans={}
            for version in ("7.1.5","8.1.3"):
                request={"yaml":version,"date":"2026-12-04","repository_commit":SHA,
                         "production":True,"plan_attempt":1}
                plan,_=make_version_plan(version,request=request,targets=load_targets(),state=state,
                         force=True,destination=plan_root,overlays=overlay_identity())
                plans[version]=plan
                write_json(plan_root/"versions"/version/"ffbuild-plan.json",plan)
            def download(run_id,name,folder):
                import shutil
                self.assertEqual((10,"ffbuild-plans-a1"),(run_id,name))
                shutil.copytree(plan_root,folder,dirs_exist_ok=True)
            failed=plans["7.1.5"]["required"][0]
            ok=plans["8.1.3"]["required"][0]
            def worker(row,conclusion):
                return {"id":1 if row is failed else 2,"name":"build / ffbuild-"+row["id"],
                        "conclusion":conclusion,"started_at":"2026-12-04T01:00:00Z"}
            history=[(1,{},[worker(failed,"failure"),worker(ok,"failure")]),
                     (2,{},[worker(ok,"success")])]
            artifact={"name":"ffbuild-plans-a1"}
            run=production(10,run_attempt=2)
            with patch.object(collector.github,"repository",return_value=REPO), \
                 patch.object(collector.github,"collection",return_value=[artifact]), \
                 patch.object(collector,"plan_artifact",return_value=(1,artifact,history)), \
                 patch.object(collector.github,"download_artifact",side_effect=download) as downloaded:
                loaded=collector.read_plans(run)
                self.assertEqual(plans,loaded[3])
                downloaded.assert_called_once()
            loaded[4].append({"name":f"{ok['id']}-a2","expired":False})
            with patch.object(collector,"trusted_main_run",return_value=True), \
                 patch.object(collector,"read_plans",return_value=loaded), \
                 patch.object(collector,"worker_evidence",return_value={"verified":True}) as verified:
                observations=list(collector.observations(run,None,SHA,{},state,root/"generated"))
                verified.assert_called_once()
                verified.side_effect=ValueError("Expired evidence")
                rejected=list(collector.observations(run,None,SHA,{},state,root/"generated"))
            self.assertEqual(["pending"],[entry["outcome"] for _,_,entry in rejected if entry["row"]==ok])
            self.assertEqual(2,len(observations))
            failures=[entry for _,_,entry in observations if entry["outcome"]=="failure"]
            self.assertEqual([failed],[f["row"] for f in failures])
            self.assertEqual(1,failures[0]["attempt"])
            self.assertEqual(["success"],[entry["outcome"] for _,_,entry in observations if entry["row"]==ok])

    def test_newer_success_suppresses_old_failure_and_keeps_other_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            runs=[production(3),production(2),production(1)]
            row={"yaml":"7.1.5","id":"old"}
            second={"yaml":"8.1.3","id":"other"}
            def failure(run,row):
                return {"outcome":"failure","row":row,"job":{"id":run["id"],"conclusion":"failure"},
                        "attempt":1,"artifacts":[],"generation":1,
                        "plan":{"request":{"yaml":row["yaml"],"repository_commit":SHA}}}
            def observations(run,*args,**kwargs):
                if run["id"]==3:
                    return iter([("7.1.5","first",dict(failure(run,row),outcome="success"))])
                if run["id"]==2:
                    return iter([("8.1.3","second",failure(run,second))])
                return iter([("7.1.5","first",failure(run,row)),
                             ("8.1.3","second",failure(run,second))])
            with patch.object(collector.github,"repository",return_value=REPO), \
                 patch.object(collector.github,"api",return_value={"object":{"sha":SHA}}), \
                 patch.object(collector,"git_text",side_effect=lambda _,*a: SHA if a[0]=="rev-parse" else ""), \
                 patch.object(collector,"discover",return_value=(runs,{},[])), \
                 patch.object(collector,"observations",side_effect=observations), \
                 patch.object(collector,"capture",return_value={"repairable":True,"logs":[]}) as captured:
                result=collector.collect(root/"out",state=Mock())
            self.assertEqual(["8.1.3"],[i["yaml"] for i in result["incidents"]])
            self.assertEqual(2,result["incidents"][0]["jobs"][0]["source"]["run_id"])
            captured.assert_called_once()

    def test_active_plan_defers_only_its_production_versions(self):
        active=production(12,status="in_progress")
        plan={"request":{"yaml":"8.1.3"}}
        with patch.object(collector,"read_plans",return_value=(1,{},[],{"8.1.3":plan},[],[])), \
             patch.object(collector,"production_request",return_value=plan["request"]):
            self.assertEqual((False,{"8.1.3"}),collector.active_scope([active],SHA,[]))
        with patch.object(collector,"read_plans",return_value=None):
            self.assertEqual((True,set()),collector.active_scope([active],SHA,[]))

    def test_newer_master_pin_suppresses_old_snapshot_even_without_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs=[production(2),production(1)]
            def observations(run,*args,**kwargs):
                commit = "b"*40 if run["id"]==2 else "c"*40
                return iter([("master",commit,{"outcome":"pending" if run["id"]==2 else "failure",
                    "plan":{"request":{"yaml":"master","ref":"n9.2-1-g"+commit[:7],"commit":commit,"sha512":"d"*128}}})])
            with patch.object(collector.github,"repository",return_value=REPO), \
                 patch.object(collector.github,"api",return_value={"object":{"sha":SHA}}), \
                 patch.object(collector,"git_text",side_effect=lambda _,*a: SHA if a[0]=="rev-parse" else ""), \
                 patch.object(collector,"discover",return_value=(runs,{},[])), \
                 patch.object(collector,"observations",side_effect=observations), \
                 patch.object(collector,"capture") as captured:
                result=collector.collect(Path(tmp)/"out",state=Mock())
            self.assertEqual([],result["incidents"])
            captured.assert_not_called()

    def test_full_log_capture_and_expired_artifact_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            row={"yaml":"8.1.3","id":"ffmpeg-fixture"}
            job={"id":12,"name":"build / ffbuild-ffmpeg-fixture","conclusion":"failure",
                 "started_at":"2026-12-04T01:00:00Z","steps":[
                     {"name":"Build and test via native vcpkg","conclusion":"failure"}]}
            def job_log(job_id,dest):
                dest.mkdir(parents=True,exist_ok=True)
                file=dest/"job.log"
                file.write_text("libavcodec/a.c: error C1234",encoding="utf-8")
                return file
            with patch.object(collector,"_job_log",side_effect=job_log), \
                 patch.object(collector,"_artifact_logs") as logs:
                result=collector.capture(10,1,row,job,[{"name":"build-logs-a1-8.1.3-ffmpeg-fixture",
                    "expired":True}],root)
                logs.assert_not_called()
            self.assertTrue(result["repairable"])
            self.assertEqual("source_patch",result["classification"])
            self.assertTrue((root/result["logs"][0]["path"]).is_file())


if __name__=="__main__":
    unittest.main()

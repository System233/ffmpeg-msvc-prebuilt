"""The complete PR matrix is verified independently of the scheduled subset."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from ffbuild import acceptance, pr_acceptance, worker_reuse
from ffbuild.planner import plan_builds
from ffbuild.recipe import rows_for
from ffbuild.recipe_plan import workflow_plan
from ffbuild.state import PublishedState
from ffbuild.targets import load_targets
from ffbuild.versions import generate_ports
from native_fixture import release_record, successful_worker

SHA = "a"*40
HEAD = "b"*40
BASE = "c"*40
REPO = "example/ffmpeg"


def pr(**changes):
    return dict({"number":42,"state":"open","merged":False,
        "user":{"login":"ffmpeg-dev[bot]"},"labels":[{"name":"version:8.1.3"}],
        "head":{"ref":"autoheal/8.1.3/0123456789abcdef","sha":HEAD,
                "repo":{"full_name":REPO}},
        "base":{"ref":"main","sha":BASE}}, **changes)


def run(**changes):
    return dict({"id":99,"status":"completed","event":"pull_request",
                 "path":".github/workflows/validate.yml","head_sha":HEAD,
                 "head_branch":pr()["head"]["ref"],"pull_requests":[{"number":42}],
                 "repository":{"full_name":REPO},"head_repository":{"full_name":REPO}},
                 **changes)


class IncrementalPR(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.state=PublishedState(directory=self.root/"data")
        port,=generate_ports(["8.1.3"],output=self.root/"ports")
        self.rows=rows_for("8.1.3",port,targets=load_targets(),date="2026-12-04")
        self.path=self.root/"plan.json"

    def verify(self, plan, history=(), artifacts=()):
        self.path.write_text(json.dumps(plan),encoding="utf-8")
        pr_acceptance.verify_matrix(plan,self.path,version="8.1.3",run_id=99,
            generation=1,commit=SHA,pr_number=42,history=history,artifacts=artifacts,state=self.state)

    def test_fully_published_pr_still_has_complete_required_matrix(self):
        from ffbuild.catalog import register_release
        register_release(self.root/"data",[release_record(row) for row in self.rows])
        plan=plan_builds({"schema":3,"jobs":self.rows},state=self.state,validation=True)
        self.assertFalse(plan["publication_required"])
        self.assertEqual([],plan["jobs"])
        self.assertEqual(16,len(plan["required"]))
        self.assertEqual(16,len(plan["reuse"]))
        self.verify(plan)
        broken=dict(plan,required=plan["required"][:-1],reuse=plan["reuse"][:-1])
        with self.assertRaisesRegex(ValueError,"Incomplete CI target matrix"):
            self.verify(broken)

    def test_pr_planner_removes_force_and_skips_seed_on_full_hit(self):
        def discover(rows, *, current_run, pr_number):
            self.assertEqual((99,42),(current_run,pr_number))
            self.assertEqual(16,len(rows))
            return {acceptance.target_identity(row):{"record":{
                "target":acceptance.target_identity(row),"variant":row["id"]},
                "release_date":row["release_date"]} for row in rows}
        env={"GITHUB_RUN_ATTEMPT":"1","GITHUB_RUN_ID":"99","GITHUB_ACTIONS":"true",
             "GITHUB_REPOSITORY":REPO,"GITHUB_SHA":SHA,"GITHUB_REF":"refs/pull/42/merge","GITHUB_EVENT_NAME":"pull_request",
             "VALIDATION_ONLY":"true","TARGET_VERSION":"8.1.3","PR_HEAD":HEAD,"PR_BASE":BASE}
        gate={"version":"8.1.3","date":"2026-12-04","production":"false","ref":"","commit":"","sha512":""}
        with patch("ffbuild.release_trigger.build_gate",return_value=gate), \
             patch("ffbuild.recipe_plan.PublishedState",return_value=self.state), \
             patch.object(worker_reuse,"discover",side_effect=discover), \
             patch("ffbuild.recipe_plan.dependency_plan",side_effect=AssertionError("Unexpected seed")):
            result=workflow_plan(env,{"pull_request":pr()},destination=self.root/"plan")
        self.assertEqual([],result["seeds"])
        self.assertEqual([],result["matrix"][0]["jobs"])
        self.assertFalse(result["matrix"][0]["has_jobs"])
        plan=json.loads((self.root/"plan/versions/8.1.3/ffbuild-plan.json").read_text())
        self.assertEqual(16,len(plan["required"]))
        self.assertEqual(16,len(plan["reuse"]))

    def test_four_version_pr_plans_once_and_schedules_only_missing_version(self):
        versions = ["4.4.8","6.1.6","7.1.5","8.1.3"]
        proposal = pr(labels=[{"name":"version:"+v} for v in versions])
        proposal["head"]["ref"]="autoheal/batch/0123456789abcdef"
        def discover(rows, *, current_run, pr_number):
            self.assertEqual(64,len(rows))
            return {acceptance.target_identity(row):{"record":{
                "target":acceptance.target_identity(row),"variant":row["id"]},
                "release_date":row["release_date"]} for row in rows if row["yaml"]!="7.1.5"}
        def gate(payload,env):
            return {"version":env["TARGET_VERSION"],"date":"2026-12-04","production":"false",
                    "ref":"","commit":"","sha512":""}
        env={"GITHUB_RUN_ATTEMPT":"1","GITHUB_RUN_ID":"99","GITHUB_ACTIONS":"true",
             "GITHUB_REPOSITORY":REPO,"GITHUB_SHA":SHA,"GITHUB_REF":"refs/pull/42/merge",
             "GITHUB_EVENT_NAME":"pull_request","VALIDATION_ONLY":"true",
             "PR_HEAD":HEAD,"PR_BASE":BASE}
        with patch("ffbuild.release_trigger.build_gate",side_effect=gate), \
             patch("ffbuild.recipe_plan.PublishedState",return_value=self.state), \
             patch.object(worker_reuse,"discover",side_effect=discover) as lookup:
            result=workflow_plan(env,{"pull_request":proposal},destination=self.root/"batch")
        lookup.assert_called_once()
        self.assertEqual(versions,[row["version"] for row in result["matrix"]])
        self.assertEqual([0,0,16,0],[len(row["jobs"]) for row in result["matrix"]])
        self.assertEqual(4,len(result["seeds"]))
        for version in versions:
            plan=json.loads((self.root/"batch/versions"/version/"ffbuild-plan.json").read_text())
            self.assertEqual(16,len(plan["required"]))
            self.assertEqual(0 if version=="7.1.5" else 16,len(plan["reuse"]))

    def test_final_verification_requires_exact_batch_plan_set(self):
        import shutil
        proposal=pr(labels=[{"name":"version:7.1.5"},{"name":"version:8.1.3"}])
        proposal["head"]["ref"]="autoheal/batch/0123456789abcdef"
        versions={"7.1.5":False,"8.1.3":False}
        source=self.root/"source"
        for version in versions:
            file=source/"versions"/version/"ffbuild-plan.json"
            file.parent.mkdir(parents=True)
            file.write_text(json.dumps({"request":{"yaml":version,"pr_base":BASE,"plan_attempt":1}}))
        event=self.root/"event.json"
        event.write_text(json.dumps({"pull_request":proposal}))
        env={"GITHUB_RUN_ID":"99","GITHUB_RUN_ATTEMPT":"1","GITHUB_SHA":SHA,"GITHUB_EVENT_PATH":str(event)}
        source_run=run(status="in_progress",run_attempt=1,head_branch=proposal["head"]["ref"])
        artifact={"name":"ffbuild-plans-a1"}
        with patch.object(pr_acceptance.github,"run_data",return_value=(source_run,1,[],[artifact])), \
             patch.object(pr_acceptance,"trusted_pr_run",return_value=(proposal,versions)), \
             patch.object(pr_acceptance,"plan_artifact",return_value=(1,artifact,[])), \
             patch.object(pr_acceptance.github,"download_artifact",side_effect=lambda r,n,p:shutil.copytree(source,p,dirs_exist_ok=True)) as download, \
             patch.object(pr_acceptance,"pr_plan_commit",return_value=SHA), \
             patch.object(pr_acceptance,"verify_matrix") as matrix:
            pr_acceptance.verify(environ=env,state=self.state)
            self.assertEqual(2,matrix.call_count)
            download.assert_called_once()
            (source/"versions/7.1.5/ffbuild-plan.json").unlink()
            with self.assertRaisesRegex(ValueError,"exact authorized version set"):
                pr_acceptance.verify(environ=env,state=self.state)

    def test_only_missing_target_is_executed_and_others_are_rechecked(self):
        plan=plan_builds({"schema":3,"jobs":self.rows},state=self.state,validation=True)
        missing=plan["jobs"][0]
        evidence={}
        for row in plan["jobs"][1:]:
            key=acceptance.target_identity(row)
            evidence[key]={"record":{"target":key,"variant":row["id"],"run_id":50},
                           "release_date":row["release_date"]}
        worker_reuse.apply_reuse(plan,evidence)
        self.assertEqual([missing],plan["jobs"])
        self.assertEqual(15,len(plan["reuse"]))
        job=successful_worker(missing)
        listing=[{"name":missing["id"]+"-a1","created_at":"2026-12-04T02:00:00Z"}]
        with patch.object(pr_acceptance,"worker_evidence") as proof, \
             patch.object(pr_acceptance,"verify_reuse") as reused:
            self.verify(plan,[(1,{},[job])],listing)
            proof.assert_called_once()
            reused.assert_called_once_with(plan["reuse"],pr_number=42)
            with self.assertRaisesRegex(ValueError,"not successful"):
                self.verify(plan,[(1,{},[dict(job,conclusion="failure")])],listing)

    def test_open_pr_reuse_is_local_to_pr_and_main_requires_merge(self):
        with patch.object(worker_reuse.github,"repository",return_value=REPO), \
             patch.object(worker_reuse.github,"pr_for_run",return_value=pr()) as source, \
             patch.object(worker_reuse,"ancestor",return_value=True) as ancestor:
            self.assertIsNotNone(worker_reuse.trusted_pr_run(run(),pr_number=42))
            self.assertIsNone(worker_reuse.trusted_pr_run(run(),pr_number=43))
            self.assertIsNone(worker_reuse.trusted_pr_run(run()))
            self.assertIsNone(worker_reuse.trusted_pr_run(run(head_repository={"full_name":"fork/repo"}),pr_number=42))
            source.return_value=pr(state="closed",merged=False)
            self.assertIsNone(worker_reuse.trusted_pr_run(run(),pr_number=42))
            source.return_value=pr(state="closed",merged=True,merge_commit_sha=SHA)
            self.assertIsNotNone(worker_reuse.trusted_pr_run(run()))
            ancestor.return_value=False
            self.assertIsNone(worker_reuse.trusted_pr_run(run()))

    def test_real_worker_steps_must_not_be_skipped(self):
        from ffbuild.run_artifacts import require_worker_success
        row=next(r for r in self.rows if r["linkage"]=="static")
        job=successful_worker(row)
        require_worker_success(row,job)
        for step in job["steps"]:
            step["conclusion"]="skipped"
            with self.assertRaisesRegex(ValueError,"Missing successful acceptance step"):
                require_worker_success(row,job)
            step["conclusion"]="success"


if __name__=="__main__":
    unittest.main()

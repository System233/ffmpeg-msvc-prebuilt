"""Cross-run production evidence is a cache hit only after provenance checks."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from ffbuild.targets import ci_setting
from unittest.mock import patch
import os

from ffbuild import acceptance, worker_reuse
from native_fixture import successful_worker
from ffbuild.recipe import rows_for, tree_hash
from ffbuild.generation import generate_ports
from ffbuild.targets import load_targets, select_targets
from ffbuild.planner import plan_builds
from ffbuild.state import PublishedState


class WorkerReuse(unittest.TestCase):
    def test_four_versions_only_changed_version_builds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            versions = ["4.4.8","6.1.6","7.1.5","8.1.3"]
            ports = generate_ports(versions,output=root/"ports")
            state = PublishedState(directory=root/"data")
            plans = []
            evidence = {}
            for version,port in zip(versions,ports):
                rows = rows_for(version,tree_hash(port),targets=load_targets(),date="2026-12-04")
                plan = plan_builds({"schema":3,"jobs":rows},state=state,force=True)
                plans.append(plan)
                for row in rows:
                    prior = dict(row,recipe_hash="f"*64,id=row["id"].rsplit("-r",1)[0]+"-r"+"f"*12) if version == "8.1.3" else row
                    key = acceptance.target_identity(prior)
                    evidence[key] = {"record":{"target":key,"variant":prior["id"]},
                                     "release_date":"2026-12-03"}
            for plan in plans:
                worker_reuse.apply_reuse(plan,evidence)
            self.assertEqual(64,sum(len(p["required"]) for p in plans))
            self.assertEqual(48,sum(len(p["reuse"]) for p in plans))
            self.assertEqual([0,0,0,16],[len(p["jobs"]) for p in plans])

    def test_complete_reuse_has_publication_but_no_seed_or_worker(self):
        from ffbuild.planner import workflow_plan
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = PublishedState(directory=root/"data")
            def discover(rows, *, current_run):
                self.assertEqual(42, current_run)
                return {acceptance.target_identity(row):
                        {"record":{"target":acceptance.target_identity(row),"variant":row["id"]},
                         "release_date":row["release_date"]} for row in rows}
            env = {"GITHUB_RUN_ATTEMPT":"1","GITHUB_RUN_ID":"42","GITHUB_ACTIONS":"true",
                   "GITHUB_SHA":"a"*40,"GITHUB_REF":"refs/heads/main","GITHUB_EVENT_NAME":"workflow_dispatch",
                   "GITHUB_REPOSITORY":"test/repo","GITHUB_WORKFLOW_REF":"test/repo/.github/workflows/build-all.yml@refs/heads/main"}
            with patch("ffbuild.planner.select_targets",return_value=select_targets(arch="x64-windows")), \
                 patch("ffbuild.release_trigger.maintained_targets",return_value=["8.1.3"]), \
                 patch("ffbuild.planner.PublishedState",return_value=state), \
                 patch.object(worker_reuse,"discover",side_effect=discover), \
                 patch("ffbuild.deps.dependency_plan",side_effect=AssertionError("Unexpected seed")):
                result = workflow_plan(env, {}, destination=root/"plan")
            self.assertEqual([],result["seeds"])
            self.assertEqual(1,len(result["matrix"]))
            self.assertEqual([],result["matrix"][0]["jobs"])
            self.assertFalse(result["matrix"][0]["has_jobs"])
            self.assertTrue(result["matrix"][0]["publication_required"])
            plan = json.loads((root/"plan/versions/8.1.3/ffbuild-plan.json").read_text())
            self.assertEqual(4,len(plan["required"]))
            self.assertEqual(4,len(plan["reuse"]))
            self.assertFalse((root/"plan/dependencies").exists())

    def test_force_retry_reuses_only_previous_attempts(self):
        from ffbuild.planner import workflow_plan
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            state=PublishedState(directory=root/"data")
            def discover(rows, *, current_run, current_attempt, same_run_only):
                self.assertEqual((42,3,True),(current_run,current_attempt,same_run_only))
                return {acceptance.target_identity(row):
                        {"record":{"target":acceptance.target_identity(row),"variant":row["id"]},
                         "release_date":row["release_date"]} for row in rows}
            env={"GITHUB_RUN_ATTEMPT":"3","GITHUB_RUN_ID":"42","GITHUB_ACTIONS":"true",
                 "GITHUB_SHA":"a"*40,"GITHUB_REF":"refs/heads/main",
                 "TARGET_VERSION":"8.1.3","REQUESTED_FORCE":"true","GITHUB_EVENT_NAME":"workflow_dispatch",
                 "GITHUB_REPOSITORY":"test/repo","GITHUB_WORKFLOW_REF":"test/repo/.github/workflows/build-release.yml@refs/heads/main"}
            gate={"version":"8.1.3","date":"2026-12-04","production":"true","ref":"","commit":"","sha512":""}
            with patch("ffbuild.planner.select_targets",return_value=select_targets(arch="x64-windows")), \
                 patch("ffbuild.release_trigger.build_gate",return_value=gate), \
                 patch("ffbuild.planner.PublishedState",return_value=state), \
                 patch.object(worker_reuse,"discover",side_effect=discover), \
                 patch("ffbuild.deps.dependency_plan",side_effect=AssertionError("Unexpected seed")):
                result=workflow_plan(env,{},destination=root/"plan")
            self.assertEqual([],result["seeds"])
            self.assertEqual([],result["matrix"][0]["jobs"])
            self.assertTrue(result["matrix"][0]["publication_required"])

    def test_current_attempt_search_does_not_require_completed_root_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            port,=generate_ports(["8.1.3"],output=root)
            row=rows_for("8.1.3",tree_hash(port),targets=load_targets(),date="2026-12-04")[0]
            key=acceptance.target_identity(row)
            run={"id":42,"run_attempt":3,"status":"in_progress"}
            with patch.object(worker_reuse.github,"repository",return_value="test/repo"), \
                 patch.object(worker_reuse.github,"api",return_value=run), \
                 patch.object(worker_reuse,"load_run",return_value={key:{"fixture":True}}) as load, \
                 patch("ffbuild.github.workflow_runs",side_effect=AssertionError("No cross-run search")):
                self.assertEqual({key:{"fixture":True}},worker_reuse.discover([row],
                                 current_run=42,current_attempt=3,same_run_only=True))
                load.assert_called_once_with(run,{key:row},before_attempt=3)

    def test_main_run_ancestry_and_repo_required(self):
        run = {"status":"completed","head_branch":"main","event":"push",
               "path":".github/workflows/build-all.yml","head_sha":"a"*40,
               "repository":{"full_name":"test/repo"},"head_repository":{"full_name":"test/repo"}}
        with patch.object(worker_reuse.github,"repository",return_value="test/repo"), \
             patch.object(worker_reuse.subprocess,"run") as git:
            git.return_value.returncode = 0
            self.assertTrue(worker_reuse.trusted_main_run(run))
            for changed in (dict(run,head_branch="ci"),dict(run,event="pull_request"),
                            dict(run,path=".github/workflows/other.yml"),
                            dict(run,head_repository={"full_name":"fork/repo"})):
                self.assertFalse(worker_reuse.trusted_main_run(changed))
            git.return_value.returncode = 1
            self.assertFalse(worker_reuse.trusted_main_run(run))

    def test_load_failed_run_successful_worker_and_recover_exact_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            port,=generate_ports(["8.1.3"],output=root/"ports")
            row=rows_for("8.1.3",tree_hash(port),targets=load_targets(),date="2026-12-03")[0]
            plan=plan_builds({"schema":3,"jobs":[row]},force=True,state=PublishedState(directory=root/"data"))
            plan["request"]={"yaml":"8.1.3","date":row["release_date"],"production":True,"plan_attempt":1,"repository_commit":"d"*40,"ref":"","commit":"","sha512":"","vcpkg_tag":ci_setting("VCPKG_TAG")}
            shared=root/"ffbuild-plans-a1"
            path=shared/"versions/8.1.3/ffbuild-plan.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(plan),encoding="utf-8")
            folder=root/(row["id"]+"-a2")
            folder.mkdir()
            from native_fixture import distribution_names
            for name in distribution_names(row):
                (folder/name).write_text("fixture",encoding="utf-8")
            report=root/"sdk.json"
            from native_fixture import sdk_report_fixture
            report.write_text(json.dumps(sdk_report_fixture(row)))
            distribution=dict(name=folder.name,id=1,digest="a"*64,created_at="2026-12-03T02:00:00Z")
            plan_artifact=dict(name=shared.name,id=2,digest="b"*64,created_at="2026-12-03T01:00:00Z")
            rec=acceptance.record_worker(path,row,folder,run_id=99,attempt=2,
                repository_commit="d"*40,plan_attempt=1,artifact=distribution,reports={"verify-sdk":report})
            record_dir=root/("acceptance-a2-"+row["id"])
            record_dir.mkdir()
            (record_dir/"worker-acceptance.json").write_text(json.dumps(rec))
            evidence_artifact=dict(name=record_dir.name,created_at="2026-12-03T02:00:00Z")
            listing=[distribution,plan_artifact,evidence_artifact]
            job=successful_worker(row,started="2026-12-03T01:30:00Z")
            history=[(1,{},[dict(name="plan",conclusion="success",started_at="2026-12-03T00:00:00Z"),
                            dict(job,conclusion="failure")]),(2,{},[job])]
            run=dict(id=99,run_attempt=2,head_sha="d"*40,conclusion="failure")
            current=dict(row,release_date="2026-12-04")
            key=acceptance.target_identity(current)
            def download(run_id,name,dest):
                shutil.copytree(root/name,dest,dirs_exist_ok=True)
            from native_fixture import simulated_worker_steps
            with patch("ffbuild.run_artifacts.worker_step_names",side_effect=simulated_worker_steps), \
                 patch.object(worker_reuse,"trusted_main_run",return_value=True), \
                 patch.object(worker_reuse.github,"repository",return_value="test/repo"), \
                 patch.object(worker_reuse.github,"collection",return_value=listing), \
                 patch.object(worker_reuse.github,"download_artifact",side_effect=download), \
                 patch.object(worker_reuse.github,"api",return_value=run), \
                 patch("ffbuild.run_artifacts.attempts",side_effect=lambda rid,limit:iter([h for h in history if h[0]<=limit])):
                hits=worker_reuse.load_run(run,{key:current})
                self.assertEqual({key},set(hits))
                self.assertEqual(rec,hits[key]["record"])
                target=root/"collected"
                target.mkdir()
                worker_reuse.recover([{"job":current,"worker":hits[key]}],target)
                self.assertEqual(acceptance.payload_hashes(folder),acceptance.payload_hashes(target))
                # Attempt 3 regenerates the Plan, but never executes this
                # worker: the original attempt 2 evidence still belongs to a1.
                listing.append(dict(name="ffbuild-plans-a3",id=3,digest="c"*64,
                                    created_at="2026-12-03T03:00:00Z"))
                history.append((3,{},[dict(name="plan",conclusion="success",started_at="2026-12-03T03:00:00Z")]))
                run.update(run_attempt=3,status="completed")
                self.assertEqual(hits,worker_reuse.load_run(run,{key:current}))
                # A regenerated plan may discover previous attempts of its
                # own active run, but must not inspect current jobs.
                run.update(status="in_progress")
                self.assertEqual(hits,worker_reuse.load_run(run,{key:current},before_attempt=3))
                with patch.dict(os.environ,{"GITHUB_RUN_ID":"99","GITHUB_RUN_ATTEMPT":"3"}):
                    worker_reuse.verify_reuse([{"job":current,"worker":hits[key]}])
                    with self.assertRaisesRegex(ValueError,"previous attempt"):
                        worker_reuse.verify_reuse([{"job":current,"worker":dict(hits[key],
                            record=dict(rec,attempt=3))}])
                # A later real failed execution supersedes the old success.
                history[2][2].append(dict(job,conclusion="failure"))
                run.update(status="completed")
                self.assertEqual({},worker_reuse.load_run(run,{key:current}))
                history[2][2].pop()
                evidence_artifact["expired"]=True
                self.assertEqual({},worker_reuse.load_run(run,{key:current}))
                with self.assertRaisesRegex(ValueError,"expired"):
                    worker_reuse.recover([{"job":current,"worker":hits[key]}],target)


if __name__ == "__main__":
    unittest.main()

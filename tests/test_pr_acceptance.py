"""The complete PR matrix is verified independently of the scheduled subset."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from ffbuild.targets import ci_setting
from unittest.mock import patch

from ffbuild import acceptance, pr_acceptance, worker_reuse
from ffbuild.planner import plan_builds, resolve_plan
from ffbuild.recipe import rows_for, tree_hash
from ffbuild.planner import workflow_plan
from ffbuild.state import PublishedState
from ffbuild.targets import load_targets
from ffbuild.generation import generate_ports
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
        self.rows=rows_for("8.1.3",tree_hash(port),targets=load_targets(),date="2026-12-04")
        self.path=self.root/"plan.json"

    def verify(self, plan, history=(), artifacts=()):
        self.path.write_text(json.dumps(plan),encoding="utf-8")
        pr_acceptance.verify_matrix(plan,self.path,version="8.1.3",run_id=99,
            generation=1,commit=SHA,pr_number=42,history=history,artifacts=artifacts,state=self.state,
            expected_rows=self.rows)

    def test_fully_published_pr_still_has_complete_required_matrix(self):
        from ffbuild.catalog import register_release
        register_release(self.root/"data",[release_record(row,count=len(self.rows)) for row in self.rows])
        plan=plan_builds({"schema":3,"jobs":self.rows},state=self.state,validation=True)
        self.assertFalse(plan["publication_required"])
        self.assertEqual([],plan["jobs"])
        self.assertEqual(16,len(plan["required"]))
        self.assertEqual(16,len(plan["reuse"]))
        self.verify(plan)
        broken=dict(plan,required=plan["required"][:-1],reuse=plan["reuse"][:-1])
        with self.assertRaisesRegex(ValueError,"Incomplete CI target matrix"):
            self.verify(broken)

    def test_independent_recipe_rederivation_rejects_self_consistent_false_plan(self):
        import copy
        from ffbuild.versions import ROOT
        from ffbuild.catalog import register_release
        register_release(self.root/"data",[release_record(row,count=len(self.rows)) for row in self.rows])
        plan=plan_builds({"schema":3,"jobs":self.rows},state=self.state,validation=True)
        plan["request"]={"date":"2026-12-04"}
        rebuilt=pr_acceptance.derive_required("8.1.3",plan,pr=pr(),source=ROOT,
                                              output=self.root/"independent")
        self.assertEqual(self.rows,rebuilt)
        for field,value in (("features",[]),("recipe_hash","f"*64),
                            ("source_pin",dict(self.rows[0]["source_pin"],sha512="f"*128))):
            forged=copy.deepcopy(plan)
            original=forged["required"][0]
            original[field]=value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError,"independently derived"):
                self.verify(forged)

    def test_shared_compiler_uses_candidate_recipe_data_not_candidate_build_engine(self):
        import shutil
        from ffbuild.versions import ROOT, config
        from ffbuild.spec import read_spec
        candidate=self.root/"candidate"
        _, sources = read_spec("8.1.3")
        patches = [ROOT / "patches" / name for name in config("8.1.3")["patches"]]
        for source in [*sources, *patches]:
            target = candidate / source.relative_to(ROOT)
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,target)
        unrelated=candidate/"scripts/cmake/ffmpeg-portfile.cmake"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_text('message(FATAL_ERROR "candidate engine must not run")',encoding="utf-8")
        plan={"request":{"date":"2026-12-04"}}
        output=self.root/"derived"
        self.assertEqual(self.rows,pr_acceptance.derive_required("8.1.3",plan,
            pr=pr(),source=candidate,output=output))
        self.assertEqual((ROOT/"scripts/cmake/ffmpeg-portfile.cmake").read_bytes(),
            (output/"ffmpeg-8-1-3/builder/ffmpeg-portfile.cmake").read_bytes())
        with (candidate/"patches"/config("8.1.3")["patches"][0]).open("ab") as patch_file:
            patch_file.write(b"\n# changed candidate recipe\n")
        actual=pr_acceptance.derive_required("8.1.3",plan,pr=pr(),source=candidate,output=output)
        self.assertEqual(len(self.rows),len(actual))
        for original,modified in zip(self.rows,actual,strict=True):
            self.assertNotEqual(original["recipe_hash"],modified["recipe_hash"])
            self.assertEqual({k:v for k,v in original.items() if k not in ("recipe_hash","id")},
                             {k:v for k,v in modified.items() if k not in ("recipe_hash","id")})

    def test_worker_step_title_rename_does_not_require_python_changes(self):
        import yaml
        from ffbuild import run_artifacts
        from ffbuild.autoheal import policy
        from ffbuild.versions import ROOT
        workflow = yaml.safe_load((ROOT/".github/workflows/build-version.yml").read_text(encoding="utf-8"))
        steps=workflow["jobs"]["build"]["steps"]
        step=next(s for s in steps if s.get("id")=="native-build")
        old=step["name"]
        step["name"]="Renamed native compiler stage"
        file=self.root/".github/workflows/build-version.yml"
        file.parent.mkdir(parents=True)
        file.write_text(yaml.safe_dump(workflow),encoding="utf-8")
        row=self.rows[0]
        job=successful_worker(row)
        run_artifacts.worker_step_names.cache_clear()
        self.addCleanup(run_artifacts.worker_step_names.cache_clear)
        with patch("ffbuild.versions.ROOT",self.root):
            for actual in job["steps"]:
                if actual["name"]==old:
                    actual["name"]=step["name"]
            run_artifacts.require_worker_success(row,job)
            job["conclusion"]="failure"
            next(s for s in job["steps"] if s["name"]==step["name"])["conclusion"]="failure"
            self.assertTrue(policy.classify(job,"libavcodec/foo.c: error: compiler")[2])
            step.pop("id")
            file.write_text(yaml.safe_dump(workflow),encoding="utf-8")
            run_artifacts.worker_step_names.cache_clear()
            with self.assertRaisesRegex(ValueError,"step ID"):
                run_artifacts.worker_step_names()

    def test_historical_worker_uses_its_producer_workflow_not_current_titles(self):
        import yaml
        from ffbuild import run_artifacts
        from ffbuild.versions import ROOT
        source = self.root/"history"
        source.mkdir()
        def git(*args):
            return subprocess.check_output(["git",*args],cwd=source,text=True).strip()
        git("init","-q")
        git("config","user.name","Fixture")
        git("config","user.email","fixture@example.invalid")
        file = source/".github/workflows/build-version.yml"
        file.parent.mkdir(parents=True)
        workflow=yaml.safe_load((ROOT/".github/workflows/build-version.yml").read_text(encoding="utf-8"))
        file.write_text(yaml.safe_dump(workflow),encoding="utf-8")
        git("add",".")
        git("commit","-qm","original worker")
        old=git("rev-parse","HEAD")
        step=next(s for s in workflow["jobs"]["build"]["steps"] if s.get("id")=="native-build")
        step["name"]="Renamed worker step"
        file.write_text(yaml.safe_dump(workflow),encoding="utf-8")
        git("add",".")
        git("commit","-qm","rename step")
        new=git("rev-parse","HEAD")
        row=self.rows[0]
        job=successful_worker(row)
        run_artifacts.worker_step_names.cache_clear()
        self.addCleanup(run_artifacts.worker_step_names.cache_clear)
        with patch("ffbuild.versions.ROOT",source):
            run_artifacts.require_worker_success(row,job,commit=old)
            with self.assertRaisesRegex(ValueError,"acceptance step"):
                run_artifacts.require_worker_success(row,job,commit=new)
            with self.assertRaisesRegex(ValueError,"definition unavailable"):
                run_artifacts.require_worker_success(row,job,commit="f"*40)
            from ffbuild.autoheal.policy import classify
            self.assertTrue(classify(
                dict(job,conclusion="failure",steps=[dict(name="Build and test via native vcpkg",conclusion="failure")]),
                "libavcodec/a.c: error: fixture",commit=old)[2])

    def test_version_plan_common_reader_rejects_wrong_generation_and_incomplete_matrix(self):
        import copy
        from ffbuild.planner import plan_file, read_version_plan
        plan=plan_builds({"schema":3,"jobs":self.rows},state=self.state,force=True)
        plan["request"]={"yaml":"8.1.3","date":self.rows[0]["release_date"],"plan_attempt":2,"repository_commit":SHA,"production":False,"ref":"","commit":"","sha512":"","vcpkg_tag":ci_setting("VCPKG_TAG")}
        file=plan_file(self.root,"8.1.3")
        file.parent.mkdir(parents=True)
        file.write_text(json.dumps(plan),encoding="utf-8")
        self.assertEqual(plan,read_version_plan(self.root,"8.1.3",2))
        with self.assertRaisesRegex(ValueError,"generation"):
            read_version_plan(self.root,"8.1.3",1)
        for mutation in (lambda p:p.pop("required"),lambda p:p["jobs"].pop(),
                         lambda p:p.pop("publication_required"),lambda p:p.update(publication_required="true"),
                         lambda p:p["request"].pop("repository_commit"),lambda p:p["request"].pop("vcpkg_tag"),lambda p:p["request"].update(production="false"),
                         lambda p:p.update(unknown=True),lambda p:p["request"].update(unknown=True),
                         lambda p:p["request"].update(yaml="4.4.8"),
                         lambda p:p.update(blocked=[{}])):
            broken=copy.deepcopy(plan)
            mutation(broken)
            file.write_text(json.dumps(broken),encoding="utf-8")
            with self.assertRaises(ValueError):
                read_version_plan(self.root,"8.1.3",2)

    def test_master_rederivation_matches_planner_and_checks_independent_pin(self):
        from ffbuild.planner import make_version_plan
        from ffbuild.versions import ROOT
        pin={"ref":"n9.1-1-gaaaaaaa","commit":"a"*40,"sha512":"b"*128}
        plan,_=make_version_plan("master",request={"date":"2026-12-04",**pin},
            targets=load_targets(),state=self.state,force=True,destination=self.root/"master-plan")
        with patch("ffbuild.release_trigger.master_pr_pin",return_value=pin):
            self.assertEqual(plan["required"],pr_acceptance.derive_required("master",plan,pr=pr(),
                source=ROOT,output=self.root/"master-verify"))
            plan["request"]["sha512"]="c"*128
            with self.assertRaisesRegex(ValueError,"independently approved Master pin"):
                pr_acceptance.derive_required("master",plan,pr=pr(),source=ROOT,output=self.root/"invalid")

    def test_pr_planner_removes_force_and_skips_seed_on_full_hit(self):
        def discover(rows, *, current_run, pr_number):
            self.assertEqual((99,42),(current_run,pr_number))
            self.assertEqual(16,len(rows))
            return {acceptance.target_identity(row):{"record":{
                "target":acceptance.target_identity(row),"variant":row["id"]},
                "release_date":row["release_date"]} for row in rows}
        env={"GITHUB_RUN_ATTEMPT":"1","GITHUB_RUN_ID":"99","GITHUB_ACTIONS":"true",
             "GITHUB_REPOSITORY":REPO,"GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/validate.yml@refs/pull/42/merge","GITHUB_SHA":SHA,"GITHUB_REF":"refs/pull/42/merge","GITHUB_EVENT_NAME":"pull_request",
             "VALIDATION_ONLY":"true","TARGET_VERSION":"8.1.3","PR_HEAD":HEAD,"PR_BASE":BASE}
        gate={"version":"8.1.3","date":"2026-12-04","production":"false","ref":"","commit":"","sha512":""}
        with patch("ffbuild.release_trigger.build_gate",return_value=gate), \
             patch("ffbuild.planner.PublishedState",return_value=self.state), \
             patch.object(worker_reuse,"discover",side_effect=discover), \
             patch("ffbuild.deps.dependency_plan",side_effect=AssertionError("Unexpected seed")):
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
             "GITHUB_REPOSITORY":REPO,"GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/validate.yml@refs/pull/42/merge","GITHUB_SHA":SHA,"GITHUB_REF":"refs/pull/42/merge",
             "GITHUB_EVENT_NAME":"pull_request","VALIDATION_ONLY":"true",
             "PR_HEAD":HEAD,"PR_BASE":BASE}
        with patch("ffbuild.release_trigger.build_gate",side_effect=gate), \
             patch("ffbuild.planner.PublishedState",return_value=self.state), \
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
            from ffbuild.recipe import VersionRecipe
            rows,_=VersionRecipe(version,self.root/"compiled").materialize(
                targets=load_targets(),date="2026-12-04")
            plan=plan_builds({"schema":3,"jobs":rows},state=self.state,force=True)
            plan["request"]={"yaml":version,"date":"2026-12-04","pr_base":BASE,
                             "plan_attempt":1,"repository_commit":SHA,"production":False,
                             "pr_head":HEAD,"ref":"","commit":"","sha512":"","vcpkg_tag":ci_setting("VCPKG_TAG")}
            file.write_text(json.dumps(plan),encoding="utf-8")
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
             patch("ffbuild.autoheal.scope._tree"), \
             patch.object(pr_acceptance,"derive_required",return_value=[]), \
             patch.object(pr_acceptance,"verify_matrix") as matrix:
            pr_acceptance.verify(environ=env,state=self.state)
            self.assertEqual(2,matrix.call_count)
            download.assert_called_once()
            (source/"versions/7.1.5/ffbuild-plan.json").unlink()
            with self.assertRaisesRegex(ValueError,"exact authorized version set"):
                pr_acceptance.verify(environ=env,state=self.state)

    def test_only_missing_target_is_executed_and_others_are_rechecked(self):
        plan=plan_builds({"schema":3,"jobs":self.rows},state=self.state,validation=True)
        jobs,_=resolve_plan(plan)
        missing=jobs[0]
        evidence={}
        for row in jobs[1:]:
            key=acceptance.target_identity(row)
            evidence[key]={"record":{"target":key,"variant":row["id"],"run_id":50},
                           "release_date":row["release_date"]}
        worker_reuse.apply_reuse(plan,evidence)
        self.assertEqual([missing["id"]],plan["jobs"])
        self.assertEqual(15,len(plan["reuse"]))
        job=successful_worker(missing)
        listing=[{"name":missing["id"]+"-a1","created_at":"2026-12-04T02:00:00Z"}]
        with patch("ffbuild.run_artifacts.worker_evidence") as proof, \
             patch.object(pr_acceptance,"verify_reuse") as reused:
            self.verify(plan,[(1,{},[job])],listing)
            proof.assert_called_once()
            reused.assert_called_once_with(resolve_plan(plan)[1],pr_number=42)
            with self.assertRaisesRegex(ValueError,"not successful"):
                self.verify(plan,[(1,{},[dict(job,conclusion="failure")])],listing)

    def test_complete_gate_rejects_corrupted_compact_report_without_downloading_zips(self):
        import copy
        from ffbuild.catalog import register_release
        from native_fixture import distribution_names, sdk_report_fixture
        fresh = next(r for r in self.rows if r["triplet"]=="x64-windows" and r["linkage"]=="shared")
        # A complete prior release is required by the catalog. Make just the
        # selected target stale by changing its recipe identity.
        published = [release_record(r,count=len(self.rows)) for r in self.rows]
        for row in published:
            if row["variant_id"]==fresh["id"]:
                row["recipe_hash"]="f"*64
        register_release(self.root/"data",published)
        plan=plan_builds({"schema":3,"jobs":self.rows},state=self.state,validation=True)
        self.assertEqual([fresh["id"]],plan["jobs"])
        self.assertEqual(15,len(plan["reuse"]))
        plan["request"]={"yaml":row["yaml"],"date":row["release_date"],"repository_commit":SHA,"plan_attempt":1,
                         "production":False,"ref":"","commit":"","sha512":"","vcpkg_tag":ci_setting("VCPKG_TAG")}
        self.path.write_text(json.dumps(plan),encoding="utf-8")
        folder=self.root/"distribution"
        folder.mkdir()
        for name in distribution_names(fresh):
            (folder/name).write_bytes(b"fixture")
        report=self.root/"report.json"
        report.write_text(json.dumps(sdk_report_fixture(fresh)),encoding="utf-8")
        distribution={"name":fresh["id"]+"-a1","id":123,"digest":"d"*64,
                      "created_at":"2026-12-04T02:00:00Z"}
        compact={"name":"acceptance-a1-"+fresh["id"],"created_at":"2026-12-04T02:00:00Z"}
        record=acceptance.record_worker(self.path,fresh,folder,run_id=99,attempt=1,
            repository_commit=SHA,plan_attempt=1,artifact=distribution,reports={"verify-sdk":report})
        current=record
        def download(run_id,name,dest):
            self.assertEqual((99,compact["name"]),(run_id,name))
            (dest/"worker-acceptance.json").write_text(json.dumps(current),encoding="utf-8")
        history=[(1,{},[successful_worker(fresh)])]
        listing=[distribution,compact]
        from native_fixture import simulated_worker_steps
        with patch("ffbuild.run_artifacts.worker_step_names",side_effect=simulated_worker_steps), \
             patch("ffbuild.run_artifacts.github.download_artifact",side_effect=download) as transport:
            self.verify(plan,history,listing)
            for mutate in (lambda r:r["reports"]["verify-sdk"]["results"].pop(),
                           lambda r:r["reports"]["verify-sdk"]["results"][0].update(runtime="failed"),
                           lambda r:r["files"].pop(next(iter(r["files"]))),
                           lambda r:r.update(plan_sha256="e"*64)):
                current=copy.deepcopy(record)
                mutate(current)
                with self.assertRaises(ValueError):
                    self.verify(plan,history,listing)
            self.assertEqual(5,transport.call_count)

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

"""Consecutive repository events and failure injection; all remote writes mocked."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, Mock

import yaml

from ffbuild import catalog, publication, updates, run_artifacts
from ffbuild import github
from ffbuild.autoheal import collect
from ffbuild.autoheal.scope import check_pr
from ffbuild.identity import archive_name, variant_name, record_release_tag
from ffbuild.targets import build_requests
from ffbuild.planner import plan_builds, plan_file
from ffbuild.state import PublishedState
from ffbuild.github import BOT

from ffbuild import retention as retention_policy

SHA = "a"*40
SIG = "b"*64
DAY = "2026-11-25"
REPO = "example/ffmpeg"


def matrix(version="8.1.3", day=DAY, salt="a", pin=None):
    jobs, blocked = build_requests(version=version, release_date=day, snapshot=pin)
    from ffbuild.targets import load_targets
    assert not blocked and len(jobs) == len(load_targets())
    for job in jobs:
        abi = hashlib.sha256((job["version"]+job["triplet"]+job["package"]+salt).encode()).hexdigest()
        from native_fixture import recipe_fixture
        recipe_fixture(job,abi)
    return jobs


def records(rows, tag=None):
    result = []
    for job in rows:
        r = dict(job, variant_id=job["id"], channel="master" if job["yaml"]=="master" else "release",
                 package_format=1, package_spec=job["package"], assets={}, expected_variants=len(rows))
        if job["yaml"] == "master":
            r["source_commit"] = job["source_pin"]["ref"]
        for k in (("binary","debug") if r["linkage"]=="shared" else ("binary",)):
            name=archive_name(r, kind=k)
            r["assets"][k]={"file":name,"size":100,"digest":"sha256:"+hashlib.sha256((name+r["recipe_hash"]).encode()).hexdigest()}
        if tag:
            r["publication_tag"]=tag
        result.append(r)
    return result


def pr(number, head, *, master=False, author=BOT):
    version = "master" if master else "8.1.3"
    return {"number":number,"state":"open","user":{"login":author},
            "head":{"ref":f"autoheal/{version}/{number:016x}","sha":head,"repo":{"full_name":REPO}},
            "base":{"ref":"main","sha":"f"*40},"labels":[{"name":"version:"+version}]}


class CatalogLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        (self.root/".git").mkdir()
        catalog.write_json(self.root/"index.json",{"schema":1,"releases":[],"master":[]})

    def test_same_day_R10_is_latest_and_no_republication(self):
        first=matrix(salt="1")
        r2=matrix(salt="2")
        r9=matrix(salt="9")
        r10=matrix(salt="10")
        for rows,suffix in ((first,""),(r2,"R2"),(r9,"R9"),(r10,"R10")):
            catalog.register_release(self.root,records(rows,"ffmpeg-8.1.3-261125"+suffix))
        state=PublishedState(directory=self.root)
        latest=state.latest_release(r10[0])
        self.assertEqual("ffmpeg-8.1.3-261125R10", record_release_tag(latest["variants"][0]))
        plan=plan_builds({"schema":3,"jobs":r10},state=state)
        self.assertFalse(plan["publication_required"])
        self.assertEqual([],plan["jobs"])

    def _old_master(self):
        pin={"ref":"n9.1-dev-4000-gabcdef0","commit":"b"*40,"sha512":"c"*128}
        for suffix in ("","R2","R9","R10"):
            catalog.register_release(self.root,records(matrix("master","2026-11-20",suffix,pin),"ffmpeg-master-261120"+suffix))
        catalog.register_release(self.root,records(matrix()))
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):
                return datetime(2026,12,7,tzinfo=timezone.utc)
        return Clock

    def test_cleanup_only_public_releases_and_index_after_confirmation(self):
        clock=self._old_master()
        before=(self.root/"master/2026.json").read_bytes()
        remote={"ffmpeg-master-261120"+s:{"id":i,"tag_name":"ffmpeg-master-261120"+s,"draft":False,"prerelease":True} for i,s in enumerate(("","R2","R9","R10"),1)}
        deleted=[]
        def delete(*args,**kwargs):
            self.assertEqual(("gh","api"),args[:2])
            self.assertEqual(("--method","DELETE"),args[-2:])
            self.assertIn("/releases/",args[2])
            tag=next(t for t,r in remote.items() if str(r["id"]) == args[2].rsplit("/",1)[1])
            deleted.append(tag)
            remote.pop(tag)
        with patch.dict(os.environ,{"GITHUB_REPOSITORY":REPO}),patch.object(retention_policy,"datetime",clock),patch.object(publication,"_release_api",side_effect=lambda t:remote.get(t)),patch.object(publication,"_run",side_effect=RuntimeError("HTTP 403")):
            with self.assertRaisesRegex(RuntimeError,"403"):
                retention_policy.apply_remote_retention(self.root)
        self.assertEqual(before,(self.root/"master/2026.json").read_bytes())
        with patch.dict(os.environ,{"GITHUB_REPOSITORY":REPO}),patch.object(retention_policy,"datetime",clock),patch.object(publication,"_release_api",side_effect=lambda t:remote.get(t)),patch.object(publication,"_run",side_effect=delete):
            self.assertEqual((1,3),retention_policy.apply_remote_retention(self.root))
            self.assertEqual((1,0),retention_policy.apply_remote_retention(self.root))
        self.assertEqual({"ffmpeg-master-261120","ffmpeg-master-261120R2","ffmpeg-master-261120R9"},set(deleted))
        self.assertEqual(["ffmpeg-master-261120R10"],[x["tag"] for x in catalog.load_shard(self.root,"master",2026)["releases"]])
        self.assertEqual(["8.1.3"],catalog.manifest(self.root)["releases"])

    def test_recover_index_checks_all_remote_assets_and_never_republishes(self):
        rows=records(matrix())
        _,_,batch=catalog.release_from_records(rows)
        digest=hashlib.sha256(json.dumps(batch,sort_keys=True,separators=(",",":")).encode()).hexdigest()
        annotation={"repository_commit":SHA,"batch":digest,"release":batch}
        tag="ffmpeg-8.1.3-261125R2"
        assets={a["file"]:{"size":a["size"],"digest":a["digest"],"browser_download_url":catalog.github_asset_url(tag,a["file"],repository=REPO)} for r in rows for a in r["assets"].values()}
        from ffbuild.versions import ROOT
        historical = (ROOT / ".github/ci.env").read_text(encoding="utf-8")
        def fake_git(*args):
            if args[0]=="for-each-ref":
                return json.dumps(annotation)
            if args[0]=="show":
                self.assertEqual(f"{SHA}:.github/ci.env", args[1])
                return historical
            return SHA
        # Current CI may be narrowed after the original release. Recovery
        # still needs the original matrix in the verified source commit.
        with patch.dict(os.environ,{"GITHUB_REF":"refs/heads/main","GITHUB_REPOSITORY":REPO,
                                    "TRIPLETS":"x64-windows","LICENSES":"lgpl","LINKAGES":"shared"}),patch("ffbuild.release_trigger.git",side_effect=fake_git),patch("ffbuild.publication.subprocess.run"),patch.object(publication,"_release_api",return_value={"id":1,"tag_name":tag,"draft":False,"prerelease":False}),patch.object(publication,"_release_asset_list",return_value=assets),patch.object(publication,"_push_data") as push,patch.object(publication,"_release_assets") as publish:
            key=next(iter(assets))
            saved=assets[key]["digest"]
            assets[key]["digest"]="sha256:"+"0"*64
            with self.assertRaisesRegex(ValueError,"digest"):
                publication.recover_index(tag,self.root)
            push.assert_not_called()
            assets[key]["digest"]=saved
            url=assets[key].pop("browser_download_url")
            with self.assertRaisesRegex(ValueError,"download URL"):
                publication.recover_index(tag,self.root)
            push.assert_not_called()
            assets[key]["browser_download_url"]=url
            publication.recover_index(tag,self.root)
            push.assert_called_once()
            publish.assert_not_called()
        recovered=catalog.load_shard(self.root,"releases","8.1.3")["releases"][0]
        self.assertEqual(dict(batch,tag=tag),catalog.without_download_urls(recovered))
        self.assertEqual({a["browser_download_url"] for a in assets.values()}, {a["url"] for a in catalog.release_assets(recovered)})


class GateLifecycle(unittest.TestCase):
    def test_legacy_auto_merge_PR_cannot_pass_as_ordinary_PR(self):
        from ffbuild.github import automatic_pr
        legacy=pr(80,SHA,master=True)
        legacy["head"]["ref"]="fix/ffmpeg-master-r2"
        legacy["labels"]=[{"name":"ffmpeg-master"}]
        with self.assertRaisesRegex(ValueError,"Automatic PR requires unique version labels"):
            automatic_pr(legacy,REPO)


class RetryLifecycle(unittest.TestCase):
    def test_PR_retry_plan_binds_PR_head_not_synthetic_merge_commit(self):
        from ffbuild.autoheal.collect import retry_plan_bound_to_run
        request={"plan_attempt":1,"repository_commit":"d"*40,"pr_head":SHA,"pr_base":"f"*40}
        self.assertTrue(retry_plan_bound_to_run(request,{"event":"pull_request","head_sha":SHA},1))
        self.assertFalse(retry_plan_bound_to_run(request,{"event":"pull_request","head_sha":"c"*40},1))
        self.assertFalse(retry_plan_bound_to_run(request,{"event":"workflow_dispatch","head_sha":SHA},1))

    def test_partial_retry_preserves_successful_old_worker_and_new_plan_invalidates(self):
        rows=[{"id":"ffmpeg-a"},{"id":"ffmpeg-b"}]
        def job(name,status):
            return {"name":"build / "+("x64-windows / " if name.endswith("-a") else "arm-windows / " if name.endswith("-b") else "")+name,"conclusion":status,"started_at":"2026-11-25T00:00:00Z"}
        history=[(1,{},[job("plan","success"),job("ffbuild-ffmpeg-a","success"),job("ffbuild-ffmpeg-b","failure")]),
                 (2,{},[job("ffbuild-ffmpeg-b","success")])]
        artifacts=[{"name":n,"created_at":"2026-11-25T01:00:00Z"} for n in ("ffbuild-plans-a1","ffmpeg-a-a1","ffmpeg-b-a2")]
        with patch.object(run_artifacts,"attempts",return_value=iter(history)):
            selected=run_artifacts.plan_artifact(1,2,artifacts,expected=1)
        self.assertEqual(1,selected[0])
        with patch.object(run_artifacts,"worker_evidence",side_effect=lambda *a,**k:k["attempt"]) as proof:
            self.assertEqual({"ffmpeg-a":1,"ffmpeg-b":2},run_artifacts.verify_workers(
                rows,history,1,artifacts,run_id=1,plan_file_path=Path("plan.json"),repository_commit=SHA))
            self.assertEqual(2,proof.call_count)
        history.append((3,{},[job("plan","success"),job("ffbuild-ffmpeg-b","success")]))
        artifacts.append({"name":"ffbuild-plans-a3","created_at":"2026-11-25T01:00:00Z"})
        with patch.object(run_artifacts,"attempts",return_value=iter(history)):
            self.assertIsNone(run_artifacts.plan_artifact(1,3,artifacts,expected=1))
        with self.assertRaisesRegex(ValueError,"Incomplete"):
            run_artifacts.verify_workers(rows,history,3,artifacts,run_id=1,plan_file_path=Path("plan.json"),repository_commit=SHA)
        with self.assertRaisesRegex(ValueError,"not successful"):
            run_artifacts.verify_workers(rows,history[:2]+[(3,{},[job("ffbuild-ffmpeg-a","failure")])],1,artifacts,run_id=1,plan_file_path=Path("plan.json"),repository_commit=SHA)


    def test_worker_history_uses_actual_executions_and_generation_boundaries(self):
        row={"id":"ffmpeg-a"}
        def job(status):
            return {"name":"build / ffbuild-ffmpeg-a","conclusion":status}
        history=[(1,{},[job("success")]),(2,{},[job("skipped")])]
        self.assertEqual({"ffmpeg-a":(1,1,job("success"))},
                         run_artifacts.effective_workers(history,{row["id"]},{1}))
        history.append((3,{},[job("failure")]))
        self.assertEqual({"ffmpeg-a":(3,3,job("failure"))},
                         run_artifacts.effective_workers(history,{row["id"]},{1,3}))
        with self.assertRaisesRegex(ValueError,"Ambiguous"):
            run_artifacts.effective_workers([(1,{},[job("success"),job("skipped")])],
                                            {row["id"]},{1})

    def test_root_plan_generation_failure_never_falls_back_for_publication(self):
        def job(name,status="success"):
            return {"name":name,"conclusion":status,"started_at":"2026-11-30T00:00:00Z"}
        history=[(1,{},[job("plan")]),(2,{},[job("plan","failure")])]
        artifacts=[{"name":"ffbuild-plans-a1","created_at":"2026-11-30T01:00:00Z"}]
        self.assertEqual({1:artifacts[0],2:None},run_artifacts.plan_generations(history,artifacts))
        with patch.object(run_artifacts,"attempts",return_value=iter(history)):
            self.assertIsNone(run_artifacts.plan_artifact(1,2,artifacts))
        history[1][2].append(job("build / plan"))
        with self.assertRaisesRegex(ValueError,"Ambiguous root Plan"):
            run_artifacts.plan_generations(history,artifacts)


    def test_prior_pin_survives_a_newer_plan_that_omits_the_version(self):
        from ffbuild.release_trigger import prior_source_pins
        from ffbuild.catalog import write_json
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            artifacts=[]
            history=[]
            for attempt,version in [(1,"master"),(2,"8.1.3")]:
                started="2026-12-01T01:00:00Z"
                name=f"ffbuild-plans-a{attempt}"
                request={"yaml":version,"date":"2026-12-01","production":True,
                         "repository_commit":SHA,"plan_attempt":attempt,
                         "ref":"n9.2-1-gabcdef0" if version=="master" else "",
                         "commit":"b"*40 if version=="master" else "",
                         "sha512":"c"*128 if version=="master" else ""}
                write_json(root/name/"versions"/version/"ffbuild-plan.json",
                      {"schema":3,"required":[],"jobs":[],"reuse":[],"request":request})
                artifacts.append({"name":name,"created_at":started,"id":attempt,"digest":"d"*64})
                history.append((attempt,{},[{"name":"plan","conclusion":"success","started_at":started}]))
            def download(run_id,name,dest):
                import shutil
                shutil.copytree(root/name,dest,dirs_exist_ok=True)
            env={"GITHUB_RUN_ID":"42","GITHUB_RUN_ATTEMPT":"3","GITHUB_SHA":SHA}
            with patch.object(run_artifacts,"attempts",return_value=iter(history)), \
                 patch.object(github,"repository",return_value=REPO), \
                 patch.object(github,"collection",return_value=artifacts), \
                 patch.object(github,"download_artifact",side_effect=download):
                pins=prior_source_pins(env)
            self.assertEqual({"master","8.1.3"},set(pins))
            self.assertEqual("b"*40,pins["master"]["commit"])
            self.assertEqual("2026-12-01",pins["master"]["date"])

    def test_shared_plan_artifact_recovers_only_selected_version_and_latest_workers(self):
        from ffbuild.autoheal.collect import production_request
        import shutil
        from ffbuild.recipe_plan import make_version_plan
        from ffbuild.catalog import write_json
        from ffbuild.recipe import overlay_identity
        from ffbuild.targets import select_targets
        from ffbuild.state import PublishedState
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "shared"
            requests = {}
            histories = [[], []]
            artifacts = [{"name": "ffbuild-plans-a1", "created_at": "2026-12-01T01:00:00Z"}]
            started = "2026-12-01T00:00:00Z"
            histories[0].append({"name": "plan", "conclusion": "success", "started_at": started})
            for version in ("8.1.3", "9.1"):
                request = {"yaml": version, "date": "2026-12-01", "repository_commit": SHA,
                           "production": True, "plan_attempt": 1}
                plan, _ = make_version_plan(version, request=request, targets=select_targets(arch="x64-windows"),
                    state=PublishedState(directory=root / "data"), force=True,
                    destination=artifact, overlays=overlay_identity())
                requests[version] = plan
                write_json(artifact / "versions" / version / "ffbuild-plan.json", plan)
                for index, row in enumerate(plan["jobs"]):
                    # Retry one worker, keeping earlier successful siblings.
                    attempt = 2 if index == 0 and version == "8.1.3" else 1
                    from native_fixture import successful_worker, sdk_report_fixture, distribution_names
                    job = successful_worker(row, job_id=len(artifacts)+1, started=started)
                    job["name"] = f"build-{version} / " + job["name"]
                    if attempt == 2:
                        histories[0].append(dict(job, conclusion="failure"))
                    histories[attempt-1].append(job)
                    name = f"{row['id']}-a{attempt}"
                    distribution = {"name": name, "created_at": "2026-12-01T01:00:00Z",
                                    "id": len(artifacts)+1, "digest": "sha256:"+"e"*64}
                    artifacts.append(distribution)
                    folder = root / name
                    folder.mkdir()
                    for name in distribution_names(row):
                        (folder / name).write_text("fixture", encoding="utf-8")
                    from ffbuild.acceptance import record_worker
                    reports = {}
                    for suite in ("verify-sdk", "verify-installed-sdk") if row["linkage"] == "static" else ("verify-sdk",):
                        report = root / (suite+".json")
                        write_json(report, sdk_report_fixture(row,suite))
                        reports[suite] = report
                    evidence = record_worker(artifact/"versions"/version/"ffbuild-plan.json", row,
                        folder, run_id=1, attempt=attempt, repository_commit=SHA, plan_attempt=1,
                        artifact=distribution, reports=reports)
                    evidence_name = f"acceptance-a{attempt}-{row['id']}"
                    artifacts.append({"name":evidence_name, "created_at":"2026-12-01T01:00:00Z"})
                    write_json(root/evidence_name/"worker-acceptance.json", evidence)
            history = [(i+1, {}, jobs) for i,jobs in enumerate(histories)]
            def download(run_id, name, dest):
                shutil.copytree(artifact if name == "ffbuild-plans-a1" else root/name, dest, dirs_exist_ok=True)
            from native_fixture import simulated_worker_steps
            with patch.object(run_artifacts,"worker_step_names",side_effect=simulated_worker_steps), \
                 patch.object(run_artifacts,"attempts",side_effect=lambda *a: iter(history)), \
                 patch.object(github,"repository",return_value=REPO), \
                 patch.object(github,"collection",return_value=artifacts), \
                 patch.object(github,"download_artifact",side_effect=download), \
                 patch.dict(os.environ, {"GITHUB_RUN_ID":"1","GITHUB_RUN_ATTEMPT":"2","GITHUB_SHA":SHA}):
                chosen = run_artifacts.plan_artifact(1, 2, artifacts, expected=1)
                self.assertEqual("ffbuild-plans-a1", chosen[1]["name"])
                plan = json.loads(plan_file(artifact,"8.1.3").read_text(encoding="utf-8"))
                self.assertEqual(requests["8.1.3"], plan)
                self.assertEqual(plan["request"], production_request(
                    {"path":".github/workflows/build-all.yml","name":"Build All", "head_branch":"main", "head_sha":SHA, "event":"push"}, plan))
                from ffbuild.worker_reuse import collect_release
                collect_release(1, root/"collected", root/"plan.json", "8.1.3")
                self.assertEqual(requests["8.1.3"],json.loads((root/"plan.json").read_text()))
                self.assertEqual({name for r in plan["jobs"] for name in distribution_names(r)},
                                 {f.name for f in (root/"collected").iterdir()})
                # New global Plan invalidates the previous generation.
                history.append((3,{},[{"name":"plan","conclusion":"success","started_at":started}]))
                artifacts.append({"name":"ffbuild-plans-a3","created_at":"2026-12-01T01:00:00Z"})
                self.assertIsNone(run_artifacts.plan_artifact(1,3,artifacts,expected=1))


class ScannerLifecycle(unittest.TestCase):
    def test_template_upgrade_preserves_existing_child_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"ffmpeg").mkdir()
            (root/"patches").mkdir()
            (root/"patches/placeholder").write_text("")
            (root/"ffmpeg/base.yaml").write_text("{}")
            (root/"ffmpeg/10.0.yaml").write_text("extends: base\npatches: []\n")
            (root/"ffmpeg/10.0.1.yaml").write_text(yaml.safe_dump({"source":{"method":"git","repo":"ffmpeg/ffmpeg","ref":"n"+chr(36)+"{VERSION}","sha512":"d"*128}}))
            def git(*args): return subprocess.check_output(["git",*args],cwd=root,text=True).strip()
            git("init","-q","-b","main");git("config","user.name","test");git("config","user.email","test@example.invalid");git("add",".");git("commit","-qm","base")
            base=git("rev-parse","HEAD")
            with patch.object(updates,"ROOT",root):
                docs=updates._proposal_documents("10.0","c"*128)
            self.assertEqual("base",docs["10.0"]["extends"])
            (root/"ffmpeg/10.0.yaml").write_text(yaml.safe_dump(docs["10.0"]))
            git("add",".");git("commit","-qm","proposal")
            self.assertEqual(["ffmpeg/10.0.yaml"],check_pr({"10.0":True},base,git("rev-parse","HEAD"),root))
            with self.assertRaisesRegex(ValueError,"source identity"):
                check_pr({"10.0":False},base,git("rev-parse","HEAD"),root)

    def test_recover_orphan_from_real_git_objects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"repo";remote=Path(tmp)/"remote.git"
            root.mkdir();(root/"ffmpeg").mkdir();(root/"patches").mkdir()
            (root/"patches/placeholder").write_text("")
            (root/"ffmpeg/base.yaml").write_text("{}")
            (root/"ffmpeg/10.0.yaml").write_text("extends: base\npatches: []\n")
            def git(*args):return subprocess.check_output(["git",*map(str,args)],cwd=root,text=True,stderr=subprocess.DEVNULL).strip()
            git("init","-q","-b","main");git("init","--bare","-q",remote)
            git("config","user.name","test");git("config","user.email","test@example.invalid")
            git("add",".");git("commit","-qm","base");base=git("rev-parse","HEAD")
            git("remote","add","origin",remote);git("push","-u","origin","main")
            branch="auto/ffmpeg-10.0.1";git("switch","-c",branch)
            with patch.object(updates,"ROOT",root):
                docs=updates._proposal_documents("10.0.1","c"*128)
            for name,doc in docs.items():
                (root/f"ffmpeg/{name}.yaml").write_text(yaml.safe_dump(doc))
            git("add",".");git("commit","-qm","feat(ffmpeg): propose 10.0.1 build spec")
            sha=git("rev-parse","HEAD");git("push","origin",branch);git("switch","main")
            info={"author":{"login":BOT},"committer":{"login":BOT},"commit":{"message":"feat(ffmpeg): propose 10.0.1 build spec"},"parents":[{"sha":base}]}
            with patch.dict(os.environ,{"GITHUB_REPOSITORY":REPO}),patch.object(updates,"ROOT",root),patch.object(github,"api",return_value=info):
                recovered=updates._recover_proposal("10.0.1",branch,sha+"\trefs/heads/"+branch,base,"c"*128)
                self.assertEqual(docs,recovered)
                with self.assertRaisesRegex(ValueError,"content differs"):
                    updates._recover_proposal("10.0.1",branch,sha+"\trefs/heads/"+branch,base,"d"*128)
            self.assertEqual(base,git("rev-parse","HEAD"))

    def test_orphan_failure_does_not_block_next_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/"ffmpeg").mkdir()
            def fake_git(*args):
                return subprocess.CompletedProcess([],0,SHA if args[0]=="rev-parse" else SHA+"\t"+args[-1],"")
            result=subprocess.CompletedProcess([],0,"exists","")
            with patch.dict(os.environ,{"GH_TOKEN":"mock","GITHUB_REPOSITORY":REPO}),patch.object(updates,"ROOT",root),patch.object(updates,"_git",side_effect=fake_git),patch.object(updates.subprocess,"run",return_value=result),patch.object(github,"api",return_value=[]),patch.object(updates,"_recover_proposal",side_effect=[ValueError("untrusted orphan"),{"9.1.1":{"extends":"9.1"}}]) as recover,patch.object(updates,"_create_proposal") as create,patch("ffbuild.github.ensure_label",return_value="version:9.1.1"):
                from contextlib import redirect_stdout
                from io import StringIO
                with redirect_stdout(StringIO()) as stdout, self.assertRaisesRegex(ValueError,"untrusted orphan"):
                    updates.apply_versions(["8.1.4","9.1.1"],sha512="c"*128)
                self.assertIn("::error::8.1.4: untrusted orphan", stdout.getvalue())
                self.assertEqual(2,recover.call_count)
                self.assertEqual("9.1.1",create.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

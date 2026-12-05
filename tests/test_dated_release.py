"""Dated public artifacts, immutable releases and incremental native ABI reuse."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from ffbuild import github
from unittest.mock import patch

import yaml

from compliance_fixture import make_compliance_fixture
from ffbuild.identity import archive_name, record_release_tag, variant_name, audit_name
from ffbuild.package import package_job
from ffbuild.compliance import PUBLIC_COPYRIGHT, PUBLIC_SPDX, _source_provenance
from ffbuild.planner import plan_builds
from ffbuild.publication import publish, _release_assets
from ffbuild.github import release_by_tag
from ffbuild.state import PublishedState
from ffbuild import catalog
from ffbuild.catalog import register_release
from native_fixture import recipe_fixture


def make_variant(root, date, triplet, linkage, abi_input, *, version="9.1", channel="release"):
    root.mkdir(parents=True)
    job = {
        "yaml": "master" if channel == "master" else version,
        "version": version, "release_date": date, "triplet": triplet,
        "port": "ffmpeg", "package": "ffmpeg[base]",
        "features": ["base"], "license": "lgpl", "linkage": linkage,
    }
    if channel == "master":
        job["source_pin"]={"repository":"ffmpeg/ffmpeg","ref":"a"*40,"sha512":"b"*128}
    recipe_fixture(job,hashlib.sha256(abi_input).hexdigest())
    package = root / "package"
    copyright = package / "share/ffmpeg/copyright"
    copyright.parent.mkdir(parents=True)
    copyright.write_text("GNU LESSER GENERAL PUBLIC LICENSE\nVersion 3\n", encoding="utf-8")
    (copyright.parent / "vcpkg_abi_info.txt").write_bytes(abi_input)
    (package / "CONTROL").write_text(f"Package: ffmpeg\nVersion: {version}\n\n" +
        "\n\n".join("Feature: "+f for f in job["features"])+"\n", encoding="utf-8")
    (package / "BUILD_INFO").write_text("LibraryLinkage: " + ("dynamic" if linkage == "shared" else "static") + "\n", encoding="utf-8")
    (package / "bin").mkdir()
    (package / "bin/ffmpeg.exe").write_bytes(abi_input)
    installed, source = make_compliance_fixture(root, job, copyright)
    return job, package, installed, source


def package_variant(variant, output):
    job, package, installed, source = variant
    file = package_job(package, job, output, installed_root=installed, source_tree=source)
    return yaml.safe_load(file.read_text(encoding="utf-8"))


class DatedPublication(unittest.TestCase):
    def test_offline_batch_rejects_mixed_source_pins(self):
        from ffbuild.distribution import prepare_batch
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            out=root/"out"
            package_variant(make_variant(root/"one","2026-12-04","x64-windows","static",b"one"),out)
            two=package_variant(make_variant(root/"two","2026-12-04","arm64-windows","static",b"two"),out)
            two["source_pin"]["sha512"]="c"*128
            (out/(two["variant_id"]+".var.yaml")).write_text(yaml.safe_dump(two),encoding="utf-8")
            # Exercise batch validation separately from byte/provenance checks.
            with patch("ffbuild.distribution.verify_distribution"):
                with self.assertRaisesRegex(ValueError,"Mixed release identities"):
                    prepare_batch(out)

    def test_distribution_metadata_name_binds_exact_variant(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            variant=make_variant(root/"build","2026-12-04","x64-windows","static",b"fixture")
            out=root/"out"
            package_variant(variant,out)
            metadata, = out.glob("*.var.yaml")
            metadata.rename(out/"ffmpeg-other.var.yaml")
            with self.assertRaisesRegex(ValueError,"metadata filename differs"):
                publish(artifacts_dir=out,data_dir=root/"data",dry_run=True)

    def test_promoted_worker_preserves_build_date_and_payload(self):
        from ffbuild.acceptance import target_identity, payload_hashes
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            variant = make_variant(root/"build","2026-12-03","x64-windows","static",b"fixture")
            job = variant[0]
            job.update(recipe_hash="a"*64,
                       source_pin={"repository":"ffmpeg/ffmpeg","ref":"n9.1","sha512":_source_provenance(job)["source_sha512"]})
            job["id"] = variant_name(job["version"],0,job["triplet"],job["linkage"],job["license"],
                                     recipe_hash=job["recipe_hash"])
            out = root/"out"
            producer="d"*40
            with patch.dict(os.environ,{"GITHUB_SHA":producer,"GITHUB_REPOSITORY":"test/repo"}):
                record = package_variant(variant,out)
            current = dict(job,release_date="2026-12-04")
            evidence = {"target":target_identity(current),"variant":job["id"],"files":payload_hashes(out),
                        "repository_commit":producer}
            plan = {"schema":3,"required":[current],"jobs":[],"reuse":[
                {"id":current["id"],"worker":{"release_date":job["release_date"],"record":evidence}}]}
            path = root/"plan.json"
            path.write_text(json.dumps(plan),encoding="utf-8")
            self.assertEqual(["ffmpeg-9.1-261204"],publish(artifacts_dir=out,data_dir=root/"data",
                             expected_plan=path,dry_run=True))
            self.assertEqual("2026-12-03",yaml.safe_load(next(out.glob("*.var.yaml")).read_text())["release_date"])
            # Real compliance archive verification in production context:
            # its original PR merge commit must remain unchanged.
            from ffbuild.distribution import verify_distribution
            with patch.dict(os.environ,{"FFBUILD_PUBLISH":"true","GITHUB_SHA":"e"*40,"GITHUB_REPOSITORY":"test/repo"}):
                self.assertEqual(["ffmpeg-9.1-261204"],publish(artifacts_dir=out,data_dir=root/"data",
                                 expected_plan=path,dry_run=True))
                verify_distribution(record,out,producer_commit=producer)
                with self.assertRaisesRegex(ValueError,"source recipes differ"):
                    verify_distribution(record,out)
                with self.assertRaisesRegex(ValueError,"source recipes differ"):
                    verify_distribution(record,out,producer_commit="f"*40)
            evidence["files"][job["id"]+".var.yaml"] = "0"*64
            path.write_text(json.dumps(plan),encoding="utf-8")
            with self.assertRaisesRegex(ValueError,"payload"):
                publish(artifacts_dir=out,data_dir=root/"data",expected_plan=path,dry_run=True)

    def test_worker_reuse_survives_expanded_publication_matrix(self):
        from ffbuild.acceptance import target_identity, payload_hashes
        from ffbuild.worker_reuse import apply_reuse
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            old=make_variant(root/"old","2026-12-03","x64-windows","static",b"original")
            out=root/"out"
            producer="d"*40
            with patch.dict(os.environ,{"GITHUB_SHA":producer,"GITHUB_REPOSITORY":"test/repo"}):
                original=package_variant(old,out)
            self.assertNotIn("expected_variants",old[0])
            self.assertNotIn("expected_variants",original)
            current=dict(old[0],release_date="2026-12-04")
            new=make_variant(root/"new","2026-12-04","arm64-windows","static",b"new")
            identity=target_identity(old[0])
            evidence={"target":identity,"variant":old[0]["id"],"files":payload_hashes(out),
                      "repository_commit":producer}
            plan=plan_builds({"schema":3,"jobs":[current,new[0]]},
                             state=PublishedState(directory=root/"data"),force=True)
            apply_reuse(plan,{identity:{"release_date":"2026-12-03","record":evidence}})
            self.assertEqual([new[0]["id"]],plan["jobs"])
            self.assertEqual(1,len(plan["reuse"]))
            package_variant(new,out)
            file=root/"plan.json"
            file.write_text(json.dumps(plan))
            before={p.name:p.read_bytes() for p in out.iterdir()}
            self.assertEqual(["ffmpeg-9.1-261204"],publish(artifacts_dir=out,data_dir=root/"data",
                             expected_plan=file,dry_run=True))
            self.assertEqual(before,{p.name:p.read_bytes() for p in out.iterdir()})

    def test_production_tag_only_after_verified_complete_batch(self):
        self._verified_production_batch("workflow_dispatch", "Build Release")

    def test_build_all_push_publishes_verified_complete_batch(self):
        self._verified_production_batch("push", "Build All")

    def test_build_all_dispatch_publishes_verified_complete_batch(self):
        self._verified_production_batch("workflow_dispatch", "Build All")

    def _verified_production_batch(self, event_name, workflow):
        from ffbuild.targets import build_requests
        from ffbuild import release_trigger
        day = "2026-11-25"
        commit = "a"*40
        request = {"yaml":"9.1","date":day,"repository_commit":commit,
                   "production":True,"ref":"","commit":"","sha512":""}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            (data / ".git").mkdir()
            catalog.write_json(data / "index.json", {"schema":1,"releases":[],"master":[]})
            out = root / "out"
            out.mkdir()
            rows, blocked = build_requests(version="9.1", release_date=day)
            self.assertEqual(16, len(rows))
            self.assertFalse(blocked)
            for i,row in enumerate(rows):
                recipe_fixture(row,hashlib.sha256(str(i).encode()).hexdigest())
                record = dict(row, variant_id=row["id"], channel="release", package_format=1,
                              arch=row["triplet"].split("-")[0],package_spec=row["package"])
                record["assets"] = {}
                for kind in (("binary","debug") if row["linkage"]=="shared" else ("binary",)):
                    name = archive_name(record,kind=kind)
                    payload = (name+" fixture").encode()
                    (out/name).write_bytes(payload)
                    record["assets"][kind] = {"file":name,"size":len(payload),"digest":"sha256:"+hashlib.sha256(payload).hexdigest()}
                (out/(row["id"]+".var.yaml")).write_text(yaml.safe_dump(record),encoding="utf-8")
            plan = root/"plan.json"
            plan.write_text(json.dumps({"schema":3,"required":rows,"jobs":[row["id"] for row in rows],"reuse":[],"request":request}),encoding="utf-8")
            env = {"FFBUILD_PUBLISH":"true","FFBUILD_PUBLISH_VERSION":"9.1",
                   "FFBUILD_PUBLISH_DATE":day,"GITHUB_REF":"refs/heads/main",
                   "GITHUB_EVENT_NAME":event_name,"GITHUB_WORKFLOW":workflow,"GITHUB_SHA":commit,
                   "GITHUB_WORKFLOW_REF":"test/repo/.github/workflows/"+workflow.lower().replace(" ","-")+".yml@refs/heads/main",
                   "GH_TOKEN":"mock","GITHUB_REPOSITORY":"test/repo"}
            actions=[]
            def verified(*args,**kwargs):
                actions.append("verified")
            def allocate(*args):
                self.assertEqual(16,actions.count("verified"))
                actions.append("allocate")
                return "ffmpeg-9.1-261125R2",False
            def write(*args, **kwargs):
                self.assertEqual("allocate",actions[-1])
                actions.append("tag")
            def release(*args,**kwargs):
                self.assertEqual("allocate",actions[-1])
                self.assertEqual(24,len(args[1]))
                self.assertEqual(commit,kwargs["target_commitish"])
                kwargs["write_tag"]()
                actions.append("release")
                return {f.name: catalog.github_asset_url(args[0], f.name, repository="test/repo") for f in args[1]}
            with (patch.dict(os.environ,env),
                  patch("ffbuild.distribution.verify_distribution",side_effect=verified),
                  patch("ffbuild.publication.git_text",return_value=commit),
                  patch.object(release_trigger,"publication_tag_candidate",side_effect=allocate) as alloc,
                  patch.object(release_trigger,"write_publication_tag",side_effect=write) as create,
                  patch("ffbuild.github.release_by_tag",return_value=None),
                  patch("ffbuild.publication._release_assets",side_effect=release) as upload,
                  patch("ffbuild.publication._push_data") as push_data):
                file = next(out.glob("*.var.yaml"))
                text = file.read_bytes()
                file.unlink()
                with self.assertRaisesRegex(RuntimeError,"Missing planned"):
                    publish(artifacts_dir=out,data_dir=data,expected_plan=plan)
                alloc.assert_not_called()
                create.assert_not_called()
                file.write_bytes(text)
                original_plan=plan.read_bytes()
                target=rows[0]
                metadata=out/(target["id"]+".var.yaml")
                original_metadata=metadata.read_bytes()
                altered=json.loads(original_plan)
                for item in altered["required"]:
                    if item["id"]==target["id"]:
                        item["features"].append("unplanned-feature")
                        item["features"].sort()
                altered_record=yaml.safe_load(original_metadata)
                altered_record["features"]=altered["required"][0]["features"]
                metadata.write_text(yaml.safe_dump(altered_record),encoding="utf-8")
                plan.write_text(json.dumps(altered),encoding="utf-8")
                with self.assertRaisesRegex(ValueError,"Production target recipe"):
                    publish(artifacts_dir=out,data_dir=data,expected_plan=plan)
                alloc.assert_not_called()
                create.assert_not_called()
                upload.assert_not_called()
                push_data.assert_not_called()
                metadata.write_bytes(original_metadata)
                plan.write_bytes(original_plan)
                if workflow == "Build All":
                    if event_name == "push":
                        for change in (
                            {"GITHUB_WORKFLOW_REF":"test/repo/.github/workflows/build-release.yml@refs/heads/main"},
                            {"GITHUB_WORKFLOW_REF":""},
                            {"GITHUB_WORKFLOW_REF":"foreign/repo/.github/workflows/build-all.yml@refs/heads/main"},
                            {"GITHUB_REF":"refs/heads/feature"},
                            {"GITHUB_REF":"refs/tags/ffmpeg-9.1"},
                            {"GITHUB_EVENT_NAME":"pull_request"},
                            {"GITHUB_SHA":"b"*40},
                        ):
                            with self.subTest(change=change), patch.dict(os.environ,change):
                                with self.assertRaisesRegex(ValueError,"Publication differs"):
                                    publish(artifacts_dir=out,data_dir=data,expected_plan=plan)
                                alloc.assert_not_called()
                                create.assert_not_called()
                                upload.assert_not_called()
                                push_data.assert_not_called()
                    actions.clear()
                    with patch.object(release_trigger,"automatic_publication_allowed",return_value=False) as allowed:
                        self.assertEqual([],publish(artifacts_dir=out,data_dir=data,expected_plan=plan))
                        allowed.assert_called_once_with("9.1",commit)
                        alloc.assert_not_called()
                        create.assert_not_called()
                        upload.assert_not_called()
                        push_data.assert_not_called()
                        self.assertEqual([],catalog.manifest(data)["releases"])
                actions.clear()
                with patch.object(release_trigger,"automatic_publication_allowed",return_value=True) as allowed:
                    self.assertEqual(["ffmpeg-9.1-261125R2"],
                        publish(artifacts_dir=out,data_dir=data,expected_plan=plan))
                    allowed.assert_called_once_with("9.1",commit if workflow == "Build All" else "")
                upload.assert_called_once()
                push_data.assert_called_once()
                create.assert_called_once()
                self.assertEqual(["allocate","tag","release"],actions[-3:])
                shard = catalog.load_shard(data,"releases","9.1")
                self.assertEqual("ffmpeg-9.1-261125R2",shard["releases"][0]["tag"])
                self.assertEqual(16,len(shard["releases"][0]["variants"]))
                self.assertTrue(all("/ffmpeg-9.1-261125R2/" in a["url"] for a in catalog.release_assets(shard["releases"][0])))

    def test_public_naming_and_master(self):
        row = {"version": "9.1", "triplet": "arm64-windows", "linkage": "shared",
               "license": "gpl", "release_date": "2026-11-25"}
        self.assertEqual("ffmpeg-9.1_arm64-windows-shared-gpl-261125.zip", archive_name(row))
        self.assertEqual("ffmpeg-9.1_arm64-windows-shared-gpl-debug-261125.zip", archive_name(row, kind="debug"))
        self.assertEqual("ffmpeg-9.1-261125", record_release_tag(row))
        row.update(channel="master", version="9.2-123-gabc")
        self.assertEqual("ffmpeg-master_arm64-windows-shared-gpl-debug-261125.zip", archive_name(row, kind="debug"))
        self.assertEqual("ffmpeg-master-261125", record_release_tag(row))
        row["release_date"] = "2026-02-30"
        with self.assertRaises(ValueError):
            archive_name(row)

    def test_incremental_reuse_only_zip_and_preserve_original_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = make_variant(root / "old", "2026-11-24", "x64-windows", "shared", b"old shared")
            old_dir = root / "old_assets"
            prior = package_variant(old, old_dir)
            data = root / "data"
            (data / ".git").mkdir(parents=True)
            register_release(data, [dict(prior, expected_variants=1)])
            unchanged = dict(old[0], release_date="2026-11-25")
            new = make_variant(root / "new", "2026-11-25", "arm64-windows", "static", b"new static")
            result = plan_builds({"schema": 3, "jobs": [unchanged, new[0]]},
                                 state=PublishedState(directory=data))
            self.assertEqual([new[0]["id"]], result["jobs"])
            self.assertEqual(1, len(result["reuse"]))
            output = root / "new_assets"
            fresh = package_variant(new, output)
            self.assertEqual({"binary"}, set(fresh["assets"]))
            plan = root / "plan.json"
            plan.write_text(json.dumps(result), encoding="utf-8")
            uploads = []
            def fetch(source, directory):
                from ffbuild.distribution import verify_distribution
                self.assertEqual(prior["assets"], source["assets"])
                for asset in source["assets"].values():
                    shutil.copyfile(old_dir / asset["file"], directory / asset["file"])
                verify_distribution(source, directory, reused=True)
            def upload(tag, files, **kwargs):
                uploads.append((tag, {file.name: hashlib.sha256(file.read_bytes()).hexdigest() for file in files}))
                return {f.name: catalog.github_asset_url(tag, f.name, repository="test/repo") for f in files}
            with patch.dict(os.environ, {"GH_TOKEN": "mock", "GITHUB_REPOSITORY": "test/repo"}), \
                 patch("ffbuild.publication._fetch_reused", side_effect=fetch), \
                 patch("ffbuild.publication._release_assets", side_effect=upload), \
                 patch("ffbuild.publication._push_data"):
                self.assertEqual(["ffmpeg-9.1-261125"], publish(artifacts_dir=output, data_dir=data, expected_plan=plan))
            self.assertEqual(1, len(uploads))
            self.assertEqual(3, len(uploads[0][1]))
            for asset in prior["assets"].values():
                self.assertEqual(asset["digest"].removeprefix("sha256:"), uploads[0][1][asset["file"]])
            shard = catalog.load_shard(data, "releases", "9.1")
            rows = catalog.expanded("releases", "9.1", shard["releases"][0])
            stored = next(row for row in rows if row["triplet"] == prior["triplet"])
            self.assertEqual(prior["assets"], stored["assets"])
            self.assertNotIn("compliance", stored)
            self.assertTrue(all(p.suffix == ".json" for p in data.rglob("*") if p.is_file()))
            self.assertEqual("2026-11-24", stored["release_date"])
            self.assertEqual("2026-11-25", stored["publication_date"])
            self.assertEqual(2, len(rows))
            self.assertTrue(all("/ffmpeg-9.1-261125/" in a["url"] for a in catalog.release_assets(shard["releases"][0])))
            self.assertEqual("ffmpeg-9.1-261125", shard["releases"][0]["tag"])
            self.assertNotIn("revision", shard["releases"][0])
            self.assertEqual([], plan_builds({"schema": 3, "jobs": [unchanged, new[0]]},
                                            state=PublishedState(directory=data))["jobs"])

    def test_same_date_collision_rejected_before_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = make_variant(root / "old", "2026-11-25", "x64-windows", "static", b"old")
            prior = package_variant(old, root / "old_assets")
            data = root / "data"
            (data / ".git").mkdir(parents=True)
            register_release(data, [dict(prior, expected_variants=1)])
            new = make_variant(root / "new", "2026-11-25", "x64-windows", "static", b"new")
            package_variant(new, root / "new_assets")
            with patch.dict(os.environ, {"GH_TOKEN": "mock", "GITHUB_REPOSITORY": "test/repo"}), \
                 patch("ffbuild.publication._release_assets") as upload:
                with self.assertRaisesRegex(ValueError, "different build"):
                    publish(artifacts_dir=root / "new_assets", data_dir=data)
                upload.assert_not_called()

    def test_draft_is_published_only_after_complete_verification(self):
        # Model the real REST behavior: public tag lookup is 404 even after
        # successful draft creation; the POST response identifies the draft.
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "artifact.zip"
            file.write_bytes(b"payload")
            tag = "ffmpeg-9.1-261125"
            repo = "test/repo"
            remote = {}
            state = {"created": False, "draft": True, "tag_reads": 0}
            release_id = 42
            def response(value):
                return SimpleNamespace(returncode=0, stdout=json.dumps(value), stderr="")
            def release():
                return {"id": release_id, "tag_name": tag, "draft": state["draft"], "prerelease": False}
            def run(args, **kwargs):
                endpoint = args[2]
                if endpoint == f"repos/{repo}/releases/tags/{tag}":
                    state["tag_reads"] += 1
                    return SimpleNamespace(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)")
                if endpoint == "--paginate":
                    return response([[release()]] if state["created"] else [[]])
                if endpoint == f"repos/{repo}/git/ref/tags/{tag}":
                    return response({"ref": f"refs/tags/{tag}"})
                if endpoint == f"repos/{repo}/releases":
                    self.assertFalse(state["created"], "duplicate draft")
                    self.assertEqual("POST", args[args.index("--method")+1])
                    fields = json.loads(kwargs["input"])
                    self.assertEqual(tag, fields["tag_name"])
                    self.assertIs(fields["draft"], True)
                    state["created"] = True
                    return response(release())
                if endpoint.startswith(f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?"):
                    self.assertTrue(state["draft"])
                    self.assertEqual(str(file), args[args.index("--input")+1])
                    self.assertIn("Content-Type: application/zip", args)
                    self.assertNotIn(file.name, remote)
                    remote[file.name] = {"name": file.name, "size": file.stat().st_size,
                        "digest": "sha256:" + hashlib.sha256(file.read_bytes()).hexdigest(),
                        "browser_download_url": "https://example.com/artifact.zip"}
                    return response(remote[file.name])
                if endpoint == f"repos/{repo}/releases/{release_id}/assets?per_page=100&page=1":
                    return response(list(remote.values()))
                if endpoint == f"repos/{repo}/releases/{release_id}":
                    if "--method" in args:
                        self.assertEqual("PATCH", args[args.index("--method")+1])
                        fields = json.loads(kwargs["input"])
                        self.assertEqual(False, fields["draft"])
                        self.assertEqual(False, fields["prerelease"])
                        self.assertIn("**Source:**", fields["body"])
                        self.assertEqual({file.name}, set(remote))
                        state["draft"] = False
                    return response(release())
                self.fail(f"Unexpected request: {args}")
            with (patch.dict(os.environ, {"GITHUB_REPOSITORY": repo}),
                  patch("ffbuild.publication.subprocess.run", side_effect=run)):
                self.assertEqual({file.name: "https://example.com/artifact.zip"},
                    _release_assets(tag, [file], upstream_version="9.1"))
                self.assertFalse(state["draft"])
                self.assertEqual(1, state["tag_reads"])

    def test_production_staging_commits_tag_only_after_remote_assets(self):
        from ffbuild import publication
        from types import SimpleNamespace

        for failure in (None, "upload", "cancel", "digest", "tag", "publish", "lost-create", "lost-publish"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                files = [root / "binary.zip", root / "debug.zip"]
                for file in files:
                    file.write_bytes(file.name.encode())
                tag, commit, batch = "ffmpeg-9.1-261125", "a"*40, "b"*64
                repo, release_id = "test/repo", 42
                state = {"release": None, "tag": False, "assets": {}}
                events = []

                def response(value=None, returncode=0, stderr=""):
                    return SimpleNamespace(returncode=returncode, stdout=json.dumps(value), stderr=stderr)

                def run(args, **kwargs):
                    endpoint = args[2]
                    if endpoint == f"repos/{repo}/releases/tags/{tag}":
                        return response(state["release"]) if state["release"] and not state["release"]["draft"] else response(returncode=1, stderr="HTTP 404")
                    if endpoint == "--paginate":
                        return response([[state["release"]]] if state["release"] else [[]])
                    if endpoint == f"repos/{repo}/releases":
                        self.assertFalse(state["tag"])
                        self.assertIsNone(state["release"])
                        fields = json.loads(kwargs["input"])
                        self.assertTrue(fields["draft"])
                        self.assertEqual(commit, fields["target_commitish"])
                        self.assertTrue(fields["body"].endswith(publication._staging_marker(batch)))
                        state["release"] = dict(fields, id=release_id)
                        events.append("stage")
                        if failure == "lost-create":
                            raise RuntimeError("lost-create")
                        return response(state["release"])
                    if endpoint.startswith(f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?"):
                        self.assertTrue(state["release"]["draft"])
                        self.assertFalse(state["tag"])
                        file = Path(args[args.index("--input")+1])
                        if failure == "upload" and file == files[1]:
                            raise RuntimeError("upload")
                        if failure == "cancel" and file == files[1]:
                            raise KeyboardInterrupt()
                        state["assets"][file.name] = {"name": file.name, "size": file.stat().st_size,
                            "digest": "sha256:" + ("0"*64 if failure == "digest" else hashlib.sha256(file.read_bytes()).hexdigest()),
                            "browser_download_url": f"https://example.com/{file.name}"}
                        events.append("upload")
                        return response(state["assets"][file.name])
                    if endpoint == f"repos/{repo}/releases/{release_id}/assets?per_page=100&page=1":
                        return response(list(state["assets"].values()))
                    if endpoint == f"repos/{repo}/releases/{release_id}":
                        if "--method" in args:
                            method = args[args.index("--method")+1]
                            if method == "DELETE":
                                self.assertTrue(state["release"]["draft"])
                                state["release"] = None
                                events.append("delete")
                                return response()
                            self.assertEqual("PATCH", method)
                            self.assertTrue(state["tag"])
                            self.assertEqual({f.name for f in files}, set(state["assets"]))
                            fields = json.loads(kwargs["input"])
                            self.assertFalse(fields["draft"])
                            self.assertNotIn(publication._staging_marker(batch), fields["body"])
                            if failure == "publish":
                                raise RuntimeError("publish")
                            state["release"].update(fields)
                            events.append("publish")
                            if failure == "lost-publish":
                                raise RuntimeError("lost-publish")
                        return response(state["release"])
                    self.fail(f"Unexpected request: {args}")

                def write_tag():
                    self.assertEqual({f.name for f in files}, set(state["assets"]))
                    self.assertTrue(state["release"]["draft"])
                    if failure == "tag":
                        raise RuntimeError("tag")
                    state["tag"] = True
                    events.append("tag")

                with (patch.dict(os.environ, {"GITHUB_REPOSITORY": repo}),
                      patch.object(publication.subprocess, "run", side_effect=run)):
                    def publish_batch():
                        return publication._release_assets(tag, files, upstream_version="9.1",
                            target_commitish=commit, batch=batch, write_tag=write_tag)
                    if failure is None:
                        self.assertEqual({f.name:f"https://example.com/{f.name}" for f in files}, publish_batch())
                        self.assertEqual(["stage","upload","upload","tag","publish"], events)
                        self.assertFalse(state["release"]["draft"])
                    else:
                        with self.assertRaises((RuntimeError, ValueError, KeyboardInterrupt)):
                            publish_batch()
                        if failure == "lost-publish":
                            self.assertFalse(state["release"]["draft"])
                            self.assertNotIn("delete", events)
                        else:
                            self.assertIsNone(state["release"])
                            self.assertEqual("delete", events[-1])
                            self.assertEqual(failure == "publish", state["tag"])

    def test_exact_tagless_staging_can_recover_after_interruption(self):
        from ffbuild import publication
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "asset.zip"
            file.write_bytes(b"asset")
            tag, commit, batch = "ffmpeg-9.1-261125", "a"*40, "b"*64
            stage = {"id": 42, "tag_name": tag, "draft": True, "prerelease": False,
                     "target_commitish": commit, "body": publication._staging_marker(batch)}
            public = dict(stage, draft=False, body="")
            remote = {file.name: {"size": 5, "digest": "sha256:" + hashlib.sha256(b"asset").hexdigest(),
                                  "browser_download_url": "https://example.com/asset.zip"}}
            events = []
            with (patch.object(github, "release_by_tag", return_value=stage),
                  patch.object(github, "release_by_id", side_effect=[stage, public]),
                  patch.object(github, "release_asset_list", return_value=remote),
                  patch.object(publication, "_create_draft") as create,
                  patch.object(github, "upload_release_asset") as upload,
                  patch.object(publication, "_publish_draft", side_effect=lambda *a, **kw: events.append("publish"))):
                self.assertEqual({file.name: remote[file.name]["browser_download_url"]},
                    publication._release_assets(tag, [file], upstream_version="9.1",
                        target_commitish=commit, batch=batch, write_tag=lambda: events.append("tag")))
                self.assertEqual(["tag", "publish"], events)
                create.assert_not_called()
                upload.assert_not_called()

    def test_tagless_foreign_release_is_not_modified(self):
        from ffbuild import publication
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "asset.zip"
            file.write_bytes(b"asset")
            tag = "ffmpeg-9.1-261125"
            foreign = {"id": 42, "tag_name": tag, "draft": True, "prerelease": False,
                       "target_commitish": "a"*40, "body": "maintainer draft"}
            with (patch.object(github, "release_by_tag", return_value=foreign),
                  patch.object(github, "release_by_id", return_value=foreign),
                  patch.object(publication, "_create_draft") as create,
                  patch.object(github, "upload_release_asset") as upload,
                  patch.object(publication, "_discard_staging") as delete,
                  patch.object(publication, "_publish_draft") as finish):
                with self.assertRaisesRegex(ValueError, "without the expected verified tag"):
                    publication._release_assets(tag, [file], upstream_version="9.1",
                        target_commitish="a"*40, batch="b"*64, write_tag=lambda: self.fail("tag written"))
                with self.assertRaisesRegex(ValueError,"different publication batch"):
                    publication._release_assets(tag,[file],upstream_version="9.1",
                                                target_commitish="a"*40,batch="b"*64)
                for action in (create, upload, delete, finish):
                    action.assert_not_called()

    def test_missing_asset_cannot_start_staging(self):
        from ffbuild import publication
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "missing.zip"
            with patch.object(github, "release_by_tag") as lookup:
                with self.assertRaisesRegex(ValueError, "Invalid Release asset"):
                    publication._release_assets("ffmpeg-9.1-261125", [file], upstream_version="9.1",
                        target_commitish="a"*40, batch="b"*64,
                        write_tag=lambda: self.fail("tag written"))
                lookup.assert_not_called()

    def test_existing_draft_is_resumed_by_release_id(self):
        from ffbuild import publication
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp)/"fixture.zip"
            file.write_bytes(b"fixture")
            tag = "ffmpeg-9.1-261125"
            draft = {"id": 42, "tag_name": tag, "draft": True, "prerelease": False}
            public = dict(draft, draft=False)
            asset = {"size": 7, "digest": "sha256:" + hashlib.sha256(b"fixture").hexdigest(),
                     "browser_download_url": "https://example.com/fixture.zip"}
            with (patch.object(github, "release_by_tag", return_value=draft),
                  patch.object(github, "release_by_id", side_effect=[draft, public]) as lookup,
                  patch.object(github, "release_asset_list", return_value={file.name: asset}),
                  patch.object(publication, "_create_draft") as create,
                  patch.object(github, "upload_release_asset") as upload,
                  patch.object(publication, "_publish_draft") as finish):
                self.assertEqual({file.name: asset["browser_download_url"]},
                    publication._release_assets(tag, [file], upstream_version="9.1"))
                create.assert_not_called()
                upload.assert_not_called()
                finish.assert_called_once()
                self.assertEqual((42, tag), finish.call_args.args)
                self.assertFalse(finish.call_args.kwargs["snapshot"])
                self.assertIn("**Source:**", finish.call_args.kwargs["notes"])
                self.assertEqual(2, lookup.call_count)
                self.assertEqual((42, tag), lookup.call_args.args)

    def test_verified_release_publishes_real_download_matrix_then_updates_latest(self):
        from ffbuild import publication
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "ffmpeg-9.1_x64-windows-static-lgpl-261203.zip"
            file.write_bytes(b"verified-package")
            tag, commit, batch = "ffmpeg-9.1-261203", "a"*40, "b"*64
            record = {
                "triplet": "x64-windows", "linkage": "static", "license": "lgpl",
                "version": "9.1", "assets": {"binary": {
                    "file": file.name, "size": file.stat().st_size,
                    "digest": "sha256:" + hashlib.sha256(file.read_bytes()).hexdigest(),
                }},
            }
            draft = {"id": 42, "tag_name": tag, "draft": True, "prerelease": False}
            public = dict(draft, draft=False)
            remote = {file.name: {
                "name": file.name, "size": file.stat().st_size,
                "digest": "sha256:" + hashlib.sha256(file.read_bytes()).hexdigest(),
                "browser_download_url": "https://github.com/test/repo/releases/download/" + tag + "/" + file.name,
            }}
            with (
                patch.dict(os.environ, {"GITHUB_REPOSITORY": "test/repo", "GITHUB_RUN_ID": "123",
                                        "GITHUB_RUN_ATTEMPT": "1"}),
                patch.object(github, "release_by_tag", return_value=None),
                patch.object(publication, "_create_draft", return_value=draft),
                patch.object(github, "release_asset_list", side_effect=[{}, remote, remote]),
                patch.object(github, "upload_release_asset") as upload,
                patch.object(publication, "_publish_draft") as publish_draft,
                patch.object(github, "release_by_id", return_value=public),
                patch.object(publication, "_reconcile_latest_release", return_value=tag) as latest,
            ):
                result = publication._release_assets(
                    tag, [file], upstream_version="9.1",
                    records=[record], target_commitish=commit, batch=batch,
                    write_tag=lambda: None,
                )
            self.assertEqual({file.name: remote[file.name]["browser_download_url"]}, result)
            upload.assert_called_once()
            notes = publish_draft.call_args.kwargs["notes"]
            self.assertIn("| Architecture | License | Static | Shared | Debug Add-on | Develop |", notes)
            self.assertIn("[" + f"Download ({file.stat().st_size} B)" + "](" + remote[file.name]["browser_download_url"] + ")", notes)
            self.assertNotIn("Pending", notes)
            latest.assert_called_once_with(tag, snapshot=False)

    def test_latest_release_orders_semver_before_build_date_and_revision(self):
        from ffbuild.publication import _stable_release_order
        tags = [
            "ffmpeg-4.4.8-261203",
            "ffmpeg-9.1-261201",
            "ffmpeg-9.1-261202R2",
            "ffmpeg-9.1-261202R10",
            "ffmpeg-8.1.3-261203",
            "ffmpeg-9.0.2",
        ]
        ordered = sorted(({"tag_name": tag} for tag in tags), key=_stable_release_order)
        self.assertEqual(tags[3], ordered[-1]["tag_name"])
        self.assertEqual("ffmpeg-9.1-261202R2", ordered[-2]["tag_name"])
        self.assertGreater(_stable_release_order({"tag_name": "ffmpeg-9.1-261201"}),
                           _stable_release_order({"tag_name": "ffmpeg-8.1.3-261203"}))
        for invalid in ("ffmpeg-master-261203", "ffmpeg-9.1-dev-123-gabcdef0",
                        "ffmpeg-9.1-261201R1", "other-9.2"):
            with self.subTest(tag=invalid), self.assertRaises(ValueError):
                _stable_release_order({"tag_name": invalid})

    def test_latest_release_reconciliation_excludes_drafts_and_prereleases(self):
        from types import SimpleNamespace
        from ffbuild import publication
        releases = [
            {"id": 1, "tag_name": "ffmpeg-9.1-261201", "draft": False, "prerelease": False},
            {"id": 2, "tag_name": "ffmpeg-4.4.8-261203", "draft": False, "prerelease": False},
            {"id": 3, "tag_name": "ffmpeg-99.0-261203", "draft": True, "prerelease": False},
            {"id": 4, "tag_name": "ffmpeg-master-261203", "draft": False, "prerelease": True},
        ]
        calls = []
        def run(args, **kwargs):
            calls.append((args, kwargs))
            if "--paginate" in args:
                return SimpleNamespace(returncode=0, stdout=json.dumps([releases]), stderr="")
            fields = json.loads(kwargs["input"])
            self.assertEqual({"make_latest": "true"}, fields)
            return SimpleNamespace(returncode=0, stdout=json.dumps(releases[0]), stderr="")
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "test/repo"}), patch.object(publication.subprocess, "run", side_effect=run):
            self.assertEqual("ffmpeg-9.1-261201",
                             publication._reconcile_latest_release("ffmpeg-master-261203", snapshot=True))
        self.assertEqual(2, len(calls))
        self.assertIn("releases/1", calls[1][0][2])

    def test_publishing_a_snapshot_explicitly_preserves_prerelease(self):
        from types import SimpleNamespace
        from ffbuild import publication
        def run(args, **kwargs):
            fields = json.loads(kwargs["input"])
            self.assertEqual({"draft": False, "prerelease": True, "body": "matrix",
                              "make_latest": "false"}, fields)
            return SimpleNamespace(stdout=json.dumps({"id": 42, "tag_name": "ffmpeg-master-261203",
                "draft": False, "prerelease": True}), returncode=0, stderr="")
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "test/repo"}), patch.object(publication.subprocess, "run", side_effect=run):
            publication._publish_draft(42, "ffmpeg-master-261203", snapshot=True, notes="matrix")

    def test_complete_standard_matrix_has_24_unique_zip_names(self):
        files = set()
        for arch in ("x64", "x86", "arm64", "arm"):
            for license in ("lgpl", "gpl"):
                for linkage in ("static", "shared"):
                    record = {"version": "9.1", "triplet": arch + "-windows",
                              "linkage": linkage, "license": license,
                              "release_date": "2026-11-25"}
                    files.add(archive_name(record))
                    if linkage == "shared":
                        files.add(archive_name(record, kind="debug"))
        self.assertEqual(24, len(files))
        self.assertTrue(all(name.endswith("-261125.zip") for name in files))

    def test_draft_fallback_uses_authenticated_release_listing(self):
        from types import SimpleNamespace
        missing = SimpleNamespace(returncode=1, stderr="gh: Not Found (HTTP 404)")
        found = SimpleNamespace(returncode=0, stdout=json.dumps([
            [{"id": 1, "tag_name": "other"}],
            [{"id": 2, "tag_name": "ffmpeg-9.1-261125", "draft": True}]
        ]))
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "test/repo"}), \
             patch("ffbuild.publication.subprocess.run", side_effect=[missing, found]) as call:
            self.assertEqual(2, release_by_tag("ffmpeg-9.1-261125")["id"])
            self.assertIn("--paginate", call.call_args.args[0])

    def test_master_pin_is_packaged_and_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            master = make_variant(root / "master", "2026-11-25", "x64-windows", "static",
                                  b"master", version="9.1", channel="master")
            recipe_fixture(master[0],"d"*64)
            output = root / "assets"
            record = package_variant(master, output)
            self.assertEqual("d"*64,record["recipe_hash"])
            self.assertFalse(record["lts"])
            self.assertEqual("a" * 40, record["source_commit"])
            self.assertEqual("ffmpeg-master-261125", record_release_tag(record))
            self.assertEqual(["ffmpeg-master-261125"], publish(
                artifacts_dir=output, data_dir=root / "unused", dry_run=True))
            plan=root/"plan.json"
            plan.write_text(json.dumps({"schema":3,"required":[master[0]],"jobs":[master[0]["id"]],"reuse":[]}),encoding="utf-8")
            self.assertEqual(["ffmpeg-master-261125"],publish(
                artifacts_dir=output,data_dir=root/"unused",expected_plan=plan,dry_run=True))
            master[0]["recipe_hash"]="e"*64
            plan.write_text(json.dumps({"schema":3,"required":[master[0]],"jobs":[master[0]["id"]],"reuse":[]}),encoding="utf-8")
            with self.assertRaisesRegex(ValueError,"variant identity"):
                publish(artifacts_dir=output,data_dir=root/"unused",expected_plan=plan,dry_run=True)
            data=root/"data"
            catalog.register_release(data,[dict(record,expected_variants=1)])
            state=PublishedState(directory=data)
            newer=dict(master[0],release_date="2026-11-26")
            recipe_fixture(newer,"e"*64)
            changed=plan_builds({"schema":3,"jobs":[newer]},state=state)
            self.assertEqual([newer["id"]],changed["jobs"])
            self.assertTrue(changed["publication_required"])
            self.assertEqual([],changed["reuse"])
            with zipfile.ZipFile(output / audit_name(record)) as archive:
                self.assertEqual("a" * 40, json.loads(
                    archive.read("metadata/BUILD_PROVENANCE.json"))["source"]["upstream_ref"])

    def test_missing_port_license_inside_zip_is_rejected_even_with_new_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            variant = make_variant(root / "build", "2026-11-25", "x64-windows", "static", b"payload")
            output = root / "assets"
            record = package_variant(variant, output)
            path = output / record["assets"]["binary"]["file"]
            rebuilt = root / "stripped.zip"
            with zipfile.ZipFile(path) as original, zipfile.ZipFile(rebuilt, "w") as target:
                for name in original.namelist():
                    if name != PUBLIC_COPYRIGHT:
                        target.writestr(name, original.read(name))
            rebuilt.replace(path)
            record["assets"]["binary"].update(size=path.stat().st_size,
                digest="sha256:" + hashlib.sha256(path.read_bytes()).hexdigest())
            metadata = next(output.glob("*.var.yaml"))
            metadata.write_text(yaml.safe_dump(record), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Missing distribution license file"):
                publish(artifacts_dir=output, data_dir=root / "unused", dry_run=True)

    def test_data_contains_only_release_index_and_reuse_survives_audit_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            variant = make_variant(root / "build", "2026-11-25", "x64-windows", "static", b"audit payload")
            output = root / "assets"
            record = package_variant(variant, output)
            audit = output / audit_name(record)
            data = root / "data"
            scan = {"schema": 3, "jobs": [variant[0]]}
            record["internal_debug"] = {"must_not_persist": True}
            location = register_release(data, [dict(record, expected_variants=1)])
            shard = catalog.read_json(location)
            stored = catalog.expanded("releases", "9.1", shard["releases"][0])[0]
            self.assertEqual(record["assets"], stored["assets"])
            self.assertNotIn("compliance", location.read_text())
            self.assertNotIn("internal_debug", location.read_text())
            self.assertNotIn("features", location.read_text())
            self.assertEqual(2, len(list(data.rglob("*.json"))))
            self.assertTrue(all(p.suffix == ".json" for p in data.rglob("*") if p.is_file()))
            audit.unlink()
            self.assertEqual([], plan_builds(scan, state=PublishedState(directory=data))["jobs"])
            from ffbuild.distribution import verify_distribution
            verify_distribution(stored, output, reused=True)
            with self.assertRaisesRegex(ValueError, "Missing or invalid internal license audit"):
                publish(artifacts_dir=output, data_dir=root / "unused", dry_run=True)
            # The published archive digest is still mandatory on the reuse path.
            public = output / stored["assets"]["binary"]["file"]
            public.write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "digest or size mismatch"):
                verify_distribution(stored, output, reused=True)
            shard["releases"][0]["variants"]["x64-windows-static-lgpl"]["format"] = 99
            catalog.write_json(location, shard)
            with self.assertRaisesRegex(ValueError, "Invalid catalog ABI or format"):
                plan_builds(scan, state=PublishedState(directory=data))

    def test_public_copyright_reproduced_from_original_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "assets"
            variant = make_variant(root / "build", "2026-11-25", "x64-windows", "static", b"audit payload")
            record = package_variant(variant, output)
            public = output / record["assets"]["binary"]["file"]
            audit = output / audit_name(record)
            def rewrite(path, transform):
                replacement = path.with_suffix(".replacement.zip")
                with zipfile.ZipFile(path) as source, zipfile.ZipFile(replacement, "w") as target:
                    for name in source.namelist():
                        target.writestr(name, transform(name, source.read(name)))
                replacement.replace(path)
            altered = b"FFmpeg only, third-party license omitted"
            rewrite(public, lambda name, raw: altered if name == PUBLIC_COPYRIGHT else raw)
            record["assets"]["binary"].update(size=public.stat().st_size, digest="sha256:" + hashlib.sha256(public.read_bytes()).hexdigest())
            record["compliance"]["copyright_sha256"] = hashlib.sha256(altered).hexdigest()
            def bind_assets(name, raw):
                if name != "metadata/BUILD_PROVENANCE.json":
                    return raw
                provenance = json.loads(raw)
                provenance["assets"] = record["assets"]
                return json.dumps(provenance).encode()
            rewrite(audit, bind_assets)
            record["compliance"]["audit_sha256"] = hashlib.sha256(audit.read_bytes()).hexdigest()
            next(output.glob("*.var.yaml")).write_text(yaml.safe_dump(record), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Public license evidence differs from original audit"):
                publish(artifacts_dir=output, data_dir=root / "unused", dry_run=True)

    def test_distribution_hashes_and_audit_are_verified_once_per_variant(self):
        from collections import Counter
        from ffbuild import distribution
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for linkage in ("static","shared"):
                output=root/linkage/"assets"
                record=package_variant(make_variant(root/linkage/"build","2026-11-25",
                    "x64-windows",linkage,b"license fixture"),output)
                actual=distribution.file_sha256
                calls=Counter()
                def counted(path):
                    calls[path.name]+=1
                    return actual(path)
                with patch.object(distribution,"file_sha256",side_effect=counted), \
                     patch.object(distribution,"distribution_evidence",wraps=distribution.distribution_evidence) as evidence:
                    self.assertEqual(["ffmpeg-9.1-261125"],publish(artifacts_dir=output,data_dir=root/"unused",dry_run=True))
                self.assertEqual({name:1 for name in [audit_name(record),*(asset["file"] for asset in record["assets"].values())]},dict(calls))
                evidence.assert_called_once()

    def test_debug_public_license_must_equal_audited_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            output=root/"assets"
            record=package_variant(make_variant(root/"build","2026-11-25",
                "x64-windows","shared",b"license fixture"),output)
            debug=output/record["assets"]["debug"]["file"]
            audit=output/audit_name(record)
            def rewrite(path, transform):
                replacement=path.with_suffix(".replacement.zip")
                with zipfile.ZipFile(path) as original,zipfile.ZipFile(replacement,"w") as target:
                    for name in original.namelist():
                        target.writestr(name,transform(name,original.read(name)))
                replacement.replace(path)
            rewrite(debug,lambda name,raw: b"different license" if name=="LICENSE.txt" else raw)
            record["assets"]["debug"].update(size=debug.stat().st_size,
                digest="sha256:"+hashlib.sha256(debug.read_bytes()).hexdigest())
            def bind(name,raw):
                if name!="metadata/BUILD_PROVENANCE.json":
                    return raw
                provenance=json.loads(raw)
                provenance["assets"]=record["assets"]
                return json.dumps(provenance).encode()
            rewrite(audit,bind)
            record["compliance"]["audit_sha256"]=hashlib.sha256(audit.read_bytes()).hexdigest()
            next(output.glob("*.var.yaml")).write_text(yaml.safe_dump(record),encoding="utf8")
            with self.assertRaisesRegex(ValueError,"inconsistent compliance files"):
                publish(artifacts_dir=output,data_dir=root/"unused",dry_run=True)

    def test_reject_other_share_namespace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "assets"
            variant = make_variant(root / "build", "2026-11-25", "x64-windows", "shared", b"share payload")
            record = package_variant(variant, output)
            path = output / record["assets"]["binary"]["file"]
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr("share/zlib/copyright", b"conflicting package")
            record["assets"]["binary"].update(size=path.stat().st_size, digest="sha256:" + hashlib.sha256(path.read_bytes()).hexdigest())
            next(output.glob("*.var.yaml")).write_text(yaml.safe_dump(record), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unexpected public archive member: share/zlib"):
                publish(artifacts_dir=output, data_dir=root / "unused", dry_run=True)

    def test_all_cached_recipes_with_different_latest_matrix_publish_without_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            (data / ".git").mkdir(parents=True)
            old = make_variant(root / "old", "2026-11-23", "x64-windows", "static", b"rollback")
            common = make_variant(root / "common", "2026-11-23", "arm64-windows", "shared", b"unchanged")
            changed = make_variant(root / "changed", "2026-11-24", "x64-windows", "static", b"latest")
            old_dir = root / "old_assets"
            common_dir = root / "common_assets"
            prior = package_variant(old, old_dir)
            other = package_variant(common, common_dir)
            latest = package_variant(changed, root / "latest_assets")
            register_release(data, [dict(prior,expected_variants=2),dict(other,expected_variants=2)])
            register_release(data, [dict(latest,expected_variants=2),dict(other, publication_date="2026-11-24",expected_variants=2)])
            scan = {"schema": 3, "jobs": [dict(old[0], release_date="2026-11-25"),
                                         dict(common[0], release_date="2026-11-25")]}
            result = plan_builds(scan, state=PublishedState(directory=data))
            self.assertEqual([], result["jobs"])
            self.assertTrue(result["publication_required"])
            self.assertEqual(2, len(result["reuse"]))
            plan = root / "plan.json"
            plan.write_text(json.dumps(result), encoding="utf-8")
            def fetch(source, directory):
                source_dir = old_dir if source["recipe_hash"] == prior["recipe_hash"] else common_dir
                for asset in source["assets"].values():
                    shutil.copyfile(source_dir / asset["file"], directory / asset["file"])
            with patch.dict(os.environ, {"GH_TOKEN": "mock", "GITHUB_REPOSITORY": "test/repo"}), \
                 patch("ffbuild.publication._fetch_reused", side_effect=fetch), \
                 patch("ffbuild.publication._release_assets", side_effect=lambda tag, files, **kw: {f.name: catalog.github_asset_url(tag, f.name, repository="test/repo") for f in files}) as upload, \
                 patch("ffbuild.publication._push_data"):
                self.assertEqual(["ffmpeg-9.1-261125"], publish(
                    artifacts_dir=root / "absent", data_dir=data, expected_plan=plan))
                self.assertEqual(3, len(upload.call_args.args[1]))
            current = plan_builds(scan, state=PublishedState(directory=data))
            self.assertFalse(current["publication_required"])
            self.assertEqual([], current["reuse"])

    def test_register_batch_is_idempotent_and_rejects_partial_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            variant = make_variant(root / "build", "2026-11-25", "x64-windows", "static", b"payload")
            record = package_variant(variant, root / "assets")
            data = root / "data"
            with self.assertRaisesRegex(ValueError, "Incomplete dated release matrix"):
                register_release(data, [record])
            self.assertFalse(data.exists())
            record["expected_variants"] = 1
            location = register_release(data, [record])
            original = {p: p.read_bytes() for p in data.rglob("*.json")}
            self.assertEqual(location, register_release(data, [record]))
            self.assertEqual(original, {p: p.read_bytes() for p in data.rglob("*.json")})

    def test_verified_same_triplet_host_tool_is_not_target_gpl(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            variant = make_variant(root / "build", "2026-11-25", "x64-windows", "static", b"host tool proof")
            job, package, installed, source = variant
            triplet = job["triplet"]
            status = installed / "vcpkg/status"
            text = status.read_text(encoding="utf-8").replace(
                "Package: zlib\nVersion: 1.3.2\nArchitecture: x64-windows",
                "Package: zlib\nVersion: 1.3.2\nArchitecture: x64-windows\nDepends: tool")
            status.write_text(text + "\n\nPackage: tool\nVersion: 1\nArchitecture: x64-windows\n"
                                     "Status: install ok installed\n", encoding="utf-8")
            share = installed / triplet / "share"
            tool = share / "tool"
            tool.mkdir()
            (tool / "copyright").write_text("Tool GNU GPL terms")
            template = json.loads((share / "zlib/vcpkg.spdx.json").read_text())
            document = json.loads(json.dumps(template))
            for row in document["packages"][:2]:
                row["name"] = row["name"].replace("zlib", "tool")
                row["licenseConcluded"] = "GPL-3.0-only"
            (tool / "vcpkg.spdx.json").write_text(json.dumps(document), encoding="utf-8")
            manifest = installed.parent / "ports/zlib/vcpkg.json"
            manifest.parent.mkdir(parents=True)
            raw = json.dumps({"name": "zlib", "version": "1.3.2", "dependencies": [{"name": "tool", "host": True}]}).encode()
            manifest.write_bytes(raw)
            template["files"] = [{"fileName": "./vcpkg.json", "SPDXID": "SPDXRef-port-file-0",
                                  "checksums": [{"algorithm": "SHA256", "checksumValue": hashlib.sha256(raw).hexdigest()}]}]
            template["relationships"] = [{"spdxElementId": "SPDXRef-port-file-0",
                                          "relationshipType": "DEPENDENCY_MANIFEST_OF", "relatedSpdxElement": "SPDXRef-port"}]
            (share / "zlib/vcpkg.spdx.json").write_text(json.dumps(template), encoding="utf-8")
            output = root / "assets"
            record = package_variant(variant, output)
            tool_record = next(p for p in record["compliance"]["packages"] if p["name"] == "tool")
            self.assertEqual("build-only", tool_record["scope"])
            with zipfile.ZipFile(output / record["assets"]["binary"]["file"]) as archive:
                self.assertNotIn(b"Tool GNU GPL terms", archive.read(PUBLIC_COPYRIGHT))
                self.assertTrue(any(r["relationshipType"] == "BUILD_DEPENDENCY_OF" for r in json.loads(archive.read(PUBLIC_SPDX))["relationships"]))
            self.assertEqual(["ffmpeg-9.1-261125"], publish(
                artifacts_dir=output, data_dir=root / "unused", dry_run=True))
            manifest.write_bytes(raw + b" ")
            with self.assertRaisesRegex(ValueError, "GPL-only installed dependency"):
                package_variant(variant, root / "bad")

    def test_supplemental_spdx_roundtrip_and_publication_recheck(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            variant = make_variant(root / "build", "2026-11-25", "x64-windows", "static", b"supplemental SPDX")
            job, package, installed, source = variant
            status = installed / "vcpkg/status"
            status.write_text(status.read_text(encoding="utf-8").replace("zlib", "liblzma").replace("1.3.2", "5.8.3"), encoding="utf-8")
            share = installed / job["triplet"] / "share"
            (share / "zlib").rename(share / "liblzma")
            original = share / "liblzma/vcpkg.spdx.json"
            document = json.loads(original.read_text(encoding="utf-8"))
            for row in document["packages"][:2]:
                row["name"] = row["name"].replace("zlib", "liblzma")
                row["licenseConcluded"] = "LicenseRef-vcpkg-null"
            raw = json.dumps(document).encode()
            original.write_bytes(raw)
            output = root / "assets"
            record = package_variant(variant, output)
            item = next(p for p in record["compliance"]["packages"] if p["name"] == "liblzma")
            self.assertEqual("0BSD", item["license_expression"])
            self.assertEqual("local-declaration", item["license_source"])
            with zipfile.ZipFile(output / audit_name(record)) as archive:
                self.assertEqual(raw, archive.read("LICENSES/liblzma-x64-windows/vcpkg.spdx.json"))
                provenance = json.loads(archive.read("metadata/BUILD_PROVENANCE.json"))
                declaration = next(p["license_declaration"] for p in provenance["installed_packages"] if p["name"] == "liblzma")
                self.assertEqual("SPDX-2.3", declaration["spdxVersion"])
                self.assertEqual("0BSD", declaration["packages"][0]["licenseConcluded"])
            self.assertEqual(["ffmpeg-9.1-261125"], publish(
                artifacts_dir=output, data_dir=root / "unused", dry_run=True))
            # Publication must not accept a locally changed declaration.
            declarations = root / "declarations"
            declarations.mkdir()
            declaration["packages"][0]["licenseConcluded"] = "MIT"
            (declarations / "liblzma.spdx.json").write_text(json.dumps(declaration), encoding="utf-8")
            with patch("ffbuild.compliance.LICENSE_DECLARATIONS", declarations):
                with self.assertRaisesRegex(ValueError, "Supplemental license declaration differs"):
                    publish(artifacts_dir=output, data_dir=root / "unused", dry_run=True)

    def test_external_system_sdk_roundtrip_and_archive_exclusion(self):
        from ffbuild.compliance import _OPENGL_PORT_SHA256
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            variant = make_variant(root / "build", "2026-11-25", "x64-windows", "shared", b"system SDK")
            job, package, installed, source = variant
            status = installed / "vcpkg/status"
            status.write_text(status.read_text(encoding="utf-8").replace("zlib", "opengl").replace(
                "1.3.2", "2022-12-04\nPort-Version: 3"), encoding="utf-8")
            share = installed / job["triplet"] / "share"
            (share / "zlib").rename(share / "opengl")
            (share / "opengl/copyright").write_bytes(b"See https://developer.microsoft.com/windows/downloads/windows-10-sdk for the Windows 10 SDK license.")
            file = share / "opengl/vcpkg.spdx.json"
            doc = json.loads(file.read_text(encoding="utf-8"))
            for row in doc["packages"][:2]:
                row["name"] = row["name"].replace("zlib", "opengl")
                row["licenseConcluded"] = "LicenseRef-vcpkg-null"
            doc["files"] = [{"SPDXID": "SPDXRef-port-file-0", "fileName": "./portfile.cmake",
                             "checksums": [{"algorithm": "SHA256", "checksumValue": sorted(_OPENGL_PORT_SHA256)[0]}]}]
            doc["relationships"] = [{"spdxElementId": "SPDXRef-port", "relationshipType": "CONTAINS",
                                     "relatedSpdxElement": "SPDXRef-port-file-0"}]
            for i, filename in enumerate(("include/GL/gl.h", "include/GL/glu.h", "lib/OpenGL32.Lib", "lib/GlU32.Lib")):
                ref = f"SPDXRef-binary-file-{i}"
                doc["files"].append({"SPDXID": ref, "fileName": "./"+filename})
                doc["relationships"].append({"spdxElementId":"SPDXRef-binary","relationshipType":"CONTAINS","relatedSpdxElement":ref})
            file.write_text(json.dumps(doc), encoding="utf-8")
            output = root / "assets"
            record = package_variant(variant, output)
            item = next(p for p in record["compliance"]["packages"] if p["name"] == "opengl")
            self.assertEqual(("system-dependency", "NOASSERTION"), (item["scope"], item["license_expression"]))
            self.assertEqual(["ffmpeg-9.1-261125"], publish(
                artifacts_dir=output, data_dir=root / "unused", dry_run=True))
            sdk = package / "lib/OpenGL32.Lib"
            sdk.parent.mkdir()
            sdk.write_bytes(b"SDK")
            with self.assertRaisesRegex(ValueError, "System SDK file must not be redistributed"):
                package_variant(variant, root / "bad")

if __name__ == "__main__":
    unittest.main()

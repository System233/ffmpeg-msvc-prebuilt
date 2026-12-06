"""Offline CI reliability contracts; never contacts GitHub or compiles FFmpeg."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from ffbuild import github
from unittest import mock

import yaml

from ffbuild import publication
from ffbuild.cli import main
from native_fixture import release_asset_records
from ffbuild.versions import ROOT


class MatrixAndPolicyTests(unittest.TestCase):
    def test_command_output_serializer_rejects_invalid_keys_or_values_before_writing(self):
        from ffbuild.github import write_outputs
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/"output"
            for invalid in ({"valid":"ok","bad\nkey":"no"},
                            {"valid":"ok","bad":"line1\nline2"},
                            {"valid":"ok","bad":None}):
                with self.assertRaises(ValueError):
                    write_outputs(invalid,file)
                self.assertFalse(file.exists())
            write_outputs({"ready":True,"matrix":[{"value":1}],"count":3,"empty":""},file)
            self.assertEqual('ready=true\nmatrix=[{"value":1}]\ncount=3\nempty=\n',
                             file.read_text(encoding="utf-8"))

    def test_single_version_matrix_is_complete(self):
        from ffbuild import ci
        from ffbuild.targets import load_targets
        from ffbuild.planner import workflow_plan, read_version_plan, resolve_plan
        env = {"GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "a" * 40,
               "GITHUB_REF": "refs/heads/ci", "VALIDATION_ONLY": "true",
               "GITHUB_EVENT_NAME": "workflow_dispatch",
               "GITHUB_REPOSITORY": "test/repo",
               "GITHUB_WORKFLOW_REF": "test/repo/.github/workflows/build-all.yml@refs/heads/ci"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch("ffbuild.release_trigger.maintained_targets", return_value=["8.1.3"]):
                result = workflow_plan(env, {}, destination=root)
            plan = read_version_plan(root, "8.1.3", 1)
            jobs, _ = resolve_plan(plan)
            self.assertEqual(len(load_targets()), len(jobs))
            self.assertEqual([{"id": job["id"]} for job in jobs], result["matrix"][0]["jobs"])
            output = root / "output"
            with mock.patch("ffbuild.planner.workflow_plan", return_value=result), \
                    mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                ci.main(["plan"])
            lines = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
            self.assertEqual(result["matrix"], json.loads(lines["matrix"]))
            self.assertNotIn("matrix_extra", lines)

    def test_invalid_targets_fail_compilation_before_any_plan_is_written(self):
        from ffbuild.targets import Target, build_requests
        with self.assertRaisesRegex(ValueError,"Unsupported FFmpeg target"):
            build_requests(version="8.1.3",
                           targets=(Target("x64-windows",("not-a-feature",)),))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scan = root / "scan.json"
            scan.write_text('{"schema":3,"jobs":[],"blocked":[{}]}',encoding="utf-8")
            output = root / "plan.json"
            with self.assertRaisesRegex(ValueError,"Expected build identity records"):
                main(["plan","--recipe-file",str(scan),"--output",str(output)])
            self.assertFalse(output.exists())

    def test_force_input_can_publish_but_dry_run_cannot(self):
        path = ROOT / ".github/workflows/build-release.yml"
        workflow = yaml.load(path.read_text(encoding="utf-8"),
                             Loader=yaml.BaseLoader)
        self.assertIn("force", workflow["on"]["workflow_call"]["inputs"])
        self.assertNotIn("!inputs.force", yaml.load((ROOT / ".github/workflows/build-version.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]["publish"]["if"])
        self.assertIn("!inputs.dry_run", yaml.load((ROOT / ".github/workflows/build-version.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]["publish"]["if"])


    def test_version_pipeline_is_only_build_resource_gate(self):
        for filename in ("build-release.yml", "build-version.yml", "build-all.yml", "auto-heal.yml"):
            workflow = yaml.load((ROOT / ".github/workflows" / filename).read_text(encoding="utf-8"),
                                 Loader=yaml.BaseLoader)
            for name, job in workflow["jobs"].items():
                with self.subTest(workflow=filename, job=name):
                    self.assertNotIn("timeout-minutes", job)
                    if filename == "build-release.yml" and name == "build":
                        self.assertEqual("${{ fromJSON(needs.plan.outputs.parallel) }}", job["strategy"]["max-parallel"])
                    else:
                        self.assertNotIn("max-parallel", job.get("strategy", {}))
            if filename == "build-version.yml":
                self.assertIn("inputs.yaml", workflow["concurrency"]["group"])
                self.assertEqual("false", workflow["concurrency"]["cancel-in-progress"])
                self.assertEqual("max", workflow["concurrency"]["queue"])
            elif filename in ("build-all.yml", "build-release.yml"):
                self.assertNotIn("concurrency", workflow)
        self.assertNotIn("concurrency", yaml.load(
            (ROOT / ".github/workflows/auto-heal.yml").read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader)["jobs"]["repair"])

    def test_failure_evidence_is_ci_only(self):
        workflow = yaml.load((ROOT / ".github/workflows/build-version.yml").read_text(encoding="utf-8"),
                             Loader=yaml.BaseLoader)
        for name in ("build",):
            steps = workflow["jobs"][name]["steps"]
            evidence = next(step for step in steps if step.get("name") == "Upload installed license evidence on failure")
            self.assertIn("failure()", evidence["if"])
            for entry in ("vcpkg/status", "vcpkg/info/*.list", "share/*/copyright", "share/*/vcpkg.spdx.json"):
                self.assertIn(entry, evidence["with"]["path"])
            self.assertNotIn("*.zip", evidence["with"]["path"])
            self.assertTrue(evidence["with"]["name"].startswith("license-evidence-"))

    def test_pr_security_checks_are_fail_closed(self):
        workflow = yaml.load(
            (ROOT / ".github/workflows/validate.yml").read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader)
        run = workflow["jobs"]["all-checks-passed"]["steps"][0]["run"]
        self.assertEqual("ubuntu-latest", workflow["jobs"]["scope"]["runs-on"])
        self.assertEqual("needs.scope.outputs.versions == ''", workflow["jobs"]["validate"]["if"])
        self.assertIn('test "$SCOPE_RESULT" = success', run)
        self.assertIn('test "$VALIDATE_RESULT" = skipped', run)
        self.assertIn('test "$VALIDATE_RESULT" = success', run)
        self.assertIn('test "$BUILD_RESULT" = success', run)
        self.assertIn('if [[ -n "$VERSIONS" ]]', run)
        self.assertIn('test "$BUILD_RESULT" = skipped', run)


class ReleaseRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.environment = mock.patch.dict(os.environ, {
            "GITHUB_REPOSITORY": "example/ffmpeg"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    @staticmethod
    def _asset(path: Path) -> dict:
        return {"name": path.name, "size": path.stat().st_size,
                "digest": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()}

    def test_interrupted_owned_draft_resumes_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            a,b=root/"a.zip",root/"b.zip"
            a.write_bytes(b"a")
            b.write_bytes(b"b")
            tag,commit,batch="ffmpeg-8.1.3-261205","a"*40,"b"*64
            draft={"id":42,"tag_name":tag,"draft":True,"prerelease":False,
                   "target_commitish":commit,"body":publication._staging_marker(batch)}
            storage={a.name:dict(self._asset(a),browser_download_url="https://example.com/a.zip")}
            def upload(_,file):
                self.assertNotIn(file.name,storage)
                storage[file.name]=dict(self._asset(file),browser_download_url="https://example.com/"+file.name)
            public=dict(draft,draft=False)
            with mock.patch.object(github,"release_by_tag",return_value=draft), \
                 mock.patch.object(github,"release_by_id",side_effect=[draft,public]), \
                 mock.patch.object(github,"release_asset_list",side_effect=lambda _:dict(storage)), \
                 mock.patch.object(publication,"_create_draft") as create, \
                 mock.patch.object(github,"upload_release_asset",side_effect=upload) as put, \
                 mock.patch.object(publication,"_publish_draft") as finish, \
                 mock.patch.object(publication,"_reconcile_latest_release"):
                urls=publication._release_assets(tag,[a,b],upstream_version="8.1.3",
                                                records=release_asset_records([a,b]),target_commitish=commit,batch=batch)
                self.assertEqual({a.name,b.name},set(urls))
                put.assert_called_once_with(42,b)
                finish.assert_called_once()
                create.assert_not_called()

    def test_public_release_never_accepts_missing_or_different_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/"a.zip"
            file.write_bytes(b"local")
            tag="ffmpeg-8.1.3-261205"
            public={"id":42,"tag_name":tag,"draft":False,"prerelease":False}
            for listing,error in (({},"different assets"),
                                  ({file.name:dict(self._asset(file),digest="sha256:"+"0"*64)},
                                   "content differs")):
                with self.subTest(error=error), \
                     mock.patch.object(github,"release_by_tag",return_value=public), \
                     mock.patch.object(github,"release_by_id",return_value=public), \
                     mock.patch.object(github,"release_asset_list",return_value=listing), \
                     mock.patch.object(github,"upload_release_asset") as upload, \
                     mock.patch.object(publication,"_publish_draft") as finish, \
                     mock.patch.object(publication,"_run") as run:
                    with self.assertRaisesRegex(ValueError,error):
                        publication._release_assets(tag,[file],upstream_version="8.1.3",records=release_asset_records([file]),
                                                    target_commitish="a"*40,batch="b"*64)
                    for action in (upload,finish,run):
                        action.assert_not_called()


class CurrentAssetContract(unittest.TestCase):
    def test_invalid_download_url_does_not_write_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "fixture.zip"
            file.write_bytes(b"fixture")
            record = {"version":"8.1.3", "triplet":"x64-windows", "linkage":"static", "license":"lgpl",
                      "assets":{"binary":{"file":file.name, "size":7,
                                         "digest":"sha256:"+hashlib.sha256(b"fixture").hexdigest()}}}
            remote = {file.name: {"size":7, "digest":record["assets"]["binary"]["digest"]}}
            draft = {"id":42, "draft":True, "tag_name":"ffmpeg-8.1.3-261202", "prerelease":False}
            with mock.patch.object(github,"release_by_tag",return_value=None), \
                 mock.patch.object(publication,"_create_draft",return_value=draft), \
                 mock.patch.object(github,"release_asset_list",side_effect=[{},remote]), \
                 mock.patch.object(github,"upload_release_asset"), \
                 mock.patch.object(publication,"_discard_staging") as discard, \
                 mock.patch.object(publication,"_publish_draft") as publish:
                write_tag = mock.Mock()
                with self.assertRaisesRegex(ValueError,"Invalid asset download URL"):
                    publication._release_assets(draft["tag_name"],[file],upstream_version="8.1.3",
                        records=[record],target_commitish="a"*40,batch="b"*64,
                        write_tag=write_tag)
                write_tag.assert_not_called()
                publish.assert_not_called()
                discard.assert_called_once()


    def test_remote_reconciliation_reuses_verified_local_digest(self):
        from ffbuild import publication
        from unittest import mock
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/"fixture.zip"
            file.write_bytes(b"fixture")
            digest="sha256:"+hashlib.sha256(b"fixture").hexdigest()
            item={file.name:{"size":7,"digest":digest,"browser_download_url":"https://example.com/fixture.zip"}}
            record={"version":"8.1.3","triplet":"x64-windows","linkage":"static","license":"lgpl",
                    "assets":{"binary":{"file":file.name,"size":7,"digest":digest}}}
            draft={"id":1,"draft":True,"tag_name":"test","prerelease":False,
                   "target_commitish":"a"*40,"body":publication._staging_marker("b"*64)}
            public=dict(draft,draft=False)
            with mock.patch.object(github,"release_by_tag",return_value=draft), \
                 mock.patch.object(github,"release_by_id",side_effect=[draft,public]), \
                 mock.patch.object(github,"release_asset_list",side_effect=[item,item,item]), \
                 mock.patch.object(publication,"_publish_draft") as publish, \
                 mock.patch.object(publication,"_reconcile_latest_release") as latest, \
                 mock.patch.object(publication,"file_sha256",side_effect=AssertionError("repeated local hash")):
                self.assertEqual({file.name:item[file.name]["browser_download_url"]},
                    publication._release_assets("test",[file],upstream_version="8.1.3",records=[record],target_commitish="a"*40,batch="b"*64))
                latest.assert_called_once_with("test", snapshot=False)
                self.assertIn("[Download (7 B)](https://example.com/fixture.zip)", publish.call_args.kwargs["notes"])
            changed={file.name:dict(item[file.name],digest="sha256:"+"b"*64)}
            with mock.patch.object(github,"release_by_tag",return_value=draft), \
                 mock.patch.object(github,"release_by_id",side_effect=[draft,public]), \
                 mock.patch.object(github,"release_asset_list",side_effect=[item,item,changed]), \
                 mock.patch.object(publication,"_publish_draft"), \
                 mock.patch.object(publication,"_reconcile_latest_release") as latest, \
                 mock.patch.object(publication,"file_sha256",side_effect=AssertionError("repeated local hash")):
                with self.assertRaisesRegex(ValueError,"content differs"):
                    publication._release_assets("test",[file],upstream_version="8.1.3",records=[record],target_commitish="a"*40,batch="b"*64)
                latest.assert_not_called()

    def test_missing_or_malformed_remote_digest_never_downloads(self):
        from ffbuild import publication
        import hashlib
        from unittest.mock import patch
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/"fixture.zip"
            file.write_bytes(b"fixture")
            verified={"size":7,"digest":"sha256:"+hashlib.sha256(b"fixture").hexdigest()}
            with patch.object(publication,"_run") as run:
                for digest in (None,"sha256:bad","sha1:"+"a"*40):
                    with self.assertRaisesRegex(ValueError,"asset digest"):
                        publication._confirm_asset(file.name,{"size":7,"digest":digest},verified)
                run.assert_not_called()
                publication._confirm_asset(file.name,verified,verified)


if __name__ == "__main__":
    unittest.main()

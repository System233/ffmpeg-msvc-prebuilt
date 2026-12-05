"""Offline CI reliability contracts; never contacts GitHub or compiles FFmpeg."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from ffbuild import publication
from ffbuild.cli import main
from ffbuild.planner import write_github_output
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
        from ffbuild.targets import load_targets
        jobs = [{"id": f"job-{i}", "yaml": "8.1.3", "triplet": target.triplet,
                 "package": target.package} for i, target in enumerate(load_targets())]
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "output"
            write_github_output({"jobs": jobs}, destination)
            lines = dict(line.split("=", 1) for line in destination.read_text(encoding="utf-8").splitlines())
        self.assertEqual(jobs, json.loads(lines["matrix"]))
        self.assertEqual({"matrix","publication_required"},set(lines))
        self.assertNotIn("matrix_extra", lines)

    def test_matrix_limit_is_platform_not_current_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "output"
            rows = [{"yaml":"8.1.3","triplet":"x64-windows","package":f"ffmpeg[feature-{i}]"}
                    for i in range(17)]
            write_github_output({"jobs": rows}, dest)
            self.assertEqual(rows, json.loads(dest.read_text().splitlines()[0].split("=",1)[1]))
            dest.unlink()
            for invalid in ([dict(rows[0])]*2,
                            [dict(rows[0], yaml="9.1"), rows[1]],
                            [dict(rows[0], package=f"ffmpeg[feature-{i}]") for i in range(257)]):
                with self.assertRaises(ValueError):
                    write_github_output({"jobs": invalid}, dest)
                self.assertFalse(dest.exists())

    def test_blocked_targets_fail_planning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scan = root / "scan.json"
            scan.write_text('{"schema":3,"jobs":[]}', encoding="utf-8")
            with mock.patch("ffbuild.planner.plan_builds", return_value={
                "jobs": [{"id": "works"}], "matrix": [{"id": "works"}],
                "versions": [], "blocked": [{"yaml": "bad", "errors": ["license"]}]
            }):
                with self.assertRaisesRegex(ValueError, "Unsupported FFmpeg target"):
                    main(["plan", "--recipe-file", str(scan),
                          "--output", str(root / "plan.json")])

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
            evidence = next(step for step in steps if step.get("name") == "Upload installed license evidence on packaging failure")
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

    def test_partial_asset_upload_is_recovered_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / "a.zip"
            b = root / "b.zip"
            a.write_bytes(b"a")
            b.write_bytes(b"b")
            storage: dict[str, dict] = {}
            state = {"created": False, "lost_once": False}
            calls: list[tuple[str, ...]] = []

            def run(*args, **kwargs):
                calls.append(args)
                if args[:3] == ("gh", "release", "create"):
                    state["created"] = True
                elif args[:3] == ("gh", "release", "upload"):
                    file = Path(args[4])
                    if file.name in storage:
                        raise AssertionError("Attempted to overwrite existing Release archive")
                    storage[file.name] = self._asset(file)
                    if not state["lost_once"]:
                        state["lost_once"] = True
                        raise RuntimeError("network response lost after successful upload")
                return SimpleNamespace(returncode=0)

            def read_release(tag):
                return {"id": 42} if state["created"] else None

            with mock.patch.object(publication, "_run", side_effect=run), \
                 mock.patch.object(publication, "_release_api",
                                   side_effect=read_release), \
                 mock.patch.object(publication, "_release_asset_list",
                                   side_effect=lambda _: dict(storage)):
                with self.assertRaisesRegex(RuntimeError, "network response lost"):
                    publication._release_assets("ffmpeg-8.1.3", [a, b],
                                                upstream_version="8.1.3")
                publication._release_assets("ffmpeg-8.1.3", [a, b],
                                            upstream_version="8.1.3")
                publication._release_assets("ffmpeg-8.1.3", [a, b],
                                            upstream_version="8.1.3")
            self.assertEqual({"a.zip", "b.zip"}, set(storage))
            self.assertEqual(1, sum(c[:3] == ("gh", "release", "create")
                                    for c in calls))
            self.assertEqual(2, sum(c[:3] == ("gh", "release", "upload")
                                    for c in calls))

    def test_existing_different_asset_is_never_clobbered(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "a.zip"
            file.write_bytes(b"local")
            with mock.patch.object(publication, "_release_api",
                                   return_value={"id": 42}), \
                 mock.patch.object(publication, "_release_asset_list",
                                   return_value={
                                       "a.zip": {"name": "a.zip", "size": 5,
                                                 "digest": "sha256:" + "0" * 64}
                                   }), mock.patch.object(publication, "_run") as run:
                with self.assertRaisesRegex(ValueError, "content differs"):
                    publication._release_assets("ffmpeg-8.1.3", [file],
                                                upstream_version="8.1.3")
                run.assert_not_called()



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
            with mock.patch.object(publication,"_release_api",return_value=None), \
                 mock.patch.object(publication,"_create_draft",return_value=draft), \
                 mock.patch.object(publication,"_release_asset_list",side_effect=[{},remote]), \
                 mock.patch.object(publication,"_upload_release_asset"), \
                 mock.patch.object(publication,"_discard_staging") as discard, \
                 mock.patch.object(publication,"_publish_draft") as publish:
                write_tag = mock.Mock()
                with self.assertRaisesRegex(ValueError,"Invalid asset download URL"):
                    publication._release_assets(draft["tag_name"],[file],upstream_version="8.1.3",
                        strict_batch=True,records=[record],target_commitish="a"*40,batch="b"*64,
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
            draft={"id":1,"draft":True,"tag_name":"test","prerelease":False}
            public=dict(draft,draft=False)
            with mock.patch.object(publication,"_release_api",return_value=draft), \
                 mock.patch.object(publication,"_release_by_id",side_effect=[draft,public]), \
                 mock.patch.object(publication,"_release_asset_list",side_effect=[item,item,item]), \
                 mock.patch.object(publication,"_publish_draft") as publish, \
                 mock.patch.object(publication,"_reconcile_latest_release") as latest, \
                 mock.patch.object(publication,"file_sha256",side_effect=AssertionError("repeated local hash")):
                self.assertEqual({file.name:item[file.name]["browser_download_url"]},
                    publication._release_assets("test",[file],upstream_version="8.1.3",strict_batch=True,records=[record]))
                latest.assert_called_once_with("test", snapshot=False)
                self.assertIn("[Download (7 B)](https://example.com/fixture.zip)", publish.call_args.kwargs["notes"])
            changed={file.name:dict(item[file.name],digest="sha256:"+"b"*64)}
            with mock.patch.object(publication,"_release_api",return_value=draft), \
                 mock.patch.object(publication,"_release_by_id",side_effect=[draft,public]), \
                 mock.patch.object(publication,"_release_asset_list",side_effect=[item,item,changed]), \
                 mock.patch.object(publication,"_publish_draft"), \
                 mock.patch.object(publication,"_reconcile_latest_release") as latest, \
                 mock.patch.object(publication,"file_sha256",side_effect=AssertionError("repeated local hash")):
                with self.assertRaisesRegex(ValueError,"content differs"):
                    publication._release_assets("test",[file],upstream_version="8.1.3",strict_batch=True,records=[record])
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
            with patch.object(publication,"_run") as run:
                for digest in (None,"sha256:bad","sha1:"+"a"*40):
                    with self.assertRaisesRegex(ValueError,"asset digest"):
                        publication._confirm_asset("fixture",file,{"size":7,"digest":digest})
                run.assert_not_called()
                publication._confirm_asset("fixture",file,{"size":7,"digest":"sha256:"+hashlib.sha256(b"fixture").hexdigest()})


if __name__ == "__main__":
    unittest.main()

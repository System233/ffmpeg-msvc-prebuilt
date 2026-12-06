"""Acceptance evidence is bound to a completed worker, not a short job name."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from ffbuild.targets import ci_setting
from unittest.mock import patch

from ffbuild import acceptance, run_artifacts
from native_fixture import successful_worker, sdk_report_fixture, distribution_names, simulated_worker_steps


class AcceptanceEvidence(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.folder = root / "Release"
        self.folder.mkdir()
        self.row = dict(id="ffmpeg-8.1.3_x64-windows-shared-lgpl-r"+"a"*12,yaml="8.1.3",version="8.1.3",
            package="ffmpeg[base]",
            triplet="x64-windows",features=["base"],
            license="lgpl",linkage="shared",recipe_hash="a"*64,
            release_date="2026-12-04",source_pin=dict(repository="ffmpeg/ffmpeg",ref="n8.1.3",sha512="c"*128))
        self.plan = root / "plan.json"
        self.plan.write_text(json.dumps(dict(schema=3,jobs=[self.row['id']],required=[self.row],
            reuse=[],publication_required=True,request=dict(yaml="8.1.3",date=self.row["release_date"],
            repository_commit="d"*40,plan_attempt=1,production=True,ref="",commit="",sha512="",vcpkg_tag=ci_setting("VCPKG_TAG")))))
        for name in distribution_names(self.row):
            (self.folder/name).write_bytes(b"fixture")
        self.report = root / "sdk.json"
        self.report.write_text(json.dumps(sdk_report_fixture(self.row)))
        self.artifact = dict(id=123,digest="sha256:"+"e"*64, name=self.row["id"]+"-a2",created_at="2026-12-04T01:02:00Z")
        self.binding = dict(run_id=99,attempt=2,repository_commit="d"*40,plan_attempt=1,artifact=self.artifact)

    def record(self):
        return acceptance.record_worker(self.plan,self.row,self.folder,
            reports={"verify-sdk":self.report},**self.binding)

    def verify(self, record, **changes):
        acceptance.verify_record(record,row=self.row,plan_file=self.plan,**dict(self.binding,**changes))

    def test_exact_attempt_plan_artifact_and_payload(self):
        record = self.record()
        self.verify(record)
        acceptance.verify_payload(record,self.folder)
        for changes in (dict(attempt=1),dict(run_id=98),dict(artifact=dict(id=124,digest="e"*64)),
                        dict(artifact=dict(id=123,digest="f"*64))):
            with self.assertRaises(ValueError):
                self.verify(record,**changes)
        (self.folder/(self.row["id"]+".audit.zip")).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError,"payload"):
            acceptance.verify_payload(record,self.folder)

    def test_worker_binding_rejects_noncanonical_artifact_and_evidence_types(self):
        for bad in (True,1.5,"12.0","-1",None):
            with self.subTest(identifier=bad),self.assertRaises(ValueError):
                acceptance.artifact_identity({"id":bad,"digest":"a"*64})
        self.assertEqual({"id":123,"digest":"a"*64},
                         acceptance.artifact_identity({"id":"123","digest":"sha256:"+"a"*64}))
        record=self.record()
        for change in ({"schema":True},{"attempt":2.0},{"unexpected":"field"}):
            with self.subTest(change=change),self.assertRaisesRegex(ValueError,"trusted plan"):
                self.verify(dict(record,**change))


    def test_missing_public_archive_and_extra_asset_fail_closed(self):
        record = self.record()
        name = next(n for n in distribution_names(self.row) if n.endswith("-debug-261204.zip"))
        file = self.folder / name
        file.unlink()
        with self.assertRaisesRegex(ValueError,"distribution assets"):
            self.record()
        missing = copy.deepcopy(record)
        del missing["files"][name]
        with self.assertRaisesRegex(ValueError,"distribution integrity"):
            self.verify(missing)
        file.write_bytes(b"fixture")
        (self.folder/"extra.zip").write_bytes(b"fixture")
        with self.assertRaisesRegex(ValueError,"distribution assets"):
            self.record()

    def test_worker_target_cannot_include_unplanned_cache_or_other_fields(self):
        for field,value in (("seed_key","not-a-target"),("seed_prefix","not-a-target"),("extra",True)):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError,"immutable plan"):
                acceptance.record_worker(self.plan,dict(self.row,**{field:value}),self.folder,
                                         reports={"verify-sdk":self.report},**self.binding)

    def test_source_and_recipe_change_invalidate_target(self):
        identity = acceptance.target_identity(self.row)
        self.assertEqual(identity,acceptance.target_identity(dict(self.row,release_date="2026-12-05")))
        self.assertNotEqual(identity,acceptance.target_identity(dict(self.row,recipe_hash="f"*64,id="ffmpeg-8.1.3_x64-windows-shared-lgpl-r"+"f"*12)))
        changed = copy.deepcopy(self.row)
        changed["source_pin"]["sha512"] = "e"*128
        self.assertNotEqual(identity,acceptance.target_identity(changed))
        with self.assertRaises(ValueError):
            acceptance.target_identity(dict(self.row,source_pin=None))

    def test_failed_sdk_and_missing_worker_record_fail_closed(self):
        self.report.write_text(json.dumps(dict(schema=1,suite="verify-sdk",passed=False,results=[])))
        with self.assertRaisesRegex(ValueError,"SDK validation"):
            self.record()
        with self.assertRaisesRegex(ValueError,"Missing successful"):
            run_artifacts.worker_evidence(99,self.row,plan_file_path=self.plan,
                plan_attempt=1,attempt=2,repository_commit="d"*40,
                job=successful_worker(self.row,started="2026-12-04T01:00:00Z"),
                artifacts=[])

    def test_incomplete_or_fabricated_sdk_case_rejected_at_producer_and_consumer(self):
        record = self.record()
        for mutate in (
                lambda r:r["results"].pop(),
                lambda r:r["results"].append(copy.deepcopy(r["results"][0])),
                lambda r:r["results"][0].update(id="arbitrary-pass"),
                lambda r:r["results"][0].update(compile_link="failed"),
                lambda r:r["results"][0].update(runtime="skipped",reason="host_architecture_incompatible"),
                lambda r:r.update(runtime_skipped=1),
                lambda r:r.update(results=[{"id":"one"}]),
                lambda r:r.update(passed=False)):
            broken = copy.deepcopy(record)
            mutate(broken["reports"]["verify-sdk"])
            with self.subTest(report=broken["reports"]["verify-sdk"]["results"][:1]):
                with self.assertRaises(ValueError):
                    self.verify(broken)
                self.report.write_text(json.dumps(broken["reports"]["verify-sdk"]))
                with self.assertRaises(ValueError):
                    self.record()

    def test_public_and_installed_contract_all_architectures_and_optional_modules(self):
        from ffbuild.sdk_validation import assert_report
        for triplet in ("x86-windows","x64-windows","arm-windows","arm64-windows"):
            for linkage in ("shared","static"):
                for features in ([],["ffplay","ffprobe","postproc","avresample"]):
                    row = dict(self.row,triplet=triplet,linkage=linkage,features=features)
                    for suite in ("verify-sdk","verify-installed-sdk"):
                        with self.subTest(triplet=triplet,linkage=linkage,features=features,suite=suite):
                            report = sdk_report_fixture(row,suite)
                            assert_report(report,suite,row)
                            if triplet.startswith("arm"):
                                assert_report(sdk_report_fixture(row,suite,runtime="passed"),suite,row)
                            else:
                                with self.assertRaisesRegex(ValueError,"native SDK runtime"):
                                    assert_report(sdk_report_fixture(row,suite,runtime="skipped"),suite,row)
                            report["results"].pop()
                            with self.assertRaisesRegex(ValueError,"case set"):
                                assert_report(report,suite,row)

    def test_exact_worker_artifacts_reject_duplicates_stale_and_missing_start(self):
        self.record()
        compact=dict(name="acceptance-a2-"+self.row["id"],created_at="2026-12-04T01:02:00Z")
        job=successful_worker(self.row,started="2026-12-04T01:00:00Z")
        with patch.object(run_artifacts.github,"download_artifact") as download:
            for listing,producer in (
                ([compact,self.artifact,self.artifact],job),
                ([compact,dict(self.artifact,created_at="2026-12-03T00:00:00Z")],job),
                ([compact,self.artifact],dict(job,started_at="")),
                ([compact,compact,self.artifact],job),
                ([compact,dict(self.artifact,expired=True)],job)):
                with self.assertRaises(ValueError):
                    run_artifacts.worker_evidence(99,self.row,plan_file_path=self.plan,
                        plan_attempt=1,attempt=2,repository_commit="d"*40,
                        job=producer,artifacts=listing)
            download.assert_not_called()

    def test_artifact_timestamp_cannot_follow_completed_worker(self):
        job={"started_at":"2026-12-04T01:00:00Z","completed_at":"2026-12-04T01:10:00Z"}
        artifact=dict(name="x",created_at="2026-12-04T01:02:00Z")
        self.assertEqual(artifact,run_artifacts.produced_artifact([artifact],"x",job))
        for timestamp in ("2026-12-04T04:10:00Z","2026-12-04T00:59:59Z","not-a-time"):
            self.assertIsNone(run_artifacts.produced_artifact([dict(artifact,created_at=timestamp)],"x",job))

    def test_verified_payload_checks_all_collisions_before_moving_files(self):
        import shutil
        record=self.record()
        dest=self.folder.parent/"destination"
        dest.mkdir()
        names=list(record["files"])
        (dest/names[-1]).write_bytes(b"existing")
        def download(run,name,folder):
            self.assertEqual((99,self.artifact["name"]),(run,name))
            shutil.copytree(self.folder,folder,dirs_exist_ok=True)
        with patch.object(run_artifacts.github,"download_artifact",side_effect=download):
            with self.assertRaisesRegex(ValueError,"Overlapping"):
                run_artifacts.download_verified_payload(record,dest)
            self.assertEqual([names[-1]],[p.name for p in dest.iterdir()])
            self.assertEqual(b"existing",(dest/names[-1]).read_bytes())
            (dest/names[-1]).unlink()
            run_artifacts.download_verified_payload(record,dest)
            acceptance.verify_payload(record,dest)

    def test_worker_record_can_be_read_without_distribution_download(self):
        record = self.record()
        artifact = dict(name="acceptance-a2-"+self.row["id"],created_at="2026-12-04T01:02:00Z")
        def download(run,name,folder):
            self.assertEqual((99,artifact["name"]),(run,name))
            (folder/"worker-acceptance.json").write_text(json.dumps(record))
        with patch.object(run_artifacts,"worker_step_names",side_effect=simulated_worker_steps), \
             patch.object(run_artifacts.github,"download_artifact",side_effect=download) as mock:
            actual = run_artifacts.worker_evidence(99,self.row,plan_file_path=self.plan,
                plan_attempt=1,attempt=2,repository_commit="d"*40,
                job=successful_worker(self.row,started="2026-12-04T01:00:00Z"),
                artifacts=[artifact,self.artifact])
        self.assertEqual(record,actual)
        mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()

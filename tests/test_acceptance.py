"""Acceptance evidence is bound to a completed worker, not a short job name."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ffbuild import acceptance, run_artifacts
from native_fixture import successful_worker


class AcceptanceEvidence(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.folder = root / "Release"
        self.folder.mkdir()
        self.row = dict(id="ffmpeg-fixture",yaml="8.1.3",version="8.1.3",
            port="ffmpeg",tester_port="ffmpeg-tester",package="ffmpeg[base]",
            triplet="x64-windows",features=["base"],requested_features=["base"],
            license="lgpl",linkage="shared",recipe_hash="a"*64,validation_hash="b"*64,
            source_pin=dict(repository="ffmpeg/ffmpeg",ref="n8.1.3",sha512="c"*128))
        self.plan = root / "plan.json"
        self.plan.write_text(json.dumps(dict(schema=3,jobs=[self.row],required=[self.row],
            reuse=[],request=dict(repository_commit="d"*40,plan_attempt=1))))
        for suffix in (".var.yaml",".audit.zip"):
            (self.folder/(self.row["id"]+suffix)).write_bytes(b"fixture")
        self.report = root / "sdk.json"
        self.report.write_text(json.dumps(dict(schema=1,suite="verify-sdk",passed=True,results=[{"id":"one"}])))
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

    def test_source_and_validation_change_invalidate_target(self):
        identity = acceptance.target_identity(self.row)
        self.assertEqual(identity,acceptance.target_identity(dict(self.row,release_date="2026-12-04")))
        self.assertNotEqual(identity,acceptance.target_identity(dict(self.row,validation_hash="f"*64)))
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
                distribution=self.artifact,artifacts=[])

    def test_worker_record_can_be_read_without_distribution_download(self):
        record = self.record()
        artifact = dict(name="acceptance-a2-"+self.row["id"],created_at="2026-12-04T01:02:00Z")
        def download(run,name,folder):
            self.assertEqual((99,artifact["name"]),(run,name))
            (folder/"worker-acceptance.json").write_text(json.dumps(record))
        with patch.object(run_artifacts.github,"download_artifact",side_effect=download) as mock:
            actual = run_artifacts.worker_evidence(99,self.row,plan_file_path=self.plan,
                plan_attempt=1,attempt=2,repository_commit="d"*40,
                job=successful_worker(self.row,started="2026-12-04T01:00:00Z"),
                distribution=self.artifact,artifacts=[artifact])
        self.assertEqual(record,actual)
        mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()

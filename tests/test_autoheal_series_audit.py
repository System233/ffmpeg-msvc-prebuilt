"""Independent batch audit is bound to exact projected commits and real Git objects."""
import json
import os
import subprocess
import unittest
from pathlib import Path
from ffbuild.process import git_text
from ffbuild.identity import file_sha256
from unittest.mock import patch, Mock

from ffbuild.autoheal import audit, build, delivery, projection, series
import test_autoheal_projection as fixture
from test_autoheal_projection import REPO

APPROVE={"decision":"approve","summary":"Reviewed actual projected version correction.",
         "findings":[],"limitations":[]}
REJECT={"decision":"reject","summary":"Independent review found a defect.",
        "findings":[{"severity":"high","location":"patches","description":"Incorrect change.",
                     "remediation":"Correct the implementation."}],"limitations":[]}


class SeriesAuditTests(unittest.TestCase):
    setUp=fixture.ProjectionTests.setUp
    git=fixture.ProjectionTests.git
    write=fixture.ProjectionTests.write
    commit_fix=fixture.ProjectionTests.commit_fix
    context=fixture.ProjectionTests.context

    def fixture(self, *, shared=False):
        self.git("checkout","--detach",self.main)
        self.commit_fix("7.1.5",patch="7.x/shared.patch",create=True)
        self.commit_fix("8.1.3",patch="7.x/shared.patch" if shared else "8.x/independent.patch",
                        create=not shared)
        self.commit_fix("6.1.6",patch="6.x/independent.patch",create=True)
        versions=["7.1.5","8.1.3","6.1.6"]
        data=self.context(self.main,[(v,None,False) for v in versions])
        data.update(collection_sha256="a"*64,collection_directory=str(Path(self.tmp.name)/"collection"))
        for v,t in data["targets"].items():
            t.update(target_yaml=v,baseline_commit=self.main,source_snapshot={},diagnostics=[{"row":{
                "source_pin":{"repository":"ffmpeg/ffmpeg","ref":"n"+v,"sha512":"a"*128}}}],successful=[])
        (self.root/"fix_report.md").write_text("Native evidence fixture; unresolved versions must not be approved.")
        candidate=Path(self.tmp.name)/"candidate"
        with patch.object(build,"successful_feedback",side_effect=lambda v,w:[
                {"yaml":v,"ffmpeg_build":"passed","consumer_compile_link":"passed","binary_inspection":"passed"}]):
            series.export_repair(self.root,data,candidate)
        trusted=Path(self.tmp.name)/"trusted"
        subprocess.run(["git","clone","-q","--single-branch","--branch","main","--no-local",
                        str(self.root),str(trusted)],check=True)
        return data,candidate,trusted,Path(self.tmp.name)/"audit"

    def test_exact_independent_audit_rebinds_dependency_closed_subset(self):
        data,candidate,root,output=self.fixture(shared=True)
        seen=[]
        def review(config,prompt,context,**kw):
            value=json.loads(prompt)
            seen.append((value["target"],len(value["entire_destination"])))
            self.assertNotIn("commit_subject",audit.VERDICT["properties"])
            self.assertNotIn("commit_body",audit.VERDICT["properties"])
            self.assertIn("never generate replacements",(Path(audit.ROOT)/".agents/skills/ffmpeg-autoheal-audit/SKILL.md").read_text(encoding="utf-8"))
            return (REJECT if value["target"]=="7.1.5" else APPROVE,"response-"+value["target"])
        refs=git_text(root,"show-ref")
        with patch.object(audit,"api_config",return_value=Mock(model="fixture")), \
             patch.object(audit,"review",side_effect=review), \
             patch.object(build,"build",side_effect=AssertionError("Audit must not build")):
            record=audit.run(root,data,candidate,output,repo=REPO)
        self.assertEqual([("7.1.5",3),("8.1.3",3),("6.1.6",3),("6.1.6",1)],seen)
        group,=record["approved"]
        self.assertEqual(["6.1.6"],group["delivery"]["completed"])
        self.assertEqual("6.1.6",group["reviews"][0]["target"])
        self.assertEqual(self.main,git_text(root,"rev-parse","HEAD"))
        self.assertEqual(refs,git_text(root,"show-ref"))
        self.assertEqual("",git_text(root,"status","--porcelain"))
        digest=file_sha256(output/"audit.json",audit.MAX_RECORD)
        self.assertEqual(record,audit.verify(root,data,candidate,output,repo=REPO,expected_digest=digest))
        with patch.object(delivery.github,"repository",return_value=REPO), \
             patch.object(delivery,"run") as writer:
            with self.assertRaisesRegex(ValueError,"trusted producer digest"):
                delivery.deliver(root,data,candidate,output,expected_digest="0"*64)
            writer.assert_not_called()
        report=candidate/"repair-report.md"
        original=report.read_bytes()
        report.write_bytes(original+b"changed")
        with self.assertRaises(ValueError):
            audit.verify(root,data,candidate,output,repo=REPO,expected_digest=digest)
        report.write_bytes(original)
        record["approved"][0]["delivery"]["tree"]="f"*40
        (output/"audit.json").write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError,"trusted producer digest"):
            audit.verify(root,data,candidate,output,repo=REPO,expected_digest=digest)
        with self.assertRaisesRegex(ValueError,"exact reconstructed"):
            audit.verify(root,data,candidate,output,repo=REPO,
                expected_digest=file_sha256(output/"audit.json",audit.MAX_RECORD))

    def test_all_approved_versions_use_one_audit_each(self):
        data,candidate,root,output=self.fixture()
        with patch.object(audit,"api_config",return_value=Mock(model="fixture")), \
             patch.object(audit,"review",return_value=(APPROVE,"response")) as model:
            record=audit.run(root,data,candidate,output,repo=REPO)
        self.assertEqual(3,model.call_count)
        self.assertEqual(["7.1.5","8.1.3","6.1.6"],record["approved"][0]["delivery"]["completed"])
        self.assertEqual([],record["rejected"])

    def test_model_cannot_issue_a_replacement_commit_message(self):
        for bad in (dict(APPROVE,commit_subject="fix"),dict(APPROVE,limitations=["unknown"]),
                    dict(REJECT,findings=[])):
            with self.assertRaises(ValueError):
                audit.validate_verdict(bad)


if __name__=="__main__":
    unittest.main()

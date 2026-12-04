"""Policy regressions: diagnostics are eligible, candidates remain untrusted."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from ffbuild.autoheal import policy, repair, collect
from test_autoheal import artifact, job, plan_row, run_data, SOURCE_LOG, SHA


def failed_patch(root, line=7816, index="001", patch="0068-dependencies-master.patch"):
    return (f"-- Applying patch {root}/000-0003-fix-windowsinclude.patch\n"
            f"-- Applying patch {root}/{index}-{patch}\n"
            "CMake Error: Applying patch failed: Checking patch configure...\n"
            f"Hunk #1 succeeded at {line - 32} (offset 65 lines).\n"
            f"error: patch failed: configure:{line}\n"
            "error: configure: patch does not apply\n")


class DiagnosisPolicy(unittest.TestCase):
    def test_patch_failures_across_architectures_are_diagnosable(self):
        for root,line,index in (("D:/a/_work/ffmpeg-master/patches",7816,"001"),
                                ("C:/runner/other/patches",7982,"004")):
            self.assertEqual(("build","source_patch",True),
                             policy.classify(job(plan_row()),failed_patch(root,line,index)))

    def test_unknown_diagnostics_allowed_not_just_source_filenames(self):
        for log in (
            "ERROR: amf requested but not found",
            "configure: unknown option --enable-old-option",
            "LINK : fatal error LNK1120: 1 unresolved externals",
            "consumer tester failed to resolve an exported symbol",
            "error: building ffmpeg:arm64-windows failed with: BUILD_FAILED",
            "error: building ffmpeg-tester:arm64-windows failed with: BUILD_FAILED",
            "fatal error C1083: Cannot open include file: 'runner.h'",
            "artifact_count = 0; error C2065: undeclared identifier",
            "timeout was not declared in this scope",
            "Cache miss for optional debug package\nERROR: configure option unsupported",
        ):
            with self.subTest(log=log):
                self.assertTrue(policy.classify(job(plan_row()), log)[2])
        self.assertEqual(("build", "diagnosis_required", True),
                         policy.classify(job(plan_row()), "ERROR: configure option unsupported"))

    def test_explicit_infrastructure_and_external_dependency_still_blocked(self):
        for log in (
            "error: cache miss, runner returned HTTP 503",
            "fatal: unable to access: Could not resolve host",
            "Error: artifact expired",
            "connection reset",
            "error: no space left on device",
            "error: building openssl:arm64-windows failed with: BUILD_FAILED",
            "error: building libvpx[core]:x64-windows failed with: BUILD_FAILED",
            "error: building openssl:arm64-windows failed with: BUILD_FAILED\n" + SOURCE_LOG,
            "",
            "   \n",
        ):
            with self.subTest(log=log):
                self.assertFalse(policy.classify(job(plan_row()), log)[2])
        row = plan_row()
        self.assertFalse(policy.classify(job(row, conclusion="timed_out"), SOURCE_LOG)[2])
        self.assertFalse(policy.classify(job(row, step="Verify and package installed vcpkg result"), SOURCE_LOG)[2])
        j = job(row)
        j["steps"].append({"name": "Unrecognized failed cleanup", "conclusion": "failure"})
        self.assertFalse(policy.classify(j, SOURCE_LOG)[2])

    def test_sdk_report_is_retained_in_collect_context(self):
        row=plan_row()
        failed=job(row,step="Validate extracted public SDK and CLI")
        failed["started_at"]="2026-12-04T00:00:00Z"
        report_name=f"sdk-consumer-a1-{row['id']}"
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            def logs(run,name,destination):
                path=destination/name/"public-sdk-tests.json"
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_text("public-sdk-tests.json: unresolved exported symbol",encoding="utf-8")
                return [path]
            with mock.patch.object(collect,"_artifact_logs",side_effect=logs), \
                 mock.patch.object(collect,"_job_log",side_effect=ValueError("fixture no job log")):
                result=collect.capture(1,1,row,failed,[{"name":report_name,"created_at":"2026-12-04T00:01:00Z"}],root)
            self.assertEqual("distribution_consumer",result["classification"])
            self.assertIn("unresolved exported symbol",result["diagnostic"])
            self.assertEqual(1,len(result["logs"]))


class DeclineContract(unittest.TestCase):
    def test_repair_worker_declines_without_candidate(self):
        from ffbuild.autoheal import build
        with tempfile.TemporaryDirectory() as temp:
            data={"base_sha":SHA,"targets":{"master":{"allow_new":False}}}
            with mock.patch.dict("os.environ",{"OPENAI_BASE_URL":"https://example.invalid/v1","OPENAI_MODEL":"fixture","OPENAI_API_KEY":"fixture-only"}), \
                 mock.patch.object(build,"context",return_value=data), \
                 mock.patch.object(repair,"_git",return_value=SHA), \
                 mock.patch("ffbuild.autoheal.runner.PiSession"), \
                 mock.patch.object(build,"runtime_dir",return_value=Path(temp)), \
                 mock.patch("ffbuild.autoheal.runner.supervise",return_value=3), \
                 mock.patch.object(repair,"require_ready"), \
                 mock.patch.object(repair,"check_worktree",return_value=[]) as scope:
                out=Path(temp)/"out"
                self.assertFalse(repair.repair(out))
                self.assertFalse(out.exists())
                scope.assert_called_once()
                scope.return_value=["ffmpeg/master.yaml"]
                with self.assertRaises(ValueError):
                    repair.repair(out)



if __name__ == "__main__":
    unittest.main()

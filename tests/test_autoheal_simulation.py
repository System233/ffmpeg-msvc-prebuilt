"""Failure-injection simulations for the FFmpeg Auto-Heal control plane.

All tests are offline. No vcpkg, compiler, GitHub API or PR is invoked.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_autoheal_native import consumer_evidence
from ffbuild.autoheal import delivery, pr_state, triage

SHA = "a" * 40
SIG = "b" * 64
ABI = "c" * 64
REPO = "simulated/example"


def row(variant: str) -> dict:
    return {"yaml": "8.1.1", "id": variant, "triplet": "x64-windows",
            "abi_hash": ABI, "package": "ffmpeg[all-gpl]", "port": "ffmpeg", "tester_port": "ffmpeg-tester", "license": "gpl", "linkage": "shared"}


def failed_job(variant: str) -> dict:
    return {"id": len(variant) + 1, "name": "Build / ffbuild-" + variant,
            "conclusion": "failure",
            "steps": [{"name": "Build and test via native vcpkg", "conclusion": "failure"}]}


def artifact(variant: str) -> dict:
    return {"name": "build-logs-a1-8.1.1-" + variant, "expired": False}


def source() -> dict:
    return {"id": 1234, "name": "Build All FFmpeg Versions",
            "head_sha": SHA, "head_branch": "main", "run_attempt": 1,
            "conclusion": "failure", "event": "pull_request",
            "html_url": "https://github.com/simulated/example/actions/runs/1234"}


def report() -> dict:
    v = row("v1")
    value = triage.analyze(source(), 1, [failed_job("v1")],
                           [artifact("v1")], {"jobs": [v]},
                           logs={artifact("v1")["name"]:
                                 "libavcodec/worker.c:21: error C2065: missing symbol\n"})
    value["pr"] = {"number": 4, "head": pr_state.repair_branch("8.1.1",1234,1),
                   "author": "ffmpeg-dev[bot]", "head_sha": SHA}
    return value


class SimulatedSafetyCases(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": "4321", "GITHUB_RUN_ATTEMPT": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_different_source_failures_same_version_do_not_claim_one_root_cause(self):
        left, right = row("v1"), row("v2")
        logs = {artifact("v1")["name"]:
                "libavcodec/decode.c:44: error C2065: missing codec field\n",
                artifact("v2")["name"]:
                "libavfilter/unrelated.c:15: error C1083: missing include\n"}
        value = triage.analyze(source(), 1, [failed_job("v1"), failed_job("v2")],
                               [artifact("v1"), artifact("v2")],
                               {"jobs": [left, right]}, logs=logs)
        self.assertEqual(1, len(value["groups"]))
        group = value["groups"][0]
        self.assertTrue(group["repairable"], "Distinct source diagnostics permit bounded diagnosis")
        self.assertEqual("multiple_build_diagnostics", group["classification"])
        self.assertEqual(2, len({j["signature"] for j in group["jobs"]}))

    def test_closed_historical_pr_can_start_new_occurrence(self):
        value = source()
        value.update({"event": "workflow_dispatch", "name": "Build FFmpeg Release", "head_branch": "main", "status": "completed"})
        def fake_api(path):
            if "/pulls?state=open" in path:
                return []
            if "/pulls?head=" in path:
                return [{"state": "closed", "number": 8}] if "-r1234" not in path else []
            return {"run_started_at": "2026-11-23T01:00:00Z"}
        v = dict(row("v1"), release_date="2026-11-25")
        request = {"yaml":"8.1.1", "date":"2026-11-25", "production":True,
                   "repository_commit":SHA, "ref":"", "commit":"", "sha512":""}
        with mock.patch.object(triage.github, "run_data",
                               return_value=(value, 1, [failed_job("v1")],
                                             [artifact("v1")])), \
             mock.patch.object(triage.github, "api", side_effect=fake_api), \
             mock.patch.object(triage, "_plan_from_artifact",
                               return_value={"jobs": [v], "request":request}), \
             mock.patch.object(triage, "_sample_log",
                               return_value="libavcodec/source.c:11: error C2065: bad symbol"):
            report = triage.triage_run(1234)
        self.assertTrue(report["trusted_repair_source"])
        self.assertEqual("8.1.1", report["repair_target"])
        self.assertEqual(pr_state.repair_branch("8.1.1",1234,1), report["groups"][0]["branch"])

    def test_untrusted_report_cannot_inject_html_or_mentions(self):
        text = delivery.public_text("<!-- bogus --> @someone [click](https://example.invalid)")
        self.assertNotIn("<!--", text)
        self.assertNotIn("@someone", text)
        self.assertNotIn("[click]", text)

if __name__ == "__main__":
    unittest.main()

"""Independent audit: real Git replay, local Responses HTTP, fail-closed delivery."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from test_autoheal_native import consumer_evidence
from ffbuild.autoheal import audit, delivery, triage
from ffbuild.autoheal.api import api_config, APIConfig
from ffbuild.versions import ROOT
from test_autoheal import artifact, job, plan_row, run_data, SOURCE_LOG, ABI, SHA

APPROVE = {"decision": "approve", "summary": "Reviewed", "findings": [], "limitations": [],
           "commit_subject": "fix(8.1.1): restore Windows macro and declaration",
           "commit_body": "Preserve the Windows macro and restore the declaration required by MSVC."}
REJECT = {"decision": "reject", "summary": "Behavior removed", "findings": [
    {"severity": "high", "location": "libavcodec/example.c:42",
     "description": "Initialization is bypassed", "remediation": "Preserve initialization"}
], "limitations": [], "commit_subject": "", "commit_body": ""}
INCONCLUSIVE = {"decision": "inconclusive", "summary": "Missing context", "findings": [], "limitations": ["Missing source"], "commit_subject": "", "commit_body": ""}


def report_for(base=SHA):
    row = dict(plan_row(), package="ffmpeg[all-gpl]", port="ffmpeg", tester_port="ffmpeg-tester",
               license="gpl", linkage="shared")
    value = triage.analyze(dict(run_data(), head_sha=base), 1, [job(row)], [artifact(row)],
                           {"jobs": [row]}, logs={artifact(row)["name"]: SOURCE_LOG})
    value["trusted_repair_source"] = True
    return value


def write_candidate(directory, report, patch=None, candidate="d"*40, tree="e"*40):
    from ffbuild.autoheal.repair import repair_base
    directory.mkdir(parents=True, exist_ok=True)
    patch = patch if patch is not None else b"diff --git a/x b/x\n"
    text = b"Observed local feedback; full PR CI pending.\n"
    (directory/"repair.patch").write_bytes(patch)
    (directory/"repair-report.md").write_bytes(text)
    manifest = {"schema": 3, "decision": "candidate", "yaml": "8.1.1",
                "run_id": report["source"]["run_id"], "run_attempt": report["source"]["run_attempt"],
                "base_sha": repair_base(report), "patch_sha256": hashlib.sha256(patch).hexdigest(),
                "report_sha256": hashlib.sha256(text).hexdigest(), "tree": tree,
                "paths": ["ffmpeg/8.1.1.yaml"],
                "local_feedback": {"tree": tree, "ffmpeg_build": "passed"}}
    (directory/"manifest.json").write_text(json.dumps(manifest),encoding="utf-8")
    return manifest


def write_verdict(directory, binding, verdict, **extra):
    record = {"schema":1,"binding":binding,"model":"audit-test","response_id":"resp_test",
              "decision":verdict["decision"],"verdict":verdict,"audit_run":6789,"audit_attempt":2}
    record.update(extra)
    audit.write_record(directory, record)


class AuditGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.candidate, self.output = root/"candidate", root/"audit"
        self.report = report_for()
        self.manifest = write_candidate(self.candidate, self.report)
        self.binding, _, _ = audit.candidate_identity(self.report,"8.1.1",self.candidate)

    def verify(self):
        return audit.verify_delivery(self.report,"8.1.1",self.candidate,self.output)

    def test_approve_and_exact_binding(self):
        write_verdict(self.output,self.binding,APPROVE)
        self.assertTrue(self.verify())
        report = (self.output / "audit-report.md").read_text(encoding="utf-8")
        self.assertIn("Decision: approve", report)
        self.assertIn(self.binding["candidate_tree"], report)
        self.assertIn(self.binding["patch_sha256"], report)
        self.assertIn("no rebuild or test execution", report)
        self.assertIn(APPROVE["summary"], report)
        # Even a whitespace change to the manifest invalidates approval.
        path=self.candidate/"manifest.json"
        path.write_bytes(path.read_bytes()+b"\n")
        with self.assertRaisesRegex(ValueError,"does not match"):
            self.verify()

    def test_reject_inconclusive_missing_and_forged_block_writer(self):
        with mock.patch.object(delivery,"run") as run, \
             mock.patch.object(delivery.github,"api") as api:
            with self.assertRaises(ValueError):
                delivery.deliver(self.report,"8.1.1",self.candidate,self.output)
            for verdict in (REJECT,INCONCLUSIVE):
                write_verdict(self.output,self.binding,verdict)
                with self.assertRaisesRegex(ValueError,"did not approve"):
                    delivery.deliver(self.report,"8.1.1",self.candidate,self.output)
            for key in ("patch_sha256","candidate_tree","manifest_sha256","base_sha","run_id","run_attempt"):
                write_verdict(self.output,dict(self.binding,**{key:"forged"}),APPROVE)
                with self.assertRaisesRegex(ValueError,"does not match"):
                    delivery.deliver(self.report,"8.1.1",self.candidate,self.output)
            run.assert_not_called()
            api.assert_not_called()




    def test_wrong_workflow_attempt_and_changed_report_cannot_authorize_delivery(self):
        write_verdict(self.output, self.binding, APPROVE)
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS":"true", "GITHUB_RUN_ID":"6789", "FFBUILD_AUDIT_ATTEMPT":"3"}):
            with self.assertRaisesRegex(ValueError, "different workflow attempt"):
                self.verify()
        path = self.candidate / "repair-report.md"
        path.write_bytes(path.read_bytes()+b"changed")
        with self.assertRaises(ValueError):
            self.verify()

    def test_modified_patch_rejected(self):
        write_verdict(self.output,self.binding,APPROVE)
        patch=self.candidate/"repair.patch"
        patch.write_bytes(patch.read_bytes()+b"\n")
        with self.assertRaises(ValueError):
            self.verify()

    def test_safe_decline_does_not_call_api(self):
        (self.candidate/"repair.patch").unlink()
        manifest={key:self.manifest[key] for key in ("yaml","run_id","run_attempt","base_sha")}
        manifest.update(schema=3,decision="no_safe_fix")
        (self.candidate/"manifest.json").write_text(json.dumps(manifest),encoding="utf-8")
        with mock.patch.object(audit,"responses") as call:
            audit.audit(self.report,"8.1.1",self.candidate,self.output)
            call.assert_not_called()
        self.assertFalse(self.verify())

    def test_approval_requires_specific_commit_message(self):
        self.assertEqual((APPROVE["commit_subject"], APPROVE["commit_body"]),
                         audit.commit_message("8.1.1", APPROVE))
        for subject in ("", "fix(8.1.1): repair failed MSVC build", "fix(8.1.1): fix build",
                        "fix(master): restore declaration", "fix(8.1.1): valid\nsecond line"):
            with self.subTest(subject=subject), self.assertRaises(ValueError):
                audit.commit_message("8.1.1", dict(APPROVE, commit_subject=subject))
        for body in ("", "Autoheal-Source-Run: 123", "Co-authored-by: Example"):
            with self.subTest(body=body), self.assertRaises(ValueError):
                audit.commit_message("8.1.1", dict(APPROVE, commit_body=body))

    def test_invalid_message_cannot_authorize_delivery(self):
        write_verdict(self.output, self.binding, APPROVE)
        path = self.output / "audit.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["verdict"]["commit_subject"] = "fix(8.1.1): repair failed MSVC build"
        path.write_text(json.dumps(record), encoding="utf-8")
        with mock.patch.object(delivery, "run") as run, mock.patch.object(delivery.github, "api") as api:
            with self.assertRaises(ValueError):
                delivery.deliver(self.report, "8.1.1", self.candidate, self.output)
            run.assert_not_called()
            api.assert_not_called()

    def test_invalid_approval_with_findings(self):
        with self.assertRaises(ValueError):
            audit.validate_verdict(dict(REJECT,decision="approve"))
        with self.assertRaises(ValueError):
            audit.validate_verdict({"decision":"approve"})
        with self.assertRaises(ValueError):
            audit.validate_verdict(dict(APPROVE,findings="none"))


class AuditProtocol(unittest.TestCase):
    def test_default_and_override_config(self):
        with mock.patch.dict(os.environ,{"OPENAI_API_KEY":"test","OPENAI_MODEL":"repair","OPENAI_AUDIT_MODEL":"audit"},clear=True):
            self.assertEqual("https://api.openai.com/v1",api_config().base_url)
            self.assertEqual("repair",api_config().model)
            self.assertEqual("audit",api_config(audit=True).model)
        for url in ("http://example.com/v1","https://user:pass@example.com/v1","https://example.com/v1/responses","https://example.com/v1?q=x"):
            with mock.patch.dict(os.environ,{"OPENAI_BASE_URL":url,"OPENAI_API_KEY":"test","OPENAI_MODEL":"model"},clear=True):
                with self.assertRaises(ValueError):
                    api_config()

    def test_real_git_replay_and_responses_http(self):
        requests=[]
        def response(output,n):
            return {"id":f"resp_{n}","status":"completed","output":output}
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path,self.headers.get("Authorization"),body))
                if len(requests)==1:
                    result=response([
                        {"type":"web_search_call","id":"ws_test","status":"completed","action":{"type":"search","query":"mock"}},
                        {"type":"function_call","id":"fc_test","call_id":"read1","name":"read_context","status":"completed",
                         "arguments":json.dumps({"source":"candidate","path":"ffmpeg/8.1.1.yaml","start_line":1,"end_line":300})},
                        {"type":"function_call","id":"fc_log","call_id":"read2","name":"read_context","status":"completed",
                         "arguments":json.dumps({"source":"repair_log","path":"attempt/outcome.log","start_line":1,"end_line":10})}],1)
                else:
                    result=response([{"type":"message","role":"assistant","content":[{"type":"output_text","text":json.dumps(APPROVE)}]}],2)
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())
            def log_message(self,*args): pass
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {
                    "OPENAI_BASE_URL":f"http://127.0.0.1:{server.server_port}/v1",
                    "OPENAI_API_KEY":"local-test-only","OPENAI_MODEL":"repair-model","OPENAI_AUDIT_MODEL":"audit-model"}):
                root=Path(temp)/"repo"
                root.mkdir()
                def git(*args):
                    return subprocess.check_output(["git",*args],cwd=root,text=True,encoding="utf-8").strip()
                git("init","-q")
                git("config","user.name","Test")
                git("config","user.email","test@example.invalid")
                git("config","commit.gpgsign","false")
                shutil.copytree(ROOT/"ffmpeg",root/"ffmpeg")
                shutil.copytree(ROOT/"patches",root/"patches")
                git("add",".")
                git("commit","-qm","baseline")
                base=git("rev-parse","HEAD")
                git("remote","add","origin",str(root))
                file=root/"ffmpeg/8.1.1.yaml"
                with file.open("a",encoding="utf-8") as stream:
                    stream.write("\n# audit regression fixture\n")
                git("add","ffmpeg/8.1.1.yaml")
                git("commit","-qm","test candidate")
                candidate=git("rev-parse","HEAD")
                tree=git("rev-parse","HEAD^{tree}")
                patch=subprocess.check_output(["git","format-patch","-1","--stdout","--binary"],cwd=root)
                git("reset","--hard",base)
                report=report_for(base)
                directory=Path(temp)/"repair"
                output=Path(temp)/"audit"
                write_candidate(directory,report,patch,candidate,tree)
                logs = Path(temp) / "repair-logs"
                (logs / "attempt").mkdir(parents=True)
                (logs / "attempt/outcome.log").write_text("native evidence fixture\n", encoding="utf-8")
                audit.audit(report,"8.1.1",directory,output,root=root,logs=logs)
                self.assertTrue(audit.verify_delivery(report,"8.1.1",directory,output))
                self.assertEqual(base,git("rev-parse","HEAD"))
                self.assertEqual("",git("status","--porcelain"))
                self.assertEqual(2,len(requests))
                for path,authorization,body in requests:
                    self.assertEqual("/v1/responses",path)
                    self.assertEqual("Bearer local-test-only",authorization)
                    self.assertEqual("audit-model",body["model"])
                    self.assertFalse(body["store"])
                    self.assertIn({"type":"web_search"},body["tools"])
                    self.assertEqual({"web_search","function"},{item["type"] for item in body["tools"]})
                    self.assertTrue(body["text"]["format"]["strict"])
                self.assertTrue(any("audit regression fixture" in item.get("output","")
                                    for item in requests[1][2]["input"] if item.get("type")=="function_call_output"))
                self.assertTrue(any("native evidence fixture" in item.get("output","")
                                    for item in requests[1][2]["input"] if item.get("type")=="function_call_output"))
                self.assertEqual(2,sum(item.get("type")=="function_call_output" for item in requests[1][2]["input"]))
                # An altered tree with a matching manifest digest is still refused before model invocation.
                manifest=json.loads((directory/"manifest.json").read_text(encoding="utf-8"))
                manifest["tree"]="f"*40
                (directory/"manifest.json").write_text(json.dumps(manifest),encoding="utf-8")
                with self.assertRaisesRegex(ValueError,"tree differs"):
                    audit.audit(report,"8.1.1",directory,output,root=root)
                self.assertEqual(2,len(requests))
        finally:
            server.shutdown()
            server.server_close()

    def test_review_can_continue_past_previous_turn_and_call_budgets(self):
        cfg = APIConfig("https://example.invalid/v1", "test", "model")
        ctx = mock.Mock()
        ctx.read.return_value = "{}"
        turns = [{"id": str(i), "output": [{"type": "function_call", "call_id": str(i),
                  "name": "read_context", "arguments": "{}"}]} for i in range(30)]
        verdict = dict(APPROVE, summary="Verified")
        turns.append({"id": "done", "output": [{"type": "message", "role": "assistant",
                       "content": [{"type": "output_text", "text": json.dumps(verdict)}]}]})
        with mock.patch.object(audit, "responses", side_effect=turns) as response:
            self.assertEqual((verdict, "done"), audit.review(cfg, "test", ctx))
        self.assertEqual(31, response.call_count)
        self.assertEqual(30, ctx.read.call_count)
        self.assertNotIn("max_output_tokens", response.call_args.args[1])
        self.assertEqual({}, response.call_args.kwargs)

    def test_evidence_read_error_does_not_poison_later_review(self):
        cfg = APIConfig("https://example.invalid/v1", "test", "model")
        ctx = mock.Mock()
        ctx.read.side_effect = [ValueError("missing file"), '{"text":"valid evidence"}']
        turns = [{"id": str(i), "output": [{"type": "function_call", "call_id": str(i),
                  "name": "read_context", "arguments": "{}"}]} for i in range(2)]
        turns.append({"id": "done", "output": [{"type": "message", "role": "assistant",
                       "content": [{"type": "output_text", "text": json.dumps(APPROVE)}]}]})
        with mock.patch.object(audit, "responses", side_effect=turns) as response:
            self.assertEqual((APPROVE, "done"), audit.review(cfg, "test", ctx))
        self.assertEqual(2, ctx.read.call_count)
        self.assertIn("Evidence unavailable", response.call_args.args[1]["input"][2]["output"])

    def test_refusal_or_incomplete_never_approve(self):
        cfg=APIConfig("https://example.invalid/v1","test","model")
        ctx=mock.Mock()
        for output in ([],[{"type":"message","role":"assistant","content":[{"type":"refusal","refusal":"no"}]}],
                       [{"type":"function_call","call_id":"bad","name":"powershell","arguments":"{}"}]):
            with mock.patch.object(audit,"responses",return_value={"id":"test","output":output}):
                with self.assertRaises(ValueError):
                    audit.review(cfg,"test",ctx)
        ctx.read.assert_not_called()

    def test_context_path_traversal_blocked(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            ctx=audit.Context(root,root,{},root,SHA,root)
            for path in ("../secret","/etc/passwd","ffmpeg/../../secret","C:/secret",".git/config","secret.txt"):
                with self.assertRaises(ValueError):
                    ctx.read({"source":"baseline","path":path,"start_line":1,"end_line":10})
            with self.assertRaises(ValueError):
                ctx.read({"source":"upstream","path":"configure","start_line":1,"end_line":1000})

    def test_read_repair_log_evidence_without_executing_or_reading_outside_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            logs = root / "logs"
            logs.mkdir()
            (logs / "compiler.err").write_text("first\nerror C2065\nlast\n", encoding="utf-8")
            (root / "private.log").write_text("private", encoding="utf-8")
            ctx = audit.Context(root, root, {}, root, SHA, root, logs)
            args = {"source": "repair_log", "path": "compiler.err", "start_line": 2, "end_line": 2}
            result = json.loads(ctx.read(args))
            self.assertEqual("2: error C2065", result["text"])
            self.assertEqual(3, result["next_line"])
            for path in ("../private.log", "missing.log", "secret.json"):
                with self.assertRaises(ValueError):
                    ctx.read(dict(args, path=path))


class WorkflowAudit(unittest.TestCase):
    def test_delivery_needs_successful_audit_before_token(self):
        import yaml
        jobs = yaml.safe_load((ROOT/" .github/workflows/auto-heal.yml".strip()).read_text(encoding="utf-8"))["jobs"]
        self.assertEqual({"triage","repair","audit","deliver","merge"}, set(jobs))
        self.assertEqual("triage", jobs["repair"]["needs"])
        self.assertEqual(["triage","repair"], jobs["audit"]["needs"])
        self.assertEqual("ubuntu-latest", jobs["audit"]["runs-on"])
        self.assertEqual("read", jobs["audit"]["permissions"]["contents"])
        self.assertIn("needs.audit.outputs.approved == 'true'", jobs["deliver"]["if"])
        self.assertIn("needs.audit.result == 'success'", jobs["deliver"]["if"])
        steps=jobs["deliver"]["steps"]
        gate=next(i for i,s in enumerate(steps) if s.get("id")=="gate")
        token=next(i for i,s in enumerate(steps) if s.get("id")=="bot")
        self.assertLess(gate,token)
        self.assertIn("steps.gate.outputs.approved == 'true'",steps[token]["if"])
        for name in ("repair","audit"):
            self.assertFalse(any("create-github-app-token" in s.get("uses","") for s in jobs[name]["steps"]))
        self.assertEqual("triage", jobs["merge"]["needs"])
        self.assertEqual("read", jobs["merge"]["permissions"]["pull-requests"])
        self.assertTrue(any(step.get("with", {}).get("name") == "${{ needs.repair.outputs.log_artifact }}"
                            for step in jobs["audit"]["steps"]))
        self.assertTrue(any("--logs repair-logs" in step.get("run", "") for step in jobs["audit"]["steps"]))

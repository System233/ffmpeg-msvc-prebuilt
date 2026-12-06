"""Independent audit: real Git replay, local Responses HTTP, fail-closed delivery."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from ffbuild.autoheal import audit
from ffbuild.autoheal.api import api_config, APIConfig
from ffbuild.versions import ROOT
from test_autoheal import SHA

APPROVE={"decision":"approve","summary":"Reviewed","findings":[],"limitations":[]}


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
                recipe=root/"ffmpeg/8.1.1.yaml"
                recipe.parent.mkdir(parents=True)
                recipe.write_text("# audit regression fixture\n",encoding="utf-8")
                logs=Path(temp)/"repair-logs"
                (logs/"attempt").mkdir(parents=True)
                (logs/"attempt/outcome.log").write_text("native evidence fixture\n",encoding="utf-8")
                ctx=audit.Context(root,root,{},root,SHA,root,logs)
                self.assertEqual((APPROVE,"resp_2"),audit.review(api_config(audit=True),"Test exact audit evidence",ctx))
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
        self.assertEqual({"collect","repair","audit","deliver","merge","refresh-audit","refresh"}, set(jobs))
        self.assertEqual("collect", jobs["repair"]["needs"])
        self.assertEqual(["collect","repair"], jobs["audit"]["needs"])
        self.assertEqual("ubuntu-latest", jobs["audit"]["runs-on"])
        self.assertEqual("read", yaml.safe_load((ROOT/".github/workflows/auto-heal.yml").read_text(encoding="utf-8"))["permissions"]["contents"])
        self.assertIn("needs.audit.outputs.approved == 'true'", jobs["deliver"]["if"])
        self.assertIn("needs.audit.result == 'success'", jobs["deliver"]["if"])
        steps=jobs["deliver"]["steps"]
        gate=next(i for i,s in enumerate(steps) if s.get("id")=="gate")
        token=next(i for i,s in enumerate(steps) if s.get("id")=="bot")
        self.assertLess(gate,token)
        self.assertIn("autoheal deliver --check",steps[gate]["run"])
        self.assertIn("steps.gate.outputs.approved == 'true'",steps[token]["if"])
        for name in ("repair","audit","refresh-audit"):
            self.assertFalse(any("create-github-app-token" in s.get("uses","") for s in jobs[name]["steps"]))
        self.assertEqual("refresh-audit",jobs["refresh"]["needs"])
        steps=jobs["refresh"]["steps"]
        gate=next(i for i,s in enumerate(steps) if s.get("id")=="gate")
        token=next(i for i,s in enumerate(steps) if s.get("id")=="bot")
        self.assertLess(gate,token)
        self.assertIn("--audit-sha256",steps[gate]["run"])
        self.assertFalse(any("OPENAI_API_KEY" in s.get("env",{}) for s in steps))
        self.assertIn("collect", jobs["merge"]["needs"])
        self.assertEqual("read", yaml.safe_load((ROOT/".github/workflows/auto-heal.yml").read_text(encoding="utf-8"))["permissions"]["pull-requests"])
        self.assertTrue(any(step.get("with", {}).get("artifact-ids") == "${{ needs.repair.outputs.log_artifact }}"
                            for step in jobs["audit"]["steps"]))
        self.assertTrue(any('--logs "$RUNNER_TEMP/repair-logs"' in step.get("run", "") for step in jobs["audit"]["steps"]))

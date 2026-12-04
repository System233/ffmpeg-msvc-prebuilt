"""Opt-in actual pinned Pi protocol test with a loopback Responses server."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from ffbuild.autoheal import runner


@unittest.skipUnless(os.environ.get("FFBUILD_TEST_PI_PACKAGE"), "Set FFBUILD_TEST_PI_PACKAGE to installed Pi")
class PiResponsesIntegration(unittest.TestCase):
    def test_search_tool_execution_and_resume(self):
        requests = []
        tool_name = "powershell" if os.name == "nt" else "bash"
        tool_command = 'python -m ffbuild autoheal build 8.1.1 "ffmpeg[all-gpl]:x64-windows"'
        source_url = "https://ffmpeg.org/documentation.html"

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, body, self.headers.get("Authorization")))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                n = len(requests)
                resp = {"id": f"resp_{n}", "object": "response", "created_at": 1, "status": "completed",
                        "model": "test-model", "output": [], "usage": {"input_tokens": 10, "output_tokens": 10,
                        "total_tokens": 20, "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}}
                if n == 1:
                    search = {"type": "web_search_call", "id": "ws_1", "status": "completed",
                              "action": {"type": "search", "query": "FFmpeg docs", "sources": [{"type": "url", "url": source_url}]}}
                    call = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": tool_name,
                            "arguments": json.dumps({"command": tool_command, "timeout": 30}), "status": "completed"}
                    reasoning={"type":"reasoning","id":"rs_1","summary":[
                        {"type":"summary_text","text":"Public reasoning summary fixture."}],
                        "encrypted_content":"opaque-reasoning-marker"}
                    items = [reasoning, search, call]
                else:
                    items = [{"type": "message", "id": f"msg_{n}", "role": "assistant", "status": "completed",
                              "content": [{"type": "output_text", "text": "verified response",
                                "annotations": [{"type": "url_citation", "url": source_url, "title": "FFmpeg", "start_index": 0, "end_index": 8}]}]}]
                sequence = 0

                def send(kind, **fields):
                    nonlocal sequence
                    sequence += 1
                    obj = {"type": kind, "sequence_number": sequence, **fields}
                    self.wfile.write(("event: " + kind + "\ndata: " + json.dumps(obj) + "\n\n").encode())

                send("response.created", response=dict(resp, status="in_progress"))
                for i, item in enumerate(items):
                    if item["type"] == "reasoning":
                        send("response.output_item.added", output_index=i, item=dict(item,summary=[]))
                        send("response.reasoning_summary_text.delta", output_index=i,
                             item_id=item["id"], summary_index=0,delta=item["summary"][0]["text"])
                        send("response.reasoning_summary_part.done",output_index=i,
                             item_id=item["id"],summary_index=0,part=item["summary"][0])
                    elif item["type"] == "function_call":
                        send("response.output_item.added", output_index=i, item=dict(item, arguments="", status="in_progress"))
                        send("response.function_call_arguments.delta", output_index=i, item_id=item["id"], delta=item["arguments"])
                        send("response.function_call_arguments.done", output_index=i, item_id=item["id"], arguments=item["arguments"])
                    elif item["type"] == "message":
                        send("response.output_item.added", output_index=i, item=dict(item, content=[], status="in_progress"))
                        send("response.content_part.added", output_index=i, item_id=item["id"], content_index=0,
                             part={"type": "output_text", "text": "", "annotations": []})
                        send("response.output_text.delta", output_index=i, item_id=item["id"], content_index=0, delta="verified response")
                        send("response.output_text.annotation.added", output_index=i, item_id=item["id"], content_index=0,
                             annotation_index=0, annotation=item["content"][0]["annotations"][0])
                        send("response.output_text.done", output_index=i, item_id=item["id"], content_index=0, text="verified response")
                        send("response.content_part.done", output_index=i, item_id=item["id"], content_index=0, part=item["content"][0])
                    else:
                        send("response.output_item.added", output_index=i, item=dict(item, status="in_progress"))
                    send("response.output_item.done", output_index=i, item=item)
                send("response.completed", response=dict(resp, output=items))
                self.wfile.write(b"data: [DONE]\n\n")

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "OPENAI_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                "OPENAI_API_KEY":"fixture-only-pi-auth",
                "OPENAI_MODEL": "test-model",
                "FFBUILD_PI_PACKAGE": os.environ["FFBUILD_TEST_PI_PACKAGE"],
                "OPENAI_REASONING_SUMMARY": "auto",
            }):
                old = Path.cwd()
                directory = Path(tmp) / "pi"
                os.chdir(tmp)
                try:
                    # Exercise real Pi streaming with a local fixture executable,
                    # not an actual FFmpeg build or a remote model call.
                    stub = Path(tmp) / "ffbuild"
                    stub.mkdir()
                    (stub / "__init__.py").touch()
                    (stub / "__main__.py").write_text(
                        "import os,time\nassert 'OPENAI_API_KEY' not in os.environ\nprint('fixture-stream-marker',flush=True)\n"
                        "time.sleep(0.5)\nprint('responses-native-tool-ok',flush=True)\n",
                        encoding="utf-8")
                    with runner.PiSession(directory) as session:
                        self.assertNotIn("OPENAI_API_KEY",os.environ.keys())
                        for i in range(2):
                            rc=session.prompt("test prompt "+str(i))
                            diagnostic=(directory/"progress.log").read_text(encoding="utf-8")[-5000:]
                            self.assertEqual(0,rc,diagnostic)
                    progress = (directory / "progress.log").read_text(encoding="utf-8")
                    self.assertIn("[Command] "+tool_name+": "+tool_command, progress)
                    self.assertEqual(1, progress.count("[Output] fixture-stream-marker"))
                    self.assertIn("[Output] responses-native-tool-ok", progress)
                    self.assertIn("[Summary] Public reasoning summary fixture.",progress)
                    self.assertIn("[Agent] verified response",progress)
                    trace=(directory/"agent-trace.jsonl").read_text(encoding="utf-8")
                    self.assertNotIn("opaque-reasoning-marker",trace+progress)
                    self.assertNotIn("Authorization: Bearer",trace+progress)
                    self.assertNotIn("fixture-only-pi-auth",trace+progress)
                    for file in directory.rglob("*"):
                        if file.is_file():
                            self.assertNotIn(b"fixture-only-pi-auth",file.read_bytes(),
                                             f"Credential persisted to {file.name}")
                    records=[json.loads(line) for line in trace.splitlines()]
                    self.assertEqual({1,2},{e["turn"] for e in records})
                    self.assertTrue(any(e["event"]=="tool_end" and e.get("exit_code")==0 for e in records))
                    self.assertEqual(3, len(requests))
                    for path, body, authorization in requests:
                        self.assertEqual("/v1/responses", path)
                        self.assertEqual("Bearer fixture-only-pi-auth", authorization)
                        self.assertIn({"type": "web_search"}, body["tools"])
                        self.assertFalse(body["store"])
                        self.assertEqual("auto",body["reasoning"]["summary"])
                    self.assertTrue(any("responses-native-tool-ok" in str(m) for m in requests[1][1]["input"]))
                    self.assertTrue(any("test prompt 0" in str(m) for m in requests[2][1]["input"]))
                    self.assertFalse((directory / "search-evidence.jsonl").exists())
                finally:
                    os.chdir(old)
        finally:
            server.shutdown()
            server.server_close()

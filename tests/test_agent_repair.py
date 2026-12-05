"""Pi supervisor regressions: real Git, simulated agent and native build."""
import json
import os
from pathlib import Path
from ffbuild.process import git_text
import sys
import tempfile
import unittest
from unittest import mock

from test_autoheal_native import consumer_evidence
from ffbuild.autoheal import runner, build as native

SPEC = "ffmpeg[all-gpl]:x64-windows"
CHECK = {"spec": SPEC, "jobs": [1], "reason": "reproduces failure"}
RESULT = {"spec": SPEC, "abi_hash": "a"*64, "ffmpeg_build": "passed",
          "consumer_compile_link": "passed", "binary_inspection": "passed",
          "tester_targets": {"release": 9, "debug": 9},
          "tester_modules": ["avcodec", "avdevice", "avfilter", "avformat", "avutil", "swresample", "swscale"],
          "tester_cases": {cfg: ["check-avcodec", "check-avdevice", "check-avfilter", "check-avformat", "check-avutil", "check-full", "check-full-cpp", "check-swresample", "check-swscale"] for cfg in ("release", "debug")},
          "consumer_cases": consumer_evidence(),
          "runtime": {"status": "passed", "tester_executions": 18, "cli_executions": 2},
          "external_dependency_builds": 0}


class PiConfiguration(unittest.TestCase):
    def test_pinned_entrypoint_and_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cli.js").touch()
            (root / "package.json").write_text(json.dumps({"bin": {"pi": "cli.js"}}))
            with mock.patch.dict(os.environ, {"OPENAI_BASE_URL": "https://example.invalid/v1",
                    "OPENAI_MODEL": "test", "OPENAI_API_KEY":"fixture-only",
                    "FFBUILD_PI_PACKAGE": str(root)},clear=True), mock.patch.object(runner.shutil, "which", return_value="node"):
                command = runner.configure_pi(root / "pi")
                self.assertEqual("https://example.invalid/v1",os.environ["OPENAI_BASE_URL"])
                self.assertEqual("test",os.environ["OPENAI_MODEL"])
            self.assertEqual(["node", str(root / "cli.js"),"--mode","rpc"], command[:4])
            self.assertFalse((root/"pi/models.json").exists())
            self.assertNotIn("fixture-only",json.dumps(command))

    def test_missing_config(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ,{},clear=True):
            with self.assertRaisesRegex(ValueError, "OPENAI_MODEL"):
                runner.configure_pi(Path(tmp))
            os.environ["OPENAI_MODEL"]="test"
            with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY"):
                runner.configure_pi(Path(tmp))

    def test_launch_inherits_key_without_reading_its_value(self):
        class UnreadableKey(dict):
            def __getitem__(self,name):
                if name=="OPENAI_API_KEY":
                    raise AssertionError("Python read the API key")
                return super().__getitem__(name)
        with tempfile.TemporaryDirectory() as tmp:
            env=UnreadableKey(OPENAI_API_KEY="fixture-only",GH_TOKEN="fixture-token",
                              GITHUB_OUTPUT="fixture-output",OPENAI_MODEL="test")
            proc=mock.Mock(returncode=0)
            def spawn(*args,**kwargs):
                self.assertNotIn("env",kwargs) # OS inheritance, not a copied mapping
                self.assertIn("OPENAI_API_KEY",env.keys())
                self.assertNotIn("GH_TOKEN",env.keys())
                self.assertNotIn("GITHUB_OUTPUT",env.keys())
                return proc
            with mock.patch.object(runner.os,"environ",env), \
                 mock.patch.object(runner,"configure_pi",return_value=["pi"]), \
                 mock.patch.object(runner.subprocess,"Popen",side_effect=spawn):
                with runner.PiSession(Path(tmp)):
                    self.assertNotIn("OPENAI_API_KEY",env.keys())
                    self.assertNotIn("GH_TOKEN",env.keys())
                    self.assertEqual("fixture-output",env["GITHUB_OUTPUT"])
                proc.wait.assert_called_once()

    def test_pi_startup_failure_reports_redacted_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            command = [sys.executable, "-c", "import sys; print('startup failure sk-fixturesecret1234567890', file=sys.stderr); sys.exit(7)"]
            with mock.patch.object(runner,"configure_pi",return_value=command), \
                 mock.patch.dict(os.environ,{"OPENAI_API_KEY":"fixture-only"}):
                with self.assertRaisesRegex(RuntimeError,"exited with code 7"):
                    with runner.PiSession(root) as session:
                        self.assertNotEqual(0,session.prompt("fixture prompt"))
            progress = (root / "progress.log").read_text(encoding="utf-8")
            self.assertIn("[Pi stderr] startup failure [redacted]", progress)
            self.assertNotIn("sk-fixturesecret1234567890", progress)


class Supervisor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old = Path.cwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.tmp.name)
        git_text(None,"init", "-q")
        git_text(None,"config", "user.name", "Test")
        git_text(None,"config", "user.email", "test@example.invalid")
        git_text(None,"config", "commit.gpgsign", "false")
        self.target = Path("ffmpeg/8.1.1.yaml")
        self.target.parent.mkdir()
        self.target.write_text("extends: base\nsource:\n  method: git\n  repo: ffmpeg/ffmpeg\n  ref: n8.1.1\n  sha512: '"+ "a"*128 +"'\n",encoding="utf-8")
        Path("ffmpeg/base.yaml").write_text("{}\n")
        Path("ffmpeg/8.1.yaml").write_text("extends: base\n")
        Path("patches").mkdir()
        Path("patches/fixture").write_text("fixture")
        prompt = Path("scripts/ffbuild/autoheal/prompts/repair.md")
        prompt.parent.mkdir(parents=True)
        prompt.write_text("repair")
        git_text(None,"add", ".")
        git_text(None,"commit", "-qm", "baseline")
        self.base = git_text(None,"rev-parse", "HEAD")
        self.data = {"base_sha": self.base, "targets":{"8.1.1":{"base_sha":self.base,"target_yaml":"8.1.1","allow_new":False,
                     "diagnostics":[{"job_id":1,"build_plan":{"triplet":"x64-windows","license":"gpl","linkage":"shared"}}]}}}
        self.runtime = tempfile.TemporaryDirectory()
        self.addCleanup(self.runtime.cleanup)
        self.directory = Path(self.runtime.name)
        self.session=mock.Mock()
        for obj, name, value in [(native, "context", self.data), (native, "runtime_dir", self.directory)]:
            patch = mock.patch.object(obj, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        for name,kwargs in (
                ("prepare_port",{"return_value":Path("fixture-port")}),
                ("job_for",{"return_value":{"yaml":"8.1.1","package":"ffmpeg[all-gpl]","triplet":"x64-windows"}}),
                ("feedback_identity",{"side_effect":lambda job,port: self.target.read_text()})):
            item = mock.patch.object(native,name,**kwargs)
            item.start()
            self.addCleanup(item.stop)
    def candidate(self, *args, **kwargs):
        self.target.write_text(git_text(None,"show",self.base+":ffmpeg/8.1.1.yaml")+"\n# fixed\n")
        Path("fix_report.md").write_text("Observed compile error; restore macro; local build passed.\n")
        git_text(None,"add", str(self.target))
        if git_text(None,"diff","--cached","--name-only"):
            git_text(None,"commit","-qm","fix(8.1.1): correct test declaration")
        self.result_path = native.target_dir("8.1.1", SPEC)/"last-result.json"
        self.result_path.parent.mkdir(parents=True, exist_ok=True)
        self.result_path.write_text(json.dumps(dict(RESULT, yaml="8.1.1", tree=git_text(None,"write-tree"), recipe_identity=self.target.read_text())))
        return 0

    def test_agent_local_feedback_does_not_trigger_a_second_build(self):
        with mock.patch.object(self.session, "prompt", side_effect=self.candidate), \
             mock.patch.object(native, "candidate_tree", side_effect=lambda data:git_text(None,"write-tree")), \
             mock.patch.object(native, "build") as worker:
            self.assertEqual(0, runner.supervise(self.session))
        worker.assert_not_called()
        self.assertNotEqual(self.base, git_text(None,"rev-parse", "HEAD"))
        self.assertFalse(Path("validation-plan.json").exists())

    def test_missing_local_feedback_resumes_and_is_bounded(self):
        def incomplete(*args, **kwargs):
            self.candidate()
            self.result_path.unlink()
            return 0
        with mock.patch.object(self.session, "prompt", side_effect=incomplete) as pi, mock.patch.object(native, "build") as worker:
            self.assertEqual(6, runner.supervise(self.session))
        self.assertEqual(3, pi.call_count)
        worker.assert_not_called()
        self.assertNotEqual(self.base, git_text(None,"rev-parse", "HEAD"))

    def test_changed_candidate_cannot_claim_old_local_feedback(self):
        def changed(*args, **kwargs):
            self.candidate()
            self.target.write_text("different\n")
            git_text(None,"add", str(self.target))
            return 0
        with mock.patch.object(self.session, "prompt", side_effect=changed), mock.patch.object(native,"candidate_tree",side_effect=lambda data:git_text(None,"write-tree")):
            self.assertEqual(6, runner.supervise(self.session))

    def test_decline_no_build_or_commit(self):
        Path("fix_report.md").write_text("Decision: no_safe_fix\nRoot cause: unknown\n")
        with mock.patch.object(self.session, "prompt", return_value=0), mock.patch.object(native, "build") as worker:
            self.assertEqual(3, runner.supervise(self.session))
        worker.assert_not_called()
        self.assertEqual(self.base, git_text(None,"rev-parse", "HEAD"))

    def test_progressing_agent_is_not_limited_to_three_turns(self):
        turns = []
        def progress(*args,**kwargs):
            turns.append(len(turns)+1)
            if len(turns) < 5:
                self.target.write_text(git_text(None,"show",self.base+":ffmpeg/8.1.1.yaml")+"\n# attempt "+str(len(turns))+"\n")
                git_text(None,"add",str(self.target))
                return 0
            return self.candidate()
        with mock.patch.object(self.session,"prompt",side_effect=progress):
            self.assertEqual(0,runner.supervise(self.session))
        self.assertEqual(5,len(turns))

    def test_agent_failure_is_bounded(self):
        with mock.patch.object(self.session, "prompt", return_value=1) as pi:
            self.assertEqual(6, runner.supervise(self.session))
        self.assertEqual(3, pi.call_count)

class OperatorTrace(unittest.TestCase):
    def test_shell_commands_results_public_summary_and_resume(self):
        from ffbuild.autoheal.trace import Trace
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            output=io.StringIO()
            with contextlib.redirect_stdout(output), Trace(root,resume=False) as trace:
                trace.consume({"type":"agent_start"})
                trace.consume({"type":"message_update","assistantMessageEvent":{
                    "type":"thinking_delta","delta":"private-stream-marker"}})
                trace.consume({"type":"message_end","message":{"role":"assistant","stopReason":"toolUse",
                    "content":[{"type":"thinking","thinking":"private-thought-marker",
                        "thinkingSignature":json.dumps({"type":"reasoning","summary":[
                            {"type":"summary_text","text":"Compare the failing patch with upstream."}],
                            "content":[{"text":"private-provider-marker"}],
                            "encrypted_content":"encrypted-marker"})},
                        {"type":"text","text":"Inspect compiler output before editing."}]}})
                trace.consume({"type":"tool_execution_start","toolCallId":"1","toolName":"powershell",
                    "args":{"command":"git diff -- ffmpeg/8.1.1.yaml; Write-Output sk-fixturesecret1234567890","timeout":60}})
                trace.consume({"type":"tool_execution_update","toolCallId":"1",
                    "partialResult":{"content":[{"type":"text","text":"first diagnostic\nsk-fixturesec"}]}})
                trace.consume({"type":"tool_execution_update","toolCallId":"1",
                    "partialResult":{"content":[{"type":"text","text":"first diagnostic\nsk-fixturesecret1234567890\n::warning::untrusted\n"}]}})
                trace.consume({"type":"tool_execution_end","toolCallId":"1","isError":True,
                    "result":{"content":[{"type":"text","text":"first diagnostic\nsk-fixturesecret1234567890\n::warning::untrusted\nerror C2065"}],
                    "structuredContent":{"output":"full output ghp_fixturegithubtoken1234567890","exit_code":2,"truncated":False}}})
                trace.consume({"type":"tool_execution_start","toolCallId":"2","toolName":"write",
                    "args":{"path":"patches/8.x/fix.patch","content":"file-body-not-for-console"}})
                trace.consume({"type":"tool_execution_end","toolCallId":"2","result":{"content":[]}})
            with contextlib.redirect_stdout(output), Trace(root,resume=True) as trace:
                trace.consume({"type":"message_end","message":{"role":"assistant","stopReason":"stop",
                    "content":[{"type":"text","text":"Repair completed."},
                        {"type":"thinking","thinking":"unverified-thinking-marker",
                         "thinkingSignature":json.dumps({"type":"reasoning","content":[{"text":"unverified-thinking-marker"}]})}]}})
            progress=(root/"progress.log").read_text(encoding="utf-8")
            raw=(root/"agent-trace.jsonl").read_text(encoding="utf-8")
            self.assertEqual(progress,output.getvalue())
            self.assertIn("[Command] powershell: git diff -- ffmpeg/8.1.1.yaml",progress)
            self.assertIn("[Summary] Compare the failing patch with upstream.",progress)
            self.assertIn("[Agent] Inspect compiler output before editing.",progress)
            self.assertIn("[Tool] write: patches/8.x/fix.patch",progress)
            self.assertIn("exit 2",progress)
            self.assertIn(": :warning: :untrusted",progress)
            self.assertEqual(1,progress.count("[Output] first diagnostic"))
            self.assertIn("Repair completed.",progress)
            for forbidden in ("sk-fixturesecret1234567890","sk-fixturesec","ghp_fixturegithubtoken1234567890","private-stream-marker",
                    "private-thought-marker","private-provider-marker","encrypted-marker",
                    "unverified-thinking-marker","file-body-not-for-console"):
                self.assertNotIn(forbidden,progress+raw)
            events=[json.loads(line) for line in raw.splitlines()]
            self.assertEqual({1,2},{item["turn"] for item in events})
            start=next(e for e in events if e["event"]=="tool_start")
            self.assertEqual(60,start["timeout_seconds"])
            self.assertEqual("1",start["call_id"])
            result=next(e for e in events if e["event"]=="tool_result")
            self.assertEqual("full output [redacted]",result["text"])
            end=next(e for e in events if e["event"]=="tool_end")
            self.assertTrue(end["is_error"])
            self.assertEqual(2,end["exit_code"])
            self.assertFalse(end["truncated"])
            self.assertIn("elapsed_seconds",end)

    def test_sensitive_output_is_redacted_before_console(self):
        from ffbuild.autoheal.trace import redact as scrub
        value=scrub('{"apiKey":"another-secret"}\nAuthorization: Bearer abc123\n'
                    'https://user:password@example.com\nsk-fixturecredential1234567890\n'
                    '-----BEGIN PRIVATE KEY-----\nprivate-body\n-----END PRIVATE KEY-----')
        for token in ("another-secret","abc123","user:password","sk-fixturecredential1234567890","private-body"):
            self.assertNotIn(token,value)

    def test_workflow_archives_trace_but_not_raw_pi_session(self):
        import yaml
        from ffbuild.versions import ROOT
        jobs=yaml.safe_load((ROOT/".github/workflows/auto-heal.yml").read_text(encoding="utf-8"))["jobs"]
        upload=next(step for step in jobs["repair"]["steps"]
                    if "autoheal-repair-logs-" in step.get("with",{}).get("name",""))
        self.assertEqual("always()",upload["if"])
        self.assertIn("/pi/agent-trace.jsonl",upload["with"]["path"])
        self.assertIn("/pi/progress.log",upload["with"]["path"])
        self.assertNotIn("/pi/sessions",upload["with"]["path"])
        self.assertIn("secrets.OPENAI_API_KEY",json.dumps(jobs["repair"]))
        self.assertIn("vars.OPENAI_BASE_URL",json.dumps(jobs["repair"]))
        self.assertNotIn("OPENAI_REPAIR_BASE_URL",json.dumps(jobs["repair"]))
        self.assertNotIn("last-events",upload["with"]["path"])

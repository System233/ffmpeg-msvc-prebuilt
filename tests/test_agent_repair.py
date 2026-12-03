"""Pi supervisor regressions: real Git, simulated agent and native build."""
import json
import os
from pathlib import Path
import subprocess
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
                    "OPENAI_API_KEY": "secret", "OPENAI_MODEL": "test", "GH_TOKEN": "github",
                    "FFBUILD_PI_PACKAGE": str(root)}), mock.patch.object(runner.shutil, "which", return_value="node"):
                command, env = runner.configure_pi(root / "pi")
            self.assertEqual(["node", str(root / "cli.js")], command)
            self.assertNotIn("GH_TOKEN", env)
            provider = json.loads((root / "pi/models.json").read_text())["providers"]["autoheal"]
            self.assertEqual("$OPENAI_API_KEY", provider["apiKey"])
            self.assertEqual("openai-responses", provider["api"])
            self.assertEqual("test", provider["models"][0]["id"])

    def test_missing_config(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY"):
                runner.configure_pi(Path(tmp))

    def test_pi_startup_failure_reports_redacted_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ, PI_CODING_AGENT_DIR=str(root), OPENAI_API_KEY="fixture-secret", OPENAI_MODEL="test")
            command = [sys.executable, "-c", "import sys; print('startup failure fixture-secret', file=sys.stderr); sys.exit(7)"]
            self.assertEqual(7, runner.run_pi(command, env, "fixture prompt", resume=False))
            progress = (root / "progress.log").read_text(encoding="utf-8")
            self.assertIn("[Pi stderr] startup failure [redacted]", progress)
            self.assertNotIn("fixture-secret", progress)


class Supervisor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old = Path.cwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.tmp.name)
        runner.git("init", "-q")
        runner.git("config", "user.name", "Test")
        runner.git("config", "user.email", "test@example.invalid")
        runner.git("config", "commit.gpgsign", "false")
        self.target = Path("ffmpeg/8.1.1.yaml")
        self.target.parent.mkdir()
        self.target.write_text("original\n")
        prompt = Path("scripts/ffbuild/autoheal/prompts/repair.md")
        prompt.parent.mkdir(parents=True)
        prompt.write_text("repair")
        runner.git("add", ".")
        runner.git("commit", "-qm", "baseline")
        self.base = runner.git("rev-parse", "HEAD")
        self.data = {"base_sha": self.base, "target_yaml": "8.1.1",
                     "diagnostics": [{"job_id": 1, "build_plan":
                         {"triplet": "x64-windows", "license": "gpl", "linkage": "shared"}}]}
        self.directory = Path.cwd() / "runtime"
        for obj, name, value in [(native, "context", self.data), (native, "runtime_dir", self.directory),
                                 (runner, "configure_pi", (["pi"], {}))]:
            patch = mock.patch.object(obj, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(runner, "check_worktree", side_effect=self.scope)
        patch.start()
        self.addCleanup(patch.stop)

    def scope(self, *args, **kwargs):
        changed = runner.git("diff", "--name-only", self.base)
        if not changed:
            if kwargs.get("allow_empty"):
                return []
            raise ValueError("no candidate")
        if changed != self.target.as_posix():
            raise ValueError("out of scope")
        return [changed]

    def candidate(self, *args, **kwargs):
        self.target.write_text("fixed\n")
        Path("fix_report.md").write_text("Observed compile error; restore macro; local build passed.\n")
        runner.git("add", str(self.target))
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / "last-result.json").write_text(json.dumps(dict(RESULT, tree=runner.git("write-tree"))))
        return 0

    def test_agent_local_feedback_does_not_trigger_a_second_build(self):
        with mock.patch.object(runner, "run_pi", side_effect=self.candidate), \
             mock.patch.object(native, "candidate_tree", side_effect=lambda data:runner.git("write-tree")), \
             mock.patch.object(native, "build") as worker:
            self.assertEqual(0, runner.supervise())
        worker.assert_not_called()
        self.assertEqual(self.base, runner.git("rev-parse", "HEAD"))
        self.assertFalse(Path("validation-plan.json").exists())

    def test_missing_local_feedback_resumes_and_is_bounded(self):
        def incomplete(*args, **kwargs):
            self.candidate()
            (self.directory / "last-result.json").unlink()
            return 0
        with mock.patch.object(runner, "run_pi", side_effect=incomplete) as pi, mock.patch.object(native, "build") as worker:
            self.assertEqual(6, runner.supervise())
        self.assertEqual(3, pi.call_count)
        worker.assert_not_called()
        self.assertEqual(self.base, runner.git("rev-parse", "HEAD"))

    def test_changed_candidate_cannot_claim_old_local_feedback(self):
        def changed(*args, **kwargs):
            self.candidate()
            self.target.write_text("different\n")
            runner.git("add", str(self.target))
            return 0
        with mock.patch.object(runner, "run_pi", side_effect=changed), mock.patch.object(native,"candidate_tree",side_effect=lambda data:runner.git("write-tree")):
            self.assertEqual(6, runner.supervise())

    def test_decline_no_build_or_commit(self):
        Path("fix_report.md").write_text("Decision: no_safe_fix\nRoot cause: unknown\n")
        with mock.patch.object(runner, "run_pi", return_value=0), mock.patch.object(native, "build") as worker:
            self.assertEqual(3, runner.supervise())
        worker.assert_not_called()
        self.assertEqual(self.base, runner.git("rev-parse", "HEAD"))

    def test_agent_failure_is_bounded(self):
        with mock.patch.object(runner, "run_pi", return_value=1) as pi:
            self.assertEqual(6, runner.supervise())
        self.assertEqual(3, pi.call_count)

    def test_public_progress_excludes_raw_payloads_and_streams_build(self):
        event = {"type":"tool_execution_start","toolName":"powershell","toolCallId":"1",
                 "args":{"command":'python -m ffbuild autoheal build "ffmpeg[all-gpl]:x64-windows"'}}
        self.assertEqual("[Agent] build ffmpeg[all-gpl]:x64-windows", runner.public_progress(event))
        active = {}
        runner.build_progress(event, active)
        update = {"type":"tool_execution_update","toolCallId":"1",
                  "partialResult":{"content":[{"type":"text","text":"Building ffmpeg\nerror C2065"}]}}
        self.assertIn("[Build] error C2065", runner.build_progress(update, active))
        self.assertEqual("", runner.build_progress(update, active))
        update["partialResult"]["content"][0]["text"] += "\nnew diagnostic"
        self.assertEqual("[Build] new diagnostic", runner.build_progress(update, active))
        event["args"]["command"] = "Get-ChildItem Env:; echo secret"
        self.assertEqual("[Agent] powershell", runner.public_progress(event))

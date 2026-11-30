"""Independent consumer toolchain and native build scheduling regressions."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from ffbuild.sdk_validation import (
    _assert_windows_sdk, _consumer_platform, _consumer_binaries, _run,
    _runner_temporary_directory, _remove_tree,
)


class ConsumerPlatformTests(unittest.TestCase):
    def test_explicit_sdk_version_only_on_arm_visual_studio(self):
        generator = "Visual Studio 17 2022"
        with patch.dict(os.environ, {"ARM_WINDOWS_SDK": "10.0.22621.0"}):
            self.assertEqual((["-A", "ARM,version=10.0.22621.0"], "10.0.22621.0"),
                             _consumer_platform(generator, "arm-windows"))
            for triplet, platform in (("arm64-windows", "ARM64"),
                                      ("x64-windows", "x64"), ("x86-windows", "Win32")):
                self.assertEqual((["-A", platform], None), _consumer_platform(generator, triplet))
            self.assertEqual(([], None), _consumer_platform("Ninja Multi-Config", "x64-windows"))

    def test_actual_vcxproj_sdk_is_required_for_every_target(self):
        expected = "10.0.22621.0"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def project(name, values):
                path = root / (name + ".vcxproj")
                path.write_text('<Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003">'
                                '<PropertyGroup>' + "".join(
                                    f"<WindowsTargetPlatformVersion>{v}</WindowsTargetPlatformVersion>"
                                    for v in values) + '</PropertyGroup></Project>', encoding="utf8")
                return path
            targets = {"check-full", "check-full-cpp"}
            project("check-full", [expected])
            other = project("check-full-cpp", [expected])
            _assert_windows_sdk(root, expected, targets)
            for values in ([], ["10.0.26100.0"], [expected, "10.0.26100.0"]):
                project("check-full-cpp", values)
                with self.assertRaisesRegex(ValueError, "Unexpected Windows SDK"):
                    _assert_windows_sdk(root, expected, targets)
            other.unlink()
            with self.assertRaises(FileNotFoundError):
                _assert_windows_sdk(root, expected, targets)


class RunnerTemporaryDirectoryTests(unittest.TestCase):
    def test_scratch_directory_uses_runner_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner_temp = Path(tmp) / "runner temp"
            runner_temp.mkdir()
            with patch.dict(os.environ, {"RUNNER_TEMP": str(runner_temp)}):
                with _runner_temporary_directory("sdk-test-") as scratch:
                    self.assertEqual(runner_temp.resolve(), scratch.parent.resolve())
                    self.assertTrue(scratch.is_dir())
                self.assertFalse(scratch.exists())

    def test_cleanup_failure_warns_and_does_not_raise(self):
        target = Path("locked-sdk-scratch")
        output = io.StringIO()
        with patch("ffbuild.sdk_validation.shutil.rmtree",
                   side_effect=PermissionError("sharing violation")):
            with redirect_stderr(output):
                _remove_tree(target)
        self.assertIn("WARNING:", output.getvalue())
        self.assertIn(str(target), output.getvalue())
        self.assertIn("sharing violation", output.getvalue())

    def test_missing_directory_is_not_a_cleanup_warning(self):
        output = io.StringIO()
        with patch("ffbuild.sdk_validation.shutil.rmtree",
                   side_effect=FileNotFoundError()):
            with redirect_stderr(output):
                _remove_tree(Path("already-gone"))
        self.assertEqual("", output.getvalue())

    def test_runner_temp_cleanup_failure_warns_and_does_not_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            with patch.dict(os.environ, {"RUNNER_TEMP": tmp}):
                with patch("ffbuild.sdk_validation.shutil.rmtree",
                           side_effect=PermissionError("sharing violation")):
                    with redirect_stderr(output):
                        with _runner_temporary_directory("sdk-locked-") as scratch:
                            self.assertTrue(scratch.is_dir())
            self.assertIn("WARNING:", output.getvalue())
            self.assertIn("sdk-locked-", output.getvalue())


class ConsumerBuildTests(unittest.TestCase):
    def test_native_batch_has_no_worker_cap_and_validates_every_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            targets = {"check-full", "check-avcodec"}
            for cfg in ("Release", "Debug"):
                output = root / cfg
                output.mkdir()
                (output / "check-stale.exe").touch()

                def build(args, **kwargs):
                    self.assertEqual(["cmake", "--build", root, "--config", cfg,
                                      "--clean-first", "--parallel"], args)
                    self.assertFalse(output.exists())
                    for target in targets:
                        path = output / target
                        path.mkdir(parents=True)
                        (path / (target + ".exe")).write_bytes(b"probe")
                        (path / (target + ".pdb")).write_bytes(b"symbols")

                seen = set()
                with patch("ffbuild.sdk_validation._run", side_effect=build) as run:
                    for exe in _consumer_binaries(root, cfg, targets, env={}):
                        self.assertEqual(b"probe", exe.read_bytes())
                        self.assertTrue(exe.with_suffix(".pdb").is_file())
                        seen.add(exe.stem)
                    run.assert_called_once()
                self.assertEqual(targets, seen)
                self.assertFalse(output.exists())

    def test_locked_consumer_output_warns_but_does_not_fail_sdk_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            targets = {"check-full"}

            def build(args, **kwargs):
                output = root / "Release" / "check-full"
                output.mkdir(parents=True)
                (output / "check-full.exe").write_bytes(b"probe")

            output = io.StringIO()
            with patch("ffbuild.sdk_validation._run", side_effect=build):
                with patch("ffbuild.sdk_validation.shutil.rmtree",
                           side_effect=PermissionError("sharing violation")):
                    with redirect_stderr(output):
                        binaries = list(_consumer_binaries(root, "Release", targets, env={}))
            self.assertEqual(["check-full.exe"], [path.name for path in binaries])
            self.assertIn("WARNING:", output.getvalue())
            self.assertIn("sharing violation", output.getvalue())

    def test_missing_executable_is_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("ffbuild.sdk_validation._run"):
                with self.assertRaisesRegex(ValueError, "Incomplete"):
                    list(_consumer_binaries(Path(tmp), "Release", {"check-full"}, env={}))

    def test_native_command_does_not_set_execution_deadline(self):
        from subprocess import CompletedProcess
        args = ["cmake", "--build", "build", "--parallel"]
        with patch("ffbuild.sdk_validation.run_bounded",
                   return_value=CompletedProcess(args, 0, "done", "")) as run:
            self.assertEqual("done", _run(args))
        run.assert_called_once_with(args, cwd=None, env=None)

    def test_actual_command_failure_remains_fatal(self):
        from subprocess import CompletedProcess
        args = ["cmake", "--build", "build"]
        with patch("ffbuild.sdk_validation.run_bounded",
                   return_value=CompletedProcess(args, 1, "link progress", "link failure")):
            with self.assertRaisesRegex(RuntimeError, "link failure"):
                _run(args)


if __name__ == "__main__":
    unittest.main()

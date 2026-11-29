"""Independent consumer toolchain and native build scheduling regressions."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ffbuild.sdk_validation import (
    _assert_windows_sdk, _consumer_platform, _consumer_binaries, _run,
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


class ConsumerBuildTests(unittest.TestCase):
    def test_static_each_target_built_and_released_before_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = []
            seen = []
            targets = {"check-full", "check-avcodec"}
            for cfg in ("Release", "Debug"):
                output = root / cfg
                output.mkdir()
                (output / "check-stale.exe").touch()
                def build(args, **kwargs):
                    self.assertEqual(["cmake", "--build", root, "--config", cfg], args[:5])
                    self.assertNotIn("--clean-first", args)
                    self.assertFalse(list(output.rglob("check-*.exe")))
                    target = args[args.index("--target") + 1]
                    path = output / target
                    path.mkdir(parents=True)
                    (path / (target + ".exe")).write_bytes(b"probe")
                    (path / (target + ".pdb")).write_bytes(b"symbols")
                    calls.append((cfg, target))
                with patch("ffbuild.sdk_validation._run", side_effect=build):
                    for exe in _consumer_binaries(root, cfg, targets, linkage="static", env={}):
                        self.assertEqual(b"probe", exe.read_bytes())
                        self.assertTrue(exe.with_suffix(".pdb").is_file())
                        seen.append((cfg, exe.stem))
                self.assertFalse(output.exists())
            self.assertEqual([(cfg, target) for cfg in ("Release", "Debug") for target in sorted(targets)], calls)
            self.assertEqual(calls, seen)

    def test_static_missing_or_wrong_executable_is_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch("ffbuild.sdk_validation._run"):
                with self.assertRaisesRegex(ValueError, "Incomplete static consumer"):
                    list(_consumer_binaries(root, "Release", {"check-full"}, linkage="static", env={}))

    def test_shared_retains_clean_batch_build_and_exact_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            targets = {"check-full", "check-avcodec"}
            def build(args, **kwargs):
                self.assertIn("--clean-first", args)
                self.assertNotIn("--target", args)
                for target in targets:
                    path = root / "Release" / target
                    path.mkdir(parents=True)
                    (path / (target + ".exe")).touch()
            with patch("ffbuild.sdk_validation._run", side_effect=build) as run:
                self.assertEqual(targets, {p.stem for p in _consumer_binaries(
                    root, "Release", targets, linkage="shared", env={})})
            run.assert_called_once()
            self.assertFalse((root / "Release").exists())

    def test_timeout_keeps_diagnostics_and_remains_fatal(self):
        args = ["cmake", "--build", "build"]
        with patch("ffbuild.sdk_validation.run_bounded", side_effect=subprocess.TimeoutExpired(
                args, 240, output="link progress", stderr="link failure")) as run:
            with self.assertRaisesRegex(RuntimeError, "link failure"):
                _run(args)
        self.assertEqual(240, run.call_args.kwargs["timeout"])


if __name__ == "__main__":
    unittest.main()

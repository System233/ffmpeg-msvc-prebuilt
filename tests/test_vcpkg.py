"""Exercise the native vcpkg wrapper without compiling dependencies."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import vcpkg


class LocalBuild(unittest.TestCase):
    def test_native_arguments_and_version_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "vcpkg.exe"
            config = {"VCPKG_FORCE_DOWNLOADED_BINARIES": "1",
                      "VCPKG_INSTALL_OPTIONS": "--x-abi-tools-use-exact-versions --dry-run"}
            with patch.object(vcpkg, "ROOT", root), \
                 patch.object(vcpkg, "settings", return_value=config), \
                 patch.object(vcpkg, "executable", return_value=binary), \
                 patch.object(vcpkg, "generate", return_value=root / "port") as generate, \
                 patch.dict(os.environ, {"VCPKG_OVERLAY_PORTS": "user-ports",
                                         "VCPKG_OVERLAY_TRIPLETS": "user-triplets",
                                         "VCPKG_DEFAULT_TRIPLET": "x86-windows",
                                         "VCPKG_BINARY_SOURCES": "clear"}), \
                 patch.object(vcpkg.subprocess, "run", return_value=subprocess.CompletedProcess([], 7)) as run:
                for version, args in [
                    ("8.1.3", ["install", "ffmpeg[static,all-lgpl]:arm64-windows", "--dry-run"]),
                    ("8.1.3", ["install", "ffmpeg[all-gpl]", "--triplet", "x64-windows",
                               r"--downloads-root=C:\build cache\downloads"]),
                    ("4.4.8", ["install", "--x-feature=custom", "--dry-run"]),
                    ("4.4.8", ["list"]),
                ]:
                    self.assertEqual(vcpkg.main([version, *args]), 7)
                    generate.assert_called_with(version, pin=None)
                    self.assertEqual(run.call_args.args[0], [
                        str(binary), *args, f"--x-install-root={root / '_work/installed' / version}",
                        "--x-abi-tools-use-exact-versions",
                    ])
                    env = run.call_args.kwargs["env"]
                    self.assertEqual(env["VCPKG_OVERLAY_PORTS"], os.pathsep.join(
                        [str(root / "port"), str(root / "ports"), "user-ports"]))
                    self.assertEqual(env["VCPKG_OVERLAY_TRIPLETS"], os.pathsep.join(
                        [str(root / "triplets"), "user-triplets"]))
                    self.assertEqual(env["VCPKG_ROOT"], str(root))
                    self.assertEqual(env["VCPKG_FORCE_DOWNLOADED_BINARIES"], "1")
                    self.assertEqual(env["VCPKG_DEFAULT_TRIPLET"], "x86-windows")
                    self.assertEqual(env["VCPKG_BINARY_SOURCES"], "clear")
                    self.assertNotIn("cwd", run.call_args.kwargs)

    def test_master_uses_same_install_tree(self):
        pin = {"version": "9.2-dev-1", "ref": "a" * 40, "sha512": "b" * 128}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(vcpkg, "ROOT", root), \
                 patch.object(vcpkg, "executable", return_value=root / "vcpkg.exe"), \
                 patch.object(vcpkg, "generate", return_value=root / "port") as generate, \
                 patch.object(vcpkg, "upstream_master", return_value=pin) as upstream, \
                 patch.object(vcpkg.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
                self.assertEqual(vcpkg.main(["master", "install", "ffmpeg[all-gpl]"]), 0)
                generate.assert_called_once_with("master", pin=pin)
                upstream.assert_called_once()
                self.assertIn(f"--x-install-root={root / '_work/installed/master'}", run.call_args.args[0])

    def test_invalid_wrapper_arguments(self):
        with patch.object(vcpkg, "executable") as executable:
            for args in ([], ["8.1.3"], ["help"], ["help", "install"], ["../invalid", "install"]):
                self.assertEqual(vcpkg.main(args), 2)
            executable.assert_not_called()

    def test_wrapper_help_needs_no_vcpkg(self):
        with patch.object(vcpkg, "executable") as executable, \
             patch.object(vcpkg, "generate") as generate, \
             patch.object(vcpkg, "upstream_master") as upstream:
            for arg in ("--help", "-h"):
                self.assertEqual(vcpkg.main([arg]), 0)
            executable.assert_not_called()
            generate.assert_not_called()
            upstream.assert_not_called()

    def test_native_help_and_version_need_no_port(self):
        with patch.object(vcpkg, "executable", return_value=Path("vcpkg.exe")), \
             patch.object(vcpkg, "generate") as generate, \
             patch.object(vcpkg, "upstream_master") as upstream, \
             patch.dict(os.environ, {"VCPKG_INSTALL_OPTIONS": "--dry-run"}), \
             patch.object(vcpkg.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            for version in ("8.1.3", "master"):
                for args in (["help"], ["--help"], ["help", "install"], ["version"], ["--version"]):
                    self.assertEqual(vcpkg.main([version, *args]), 0)
                    self.assertEqual(run.call_args.args[0], [
                        "vcpkg.exe", *args, f"--x-install-root={vcpkg.ROOT / '_work/installed' / version}",
                        "--x-abi-tools-use-exact-versions",
                    ])
            generate.assert_not_called()
            upstream.assert_not_called()

    def test_explicit_vcpkg_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "vcpkg.exe"
            binary.touch()
            with patch.dict(os.environ, {"VCPKG_ROOT": tmp}):
                self.assertEqual(vcpkg.executable({}), binary.resolve())

    def test_pinned_bootstrap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "_work/vcpkg-test-tag"
            with patch.dict(os.environ, {}, clear=True), \
                 patch.object(vcpkg, "ROOT", root), \
                 patch.object(vcpkg.shutil, "which", return_value=None), \
                 patch.object(vcpkg.subprocess, "run") as run:
                self.assertEqual(vcpkg.executable({"VCPKG_TAG": "test-tag"}), checkout / "vcpkg.exe")
                self.assertEqual(run.call_args_list, [
                    call(["git", "clone", "--branch", "test-tag", "--depth", "1",
                          "https://github.com/microsoft/vcpkg.git", str(checkout)], check=True),
                    call(["cmd.exe", "/c", "bootstrap-vcpkg.bat"], cwd=checkout, check=True),
                ])


if __name__ == "__main__":
    unittest.main()

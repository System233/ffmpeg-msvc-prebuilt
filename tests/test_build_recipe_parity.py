"""Byte-level build recipe parity against the original ffport CMake engine.

This checks *every* source-backed FFmpeg version and every source patch
without starting vcpkg, compiling dependencies or altering the main workspace.
"""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path

from ffbuild.port import generate_port
from ffbuild.spec import read_spec, resolve_features
from ffbuild.versions import ROOT, versions, has_source


BUILDER_FILES = (
    "ffmpeg-portfile.cmake",
    "build.sh.in",
    "FindFFmpeg.cmake.in",
    "vcpkg-cmake-wrapper.cmake",
    "package-config.cmake",
)


class OriginalBuildRecipeParityTests(unittest.TestCase):
    def test_all_versions_preserve_original_builder_patches_and_features(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            source_versions = [version for version in versions() if has_source(version)]
            self.assertTrue(source_versions)
            for version in source_versions:
                spec, _ = read_spec(version)
                source = spec["source"]
                with self.subTest(version=version):
                    port = generate_port(version, destination=output)
                    generated = (port / "portfile.cmake").read_text(encoding="utf-8")
                    manifest = json.loads((port / "vcpkg.json").read_text(encoding="utf-8"))
                    self.assertEqual("ffmpeg", manifest["name"])
                    self.assertEqual("ffmpeg-" + version.replace(".", "-"), port.name)
                    self.assertNotIn("port-version", manifest)
                    self.assertEqual(set(resolve_features(spec, version).definitions),
                                     set(manifest["features"]))
                    self.assertIn("builder/ffmpeg-portfile.cmake", generated)
                    self.assertIn(f'set(FFMPEG_VERSION "{version}")', generated)
                    self.assertIn(f'set(FFMPEG_SHA512 "{source["sha512"]}")', generated)
                    self.assertNotIn("FFBUILD_ACTIVE_FLAGS", generated)
                    self.assertTrue((port / "constraints.cmake").is_file())
                    self.assertFalse((port / "policy.cmake").exists())

                    # Compare each shipped builder and usage asset byte-for-byte.
                    for asset in BUILDER_FILES:
                        self.assertEqual(
                            hashlib.sha256((ROOT / "scripts" / "cmake" / asset).read_bytes()).digest(),
                            hashlib.sha256((port / "builder" / asset).read_bytes()).digest(),
                            asset)
                    self.assertEqual((ROOT / "scripts/cmake/usage.in").read_bytes(),
                                     (port / "usage").read_bytes())

                    # Match original patch content and order exactly. The numbered
                    # prefix only ensures collision-free filenames per version.
                    found = re.findall(r"\{CMAKE_CURRENT_LIST_DIR\}/(patches/[^\"\\\s]+)",
                                       generated)
                    expected_files = {
                        "vcpkg.json","portfile.cmake","features.cmake","constraints.cmake","usage",
                        *("builder/"+asset for asset in BUILDER_FILES),
                        *found,
                    }
                    self.assertEqual(expected_files, {
                        file.relative_to(port).as_posix() for file in port.rglob("*") if file.is_file()
                    })
                    self.assertEqual(len(spec.get("patches", [])), len(found))
                    for i, relative in enumerate(spec.get("patches", [])):
                        actual = port / found[i]
                        self.assertEqual(f"{i:03d}-{Path(relative).name}", actual.name)
                        self.assertEqual((ROOT / "patches" / relative).read_bytes(),
                                         actual.read_bytes(),
                                         f"{version} patch {i}: {relative}")

                    feature_calls = (port / "features.cmake").read_text(encoding="utf-8")
                    for feature, info in spec.get("features", {}).items():
                        if isinstance(info, dict) and (info.get("flag") or info.get("pkgconfig")):
                            self.assertRegex(feature_calls, r"(?m)^ffmpeg_feature(?:_core)?\(" + re.escape(feature) + r" ")
                    for key, value in spec.get("build", {}).get("cmake_defines", {}).items():
                        self.assertIn(f"set({key} ", generated)

    def test_original_arm_and_release_debug_behaviors_cannot_be_dropped(self):
        script = (ROOT / "scripts/cmake/ffmpeg-portfile.cmake").read_text(encoding="utf-8")
        shell = (ROOT / "scripts/cmake/build.sh.in").read_text(encoding="utf-8")
        for requirement in (
            'FFMPEG_NEED_BIN2C', 'FFMPEG_NEED_OPSTOOL',
            'vcpkg_find_acquire_program(GASPREPROCESSOR)',
            'VCPKG_TARGET_ARCHITECTURE STREQUAL "arm"',
            "VCPKG_DETECTED_MSVC", "VCPKG_CRT_LINKAGE",
            "vcpkg_host_path_list(PREPEND ENV{LIB}", "--extra-ldflags=-L", 'OPTIONS_DEBUG', 'OPTIONS_RELEASE',
            'ffmpeg_setup_native_pkgconfig(RELEASE)',
            'ffmpeg_setup_native_pkgconfig(DEBUG)',
            'z_vcpkg_setup_pkgconfig_path(CONFIG ${_config})',
            'z_vcpkg_restore_pkgconfig_path()',
            'ffmpeg_pkgconf_run', 'vcpkg_fixup_pkgconfig',
            'libconvert-', 'vcpkg_copy_tools',
            'package-config.cmake', 'ffmpeg_install_cmake_package', 'vcpkg-cmake-wrapper.cmake',
            'FFMPEG_PATCHES', '/constraints.cmake',
        ):
            with self.subTest(requirement=requirement):
                self.assertIn(requirement, script)
        # Release and Debug .pc files can carry different vcpkg library
        # identities (notably ZeroMQ's -s vs -sgd static CRT archives).
        self.assertIn('function(ffmpeg_pkgconf_run out_var config)', script)
        self.assertIn('ffmpeg_pkgconf_run(libs_raw "${cfg}" --libs "${pkgmod}")', script)
        self.assertIn('"${CURRENT_PACKAGES_DIR}/${_ff_prefix}lib/pkgconfig', script)
        self.assertIn('${CURRENT_INSTALLED_DIR}/${_ff_prefix}lib/pkgconfig', script)
        self.assertNotIn('set(PKG_${pkgmod}_LIBS_DEBUG "${libs_raw}")', script)
        for requirement in ("OPTIONS_arm=", "OPTIONS_arm64=",
                            "build_ffmpeg()", "configure", "make"):
            with self.subTest(requirement=requirement):
                self.assertIn(requirement, shell)

    def test_symbolic_master_tracks_version_conditions_without_numeric_placeholder(self):
        import copy
        from unittest.mock import patch
        from ffbuild.master import recipe_snapshot
        from ffbuild.recipe import tree_hash
        from ffbuild.versions import config
        pin=recipe_snapshot()
        recipe=config("master")
        changed=copy.deepcopy(recipe)
        # Both are excluded from the symbolic latest graph, but the actual
        # conditional declaration changed and must invalidate Master.
        changed["features"]["avresample"]["version"]="<4.0"
        def generate(root, data):
            with patch("ffbuild.port.read_spec",return_value=(data,())):
                return generate_port("master",destination=root,source_version=pin["ref"],
                                     ref=pin["commit"],sha512=pin["sha512"])
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            original,modified=generate(root/"before",recipe),generate(root/"after",changed)
            self.assertEqual((original/"vcpkg.json").read_bytes(),(modified/"vcpkg.json").read_bytes())
            self.assertNotEqual(tree_hash(original),tree_hash(modified))

    def test_master_snapshot_retains_pinned_commit_and_all_patches(self):
        with tempfile.TemporaryDirectory() as temp:
            source = "a" * 40
            port = generate_port(
                "master", destination=Path(temp), source_version="n9.1-12-gabcdef0",
                ref=source, sha512="b" * 128)
            generated = (port / "portfile.cmake").read_text(encoding="utf-8")
            self.assertIn(f'set(FFMPEG_REF "{source}")', generated)
            self.assertIn('set(FFMPEG_SHA512 "' + ("b" * 128) + '")', generated)
            self.assertTrue((port / "builder/ffmpeg-portfile.cmake").is_file())


if __name__ == "__main__":
    unittest.main()


class UpstreamBuildContract(unittest.TestCase):
    def test_fixed_cmake_upstream_matches_python_source_policy(self):
        import re
        from ffbuild.identity import UPSTREAM_REPOSITORY
        from ffbuild.versions import ROOT
        text=(ROOT/"scripts/cmake/ffmpeg-portfile.cmake").read_text(encoding="utf-8")
        repositories=re.findall(r"(?m)^\s+REPO\s+([^\s]+)",text)
        self.assertEqual([UPSTREAM_REPOSITORY],repositories)

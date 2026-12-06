"""Dependency-only Port generation and vendored host-tool contracts."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from ffbuild.deps import dependency_profile, generate_dependency_manifest, maximal_profiles
from ffbuild.targets import Target, load_targets
from ffbuild.versions import ROOT
from ffbuild.generation import generate_ports
from ffbuild.master import recipe_snapshot


def declaration_set(entries):
    return frozenset(json.dumps(entry, sort_keys=True, separators=(",", ":")) for entry in entries)


class DependencyPortTests(unittest.TestCase):
    def test_projection_preserves_features_host_defaults_and_platform(self):
        manifest = {
            "name": "ffmpeg",
            "dependencies": [{"name": "host-tool", "host": True, "platform": "x64"}],
            "default-features": ["default-feature"],
            "features": {
                "default-feature": {"dependencies": ["zlib"]},
                "base": {"dependencies": [
                    {"name": "ffmpeg", "features": ["gpu"], "platform": "!arm"},
                    {"name": "library", "default-features": False, "features": ["extra"]},
                ]},
                "gpu": {"dependencies": [
                    {"name": "headers", "platform": "!arm"},
                ]},
                "all-gpl": {"dependencies": [{"name": "ffmpeg", "features": ["base"]}]},
            },
        }
        tester = {"name": "ffmpeg-tester", "dependencies": [
            {"name": "ffmpeg", "default-features": False, "features": ["base"]},
            {"name": "vcpkg-cmake", "host": True},
        ]}
        arm = dependency_profile(manifest, Target("arm-windows", ("all-gpl",)), tester)
        x64 = dependency_profile(manifest, Target("x64-windows", ("all-gpl",)), tester)
        common = declaration_set([
            {"name": "host-tool", "host": True, "platform": "x64"},
            {"name": "zlib"}, {"name": "library", "default-features": False, "features": ["extra"]},
            {"name": "vcpkg-cmake", "host": True},
        ])
        self.assertEqual(common, arm)
        self.assertEqual(common | declaration_set([{"name": "headers", "platform": "!arm"}]), x64)

    def test_maximal_profiles_never_merge_incompatible_requests(self):
        common = declaration_set([{"name": "common"}])
        old = common | declaration_set([{"name": "headers-old"}])
        new = common | declaration_set([{"name": "headers-new"}])
        self.assertCountEqual([old, new], maximal_profiles({common, old, new}))
        self.assertNotIn(old | new, maximal_profiles({old, new}))

    def test_real_recipes_project_to_maximal_profiles_covering_all_declarations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            from ffbuild.versions import versions, has_source
            names = [v for v in versions() if has_source(v)] + ["master"]
            ports = generate_ports(names, output=root/"generated")
            tester = json.loads((ROOT/"ports/ffmpeg-tester/vcpkg.json").read_text())
            targets = load_targets(environ={"TRIPLETS": "arm-windows arm64-windows x86-windows x64-windows",
                                           "LICENSES": "lgpl gpl", "LINKAGES": "shared static"})
            dest = root/"generated"/"ffmpeg-deps"
            manifests = [json.loads((p / "vcpkg.json").read_text()) for p in ports]
            profiles = generate_dependency_manifest(manifests, dest, targets=targets, tester=tester)
            self.assertEqual({t.triplet for t in targets}, set(profiles))
            manifest = json.loads((dest/"vcpkg.json").read_text())
            self.assertEqual("ffmpeg-deps", manifest["name"])
            self.assertNotIn("default-features", manifest)
            self.assertEqual(sum(map(len, profiles.values())), len(manifest["features"]))
            for triplet, names in profiles.items():
                candidates = [declaration_set(manifest["features"][f]["dependencies"]) for f in names]
                observed = {dependency_profile(m, t, tester)
                            for m in manifests for t in targets if t.triplet == triplet}
                # Assert the complete maximal antichain, not today's number of
                # profiles: future FFmpeg versions may legitimately add one.
                self.assertEqual({p for p in observed if not any(p < q for q in observed)},
                                 set(candidates))
                self.assertTrue(all(any(p <= c for c in candidates) for p in observed))
                self.assertEqual(len(candidates), len(set(candidates)))
                for c in candidates:
                    names = {json.loads(d)["name"] for d in c}
                    self.assertFalse({"ffmpeg", "ffmpeg-tester", "ffmpeg-deps"} & names)
                    self.assertFalse({"ffnvcodec", "ffnvcodec-11"} <= names)
                self.assertTrue(any(any(json.loads(d) == {"name": "ffmpeg-bin2c", "host": True}
                                         for d in c) for c in candidates))



    def test_dependency_identity_has_no_generated_or_unrelated_inputs(self):
        from ffbuild.deps import dependency_identity
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/"vcpkg-configuration.json").write_text("{}")
            ports = root/"ports"
            ports.mkdir()
            external = ports/"library"
            external.mkdir()
            (external/"vcpkg.json").write_text('{"name":"library","version":"1"}')
            (external/"portfile.cmake").write_text("# real external recipe")
            before = dependency_identity(root)
            for name in ("ffmpeg","ffmpeg-deps","ffmpeg-tester"):
                generated = ports/(name+"-fixture")
                generated.mkdir()
                (generated/"vcpkg.json").write_text(json.dumps({"name":name}))
                (generated/"portfile.cmake").write_text("# ignored")
            (ports/"unrelated").mkdir()
            (ports/"unrelated"/"README").write_text("not a Port")
            self.assertEqual(before,dependency_identity(root))
            (external/"portfile.cmake").write_text("# changed real external recipe")
            self.assertNotEqual(before,dependency_identity(root))

    def test_cli_and_ci_share_the_same_global_dependency_manifest(self):
        from ffbuild.deps import global_dependency_plan
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            selected=generate_ports(["8.1.3","master","deps"],output=root/"cli",master=recipe_snapshot())
            global_dependency_plan({"8.1.3":selected[0],"master":selected[1]},root/"ci")
            self.assertEqual((root/"cli/ffmpeg-deps/vcpkg.json").read_bytes(),
                             (root/"ci/ffmpeg-deps/vcpkg.json").read_bytes())

    def test_bin2c_vendored_source_and_license(self):
        port = ROOT/"ports/ffmpeg-bin2c"
        source = (port/"bin2c.c").read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual("91f2d81e5bedb8c599dae12afe94a6c632b1d855",
                         hashlib.sha1(f"blob {len(source)}\0".encode() + source).hexdigest())
        manifest = json.loads((port/"vcpkg.json").read_text())
        self.assertEqual("MIT", manifest["license"])
        self.assertEqual([{"name": "vcpkg-cmake", "host": True}], manifest["dependencies"])
        portfile = (port/"portfile.cmake").read_text()
        self.assertNotIn("vcpkg_from_github", portfile)
        self.assertNotIn("vcpkg_download", portfile)
        self.assertIn("vcpkg_install_copyright", portfile)
        self.assertIn("manual-tools/ffmpeg-bin2c", (port/"CMakeLists.txt").read_text())
        license_ = (port/"LICENSE").read_text()
        self.assertIn("Permission is hereby granted", license_)
        self.assertIn("DEALINGS IN THE SOFTWARE.", license_)

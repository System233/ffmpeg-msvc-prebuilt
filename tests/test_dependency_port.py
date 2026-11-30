"""Dependency-only Port generation and vendored host-tool contracts."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ffbuild.deps import dependency_profile, generate_dependency_port, maximal_profiles
from ffbuild.seed import aggregate_seed_identity, seed_hash, verify_target_coverage, SeedCoverageError
from ffbuild.targets import Target, load_targets
from ffbuild.versions import ROOT, generate_ports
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
        arm = dependency_profile(manifest, Target("ffmpeg[all-gpl]", "arm-windows", ("all-gpl",)), tester)
        x64 = dependency_profile(manifest, Target("ffmpeg[all-gpl]", "x64-windows", ("all-gpl",)), tester)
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
            ports = generate_ports(output=root/"generated", master=recipe_snapshot())
            tester = json.loads((ROOT/"ports/ffmpeg-tester/vcpkg.json").read_text())
            targets = load_targets(environ={"TRIPLETS": "arm-windows arm64-windows x86-windows x64-windows",
                                           "LICENSES": "lgpl gpl", "LINKAGES": "shared static"})
            dest = root/"generated"/"ffmpeg-deps"
            profiles = generate_dependency_port(ports, dest, targets=targets, tester=tester)
            self.assertEqual({t.triplet for t in targets}, set(profiles))
            manifest = json.loads((dest/"vcpkg.json").read_text())
            self.assertEqual("ffmpeg-deps", manifest["name"])
            self.assertNotIn("default-features", manifest)
            self.assertEqual(sum(map(len, profiles.values())), len(manifest["features"]))
            manifests = [json.loads((p/"vcpkg.json").read_text()) for p in ports]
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

    def test_native_query_excludes_virtual_abi_and_retains_exact_host_specs(self):
        t = "arm64-windows"
        virtual = f"ffmpeg-deps_{t}"
        graph = {virtual: "a"*64, f"zlib_{t}": "b"*64, "ffmpeg-bin2c_x64-windows": "c"*64}
        specs = {virtual: f"ffmpeg-deps[arm64-windows-1,core]:{t}",
                 f"zlib_{t}": f"zlib[core]:{t}", "ffmpeg-bin2c_x64-windows": "ffmpeg-bin2c[core]:x64-windows"}
        def query(packages, triplet, **kwargs):
            self.assertEqual(["ffmpeg-deps[arm64-windows-1]"], packages)
            self.assertEqual(t, triplet)
            kwargs["specs"].update(specs)
            return graph
        with patch("ffbuild.seed.native_abi_query", side_effect=query) as scan:
            key, plan = aggregate_seed_identity(triplet=t, port=Path("ffmpeg-deps"), features=[t+"-1"])
        scan.assert_called_once()
        self.assertEqual(key, seed_hash(plan["batches"]))
        self.assertEqual({k: v for k, v in graph.items() if k != virtual}, plan["batches"][0]["abis"])
        self.assertEqual({k: v for k, v in specs.items() if k != virtual}, plan["batches"][0]["specs"])
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory)
            target = dict(plan["batches"][0]["abis"], **{f"ffmpeg_{t}": "d"*64, f"ffmpeg-tester_{t}": "e"*64})
            (evidence/"graph.json").write_text(json.dumps(target))
            self.assertEqual(1, verify_target_coverage({t: plan}, evidence))
            target[f"zlib_{t}"] = "f"*64
            (evidence/"graph.json").write_text(json.dumps(target))
            with self.assertRaises(SeedCoverageError):
                verify_target_coverage({t: plan}, evidence)

    def test_native_query_rejects_mixed_aggregate_profiles(self):
        from ffbuild.native_abi import native_abi_query
        with tempfile.TemporaryDirectory() as directory:
            port = Path(directory)/"ffmpeg-deps"
            port.mkdir()
            (port/"vcpkg.json").write_text('{"name":"ffmpeg-deps","version":"1.0.0"}')
            for packages in (
                ["ffmpeg-deps[x64-windows-1,x64-windows-2]"],
                ["ffmpeg-deps[x64-windows-1]", "ffmpeg-deps[x64-windows-2]"],
                ["ffmpeg-deps[arm64-windows-1]"],
                ["ffmpeg-deps[x64-windows-1]", "ffmpeg[all-gpl]"],
            ):
                with self.subTest(packages=packages), patch("ffbuild.native_abi.subprocess.run") as run:
                    with self.assertRaises(ValueError):
                        native_abi_query(packages, "x64-windows", binary=Path(__file__), port_overlay=port)
                    run.assert_not_called()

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

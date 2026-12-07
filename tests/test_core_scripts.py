"""Test the public behavior of the standalone build scripts."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from generate import ROOT, generate, recipe, versions
from plan import plan, targets, maintained
from dependencies import generate_dependencies, cache_keys, dependencies


class CoreScripts(unittest.TestCase):
    def test_every_port_contains_original_builder_and_patches(self):
        with tempfile.TemporaryDirectory() as folder:
            for version in [*versions(), "master"]:
                with self.subTest(version=version):
                    port = generate(version, Path(folder))
                    manifest = json.loads((port / "vcpkg.json").read_text())
                    self.assertEqual(manifest["name"], "ffmpeg")
                    self.assertIn("all-lgpl", manifest["features"])
                    self.assertIn("all-gpl", manifest["features"])
                    for name in (ROOT / "scripts/cmake").iterdir():
                        output = port / ("usage" if name.name == "usage.in" else f"builder/{name.name}")
                        self.assertEqual(output.read_bytes(), name.read_bytes())
                    for index, patch in enumerate(recipe(version).get("patches", [])):
                        self.assertEqual((port / "patches" / f"{index:03d}-{Path(patch).name}").read_bytes(),
                                         (ROOT / "patches" / patch).read_bytes())

    def test_review_uses_the_same_recipe_hash_as_build_ci(self):
        from pr import recipe_identity
        with tempfile.TemporaryDirectory() as folder:
            for version in ("9.1", "master"):
                rows = targets(version, generate(version, Path(folder)))
                self.assertEqual(recipe_identity("HEAD", version),
                                 {row["slot"]: row["recipe_hash"] for row in rows})

    def test_recipe_identity_stable_and_specific_to_target(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            port = generate("9.1", output)
            before = targets("9.1", port)
            self.assertEqual(len(before), 16)
            self.assertEqual(len({row["recipe_hash"] for row in before}), 16)
            self.assertEqual(before, targets("9.1", generate("9.1", output)))
            with (port / "portfile.cmake").open("a", encoding="utf-8") as stream:
                stream.write("# changed recipe\n")
            self.assertNotEqual(before[0]["recipe_hash"], targets("9.1", port)[0]["recipe_hash"])

    def test_plan_reuses_exact_published_variants(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            first = plan(["9.1"], data)[0]
            self.assertEqual(len(first["jobs"]), 16)
            variants = {}
            for row in first["targets"]:
                assets = {kind: {"sha256": "a" * 64, "url": "https://example.invalid/" + kind}
                          for kind in (["binary", "debug"] if row["linkage"] == "shared" else ["binary"])}
                variants[row["slot"]] = {"format": 1, "recipe_hash": row["recipe_hash"],
                                         "source_pin": first["source"], **assets}
            shard = data / "releases/9.1.json"
            shard.parent.mkdir()
            release = {"date": "2026-12-07", "tag": "ffmpeg-9.1", "variants": variants}
            shard.write_text(json.dumps({"releases": [release]}))
            self.assertEqual(plan(["9.1"], data), [])
            self.assertEqual(len(plan(["9.1"], data, validation=True)[0]["jobs"]), 16)
            self.assertEqual(len(plan(["9.1"], data, force=True)[0]["jobs"]), 16)
            variants.pop(next(iter(variants)))
            shard.write_text(json.dumps({"releases": [release]}))
            partial = plan(["9.1"], data)[0]
            self.assertEqual(len(partial["jobs"]), 1)
            self.assertEqual(len(partial["targets"]), 16)

    def test_master_recipe_does_not_depend_on_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            before = targets("master", generate("master", output))
            pin = {"version": "9.2-dev-10-gabcdef0", "ref": "a" * 40, "sha512": "b" * 128}
            actual = generate("master", output, pin)
            self.assertIn(pin["ref"], (actual / "portfile.cmake").read_text())
            self.assertNotIn("Recipe-only Master", (actual / "portfile.cmake").read_text())
            self.assertEqual(before, targets("master", generate("master", output)))
            self.assertEqual(plan(["master"], output, pin_master=lambda: pin)[0]["pin"], pin)

    def test_dependency_profiles_cover_every_public_build(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            manifest = generate_dependencies(output)
            for version in [*versions(), "master"]:
                port = generate(version, output)
                ffmpeg = json.loads((port / "vcpkg.json").read_text())
                for row in targets(version, port):
                    key = cache_keys(manifest, row["triplet"])
                    roots = ["all-" + row["license"]]
                    if row["linkage"] == "static":
                        roots.append("static")
                    required = dependencies(ffmpeg, row["triplet"], roots)
                    profiles = [set(json.dumps(dep, sort_keys=True, separators=(",", ":"))
                                    for dep in manifest["features"][name]["dependencies"])
                                for name in key["profiles"]]
                    self.assertTrue(any(required <= profile for profile in profiles), (version, row))
                    self.assertTrue(key["download_key"].startswith(key["download_prefix"]))
                    self.assertTrue(key["binary_key"].startswith(key["binary_prefix"]))

    def test_maintained_versions_sort_numerically(self):
        self.assertEqual(maintained(["9.0.9", "9.0.10", "10.0", "4.4.8", "4.4.10"]),
                         ["4.4.10", "9.0.10", "10.0"])


if __name__ == "__main__":
    unittest.main()

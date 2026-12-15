"""Registry generation is incremental and keeps all published Git trees."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from registry import ARCHITECTURES, LICENSES, sync, dump


class RegistryTest(unittest.TestCase):
    def test_incremental_registry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry, data = root / "registry", root / "data"
            registry.mkdir()
            (data / "releases").mkdir(parents=True)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(registry), *args], text=True).strip()

            def release(version, suffix=""):
                tag = f"ffmpeg-{version}-261201{suffix}"
                variants = {}
                for arch in ARCHITECTURES:
                    for license in LICENSES:
                        variant = {"format": 1}
                        for kind in ("binary", "debug"):
                            name = f"{version}-{arch}-{license}-{kind}.zip"
                            variant[kind] = {"file": name, "size": 1,
                                             "url": f"https://example.com/{tag}/{name}",
                                             "sha256": "a" * 64}
                        variants[f"{arch}-windows-shared-{license}"] = variant
                return {"tag": tag, "date": "2026-12-01", "variants": variants}

            def shard(version, releases):
                (data / "releases" / f"{version}.json").write_text(
                    dump({"releases": releases}), encoding="utf-8")

            git("init", "-b", "vcpkg-registry")
            git("config", "user.name", "Registry Test")
            git("config", "user.email", "test@example.invalid")
            (data / "index.json").write_text(dump({"releases": ["10.0", "9.1"]}))
            old, latest = release("9.1"), release("10.0")
            shard("9.1", [old])
            shard("10.0", [latest])
            self.assertTrue(sync(data, registry))
            initial = git("rev-parse", "HEAD")
            next(iter(old["variants"].values()))["note"] = "ordinary-notice"
            shard("9.1", [old])
            self.assertFalse(sync(data, registry))
            self.assertEqual(initial, git("rev-parse", "HEAD"))
            initial_map = json.loads((registry / "releases.json").read_text())
            old_revision = release("9.1", "R2")
            next(iter(old_revision["variants"].values()))["note"] = "ordinary-notice"
            shard("9.1", [old_revision, old])
            self.assertTrue(sync(data, registry))
            catalog = json.loads((registry / "releases.json").read_text())
            self.assertEqual(catalog["baseline"], initial_map["baseline"])
            self.assertEqual(catalog["releases"][old["tag"]]["port-version"], 0)
            self.assertEqual(catalog["releases"][old_revision["tag"]]["port-version"], 1)
            baseline = json.loads((registry / "versions/baseline.json").read_text())
            self.assertEqual(baseline["default"]["ffmpeg"], {"baseline": "10.0", "port-version": 0})
            self.assertEqual(json.loads((registry / "ports/ffmpeg/vcpkg.json").read_text())["version"], "10.0")
            versions = json.loads((registry / "versions/f-/ffmpeg.json").read_text())["versions"]
            self.assertEqual(len(versions), 3)
            for row in versions:
                manifest = json.loads(git("show", row["git-tree"] + ":vcpkg.json"))
                self.assertEqual(manifest["version"], row["version"])
                self.assertEqual(manifest["port-version"], row["port-version"])
                self.assertIn("debug", manifest["features"])
                self.assertIn("avcodec", manifest["features"])
            self.assertFalse(sync(data, registry))


if __name__ == "__main__":
    unittest.main()

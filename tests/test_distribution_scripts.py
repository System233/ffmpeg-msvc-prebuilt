"""Behavioral tests of licenses, ZIP layout and complete release collection."""
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from license import compatible, collect as collect_licenses, sha
from package import archive, asset_names, file_hash, payload
from plan import plan
from release import collect, register, release_title


class DistributionScripts(unittest.TestCase):
    def test_release_title(self):
        for tag, metadata, expected in (
            ("ffmpeg-9.1-261207", {}, "FFmpeg 9.1 - 2026-12-07"),
            ("ffmpeg-8.1.3-261207R2", {}, "FFmpeg 8.1.3 - 2026-12-07 R2"),
            ("ffmpeg-master-261207", {"version": "9.2-dev-2710-g8f210b5"},
             "FFmpeg 9.2-dev-2710-g8f210b5 - 2026-12-07"),
            ("ffmpeg-master-261207R2", {"version": "9.2-dev-2710-g8f210b5"},
             "FFmpeg 9.2-dev-2710-g8f210b5 - 2026-12-07 R2"),
        ):
            with self.subTest(tag=tag):
                title = release_title({"tag": tag, "date": "2026-12-07", **metadata})
                self.assertEqual(title, expected)
                self.assertTrue(title.isascii())

    def test_spdx_policy(self):
        self.assertTrue(compatible("MIT AND (GPL-2.0-only OR BSD-2-Clause)", "LGPL-2.1-or-later"))
        self.assertFalse(compatible("MIT AND GPL-2.0-only", "LGPL-2.1-or-later"))
        self.assertFalse(compatible("Apache-2.0", "GPL-2.0-or-later"))
        self.assertTrue(compatible("Apache-2.0", "GPL-3.0-or-later"))
        self.assertFalse(compatible("GPL-2.0-only", "GPL-3.0-or-later"))
        self.assertFalse(compatible("AGPL-3.0-only", "GPL-3.0-or-later"))
        self.assertFalse(compatible("LicenseRef-Unknown", "GPL-3.0-or-later"))

    def test_installed_dependency_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installed = root / "installed"
            status = installed / "vcpkg/status"
            status.parent.mkdir(parents=True)
            generated = root / "generated"
            generated.mkdir()
            manifest = generated / "vcpkg.json"
            manifest.write_text(json.dumps({"name": "ffmpeg", "dependencies": [
                {"name": "tool", "host": True}, "library"]}))
            source = root / "source"
            source.mkdir()
            notice = b"GNU LESSER GENERAL PUBLIC LICENSE\nVersion 2.1\n"
            (source / "COPYING.LGPLv2.1").write_bytes(notice)
            packages = {"ffmpeg": "NOASSERTION", "tool": "GPL-2.0-only", "library": "MIT"}
            status.write_text("\n\n".join(
                f"Package: {name}\nVersion: 1.0\nArchitecture: x64-windows\n"
                + ("Depends: tool, library\n" if name == "ffmpeg" else "")
                + "Status: install ok installed" for name in packages))
            for name, expression in packages.items():
                share = installed / "x64-windows/share" / name
                share.mkdir(parents=True)
                (share / "copyright").write_bytes(notice if name == "ffmpeg" else b"copyright")
                doc = {"packages": [
                    {"SPDXID": "SPDXRef-port", "name": name, "licenseConcluded": expression},
                    {"SPDXID": "SPDXRef-binary", "name": name + ":x64-windows", "licenseConcluded": expression}],
                    "files": [{"fileName": "./vcpkg.json", "checksums": [
                        {"algorithm": "SHA256", "checksumValue": sha(manifest.read_bytes())}]}] if name == "ffmpeg" else []}
                (share / "vcpkg.spdx.json").write_text(json.dumps(doc))
            evidence = root / "audit"
            text, sbom, _ = collect_licenses(installed, generated, "x64-windows", "lgpl", "shared", source, evidence)
            self.assertEqual((evidence / "manifests" / (sha(manifest.read_bytes()) + ".json")).read_bytes(), manifest.read_bytes())
            self.assertEqual((evidence / "status").read_bytes(), status.read_bytes())
            original_spdx = installed / "x64-windows/share/ffmpeg/vcpkg.spdx.json"
            self.assertEqual((evidence / "x64-windows/ffmpeg/vcpkg.spdx.json").read_bytes(), original_spdx.read_bytes())
            scopes = {p["name"]: p["comment"] for p in json.loads(sbom)["packages"]}
            self.assertEqual(scopes["tool:x64-windows"], "build-only")
            self.assertEqual(scopes["library:x64-windows"], "target")
            self.assertIn(b"library", text)
            manifest.write_text(json.dumps({"name": "ffmpeg", "dependencies": ["tool", "library"]}))
            with self.assertRaisesRegex(ValueError, "Missing matching dependency manifest"):
                collect_licenses(installed, generated, "x64-windows", "lgpl", "shared", source)
            spdx = installed / "x64-windows/share/ffmpeg/vcpkg.spdx.json"
            doc = json.loads(spdx.read_text())
            doc["files"][0]["checksums"][0]["checksumValue"] = sha(manifest.read_bytes())
            spdx.write_text(json.dumps(doc))
            with self.assertRaisesRegex(ValueError, "Incompatible"):
                collect_licenses(installed, generated, "x64-windows", "lgpl", "shared", source)

    def test_binary_and_debug_payloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp)
            for name in ("bin/ffmpeg.exe", "bin/ffplay.exe", "bin/ffprobe.exe", "bin/avcodec-62.dll",
                         "bin/avcodec-62.pdb", "lib/avcodec.lib", "include/libavcodec/avcodec.h",
                         "debug/bin/avcodec-62.dll", "debug/bin/avcodec-62.pdb", "debug/lib/avcodec.lib"):
                path = package / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fixture")
            binary = payload(package, "shared", "binary")
            debug = payload(package, "shared", "debug")
            self.assertIn("lib/avcodec.lib", binary)
            self.assertNotIn("bin/avcodec-62.pdb", binary)
            self.assertIn("bin/avcodec-62.pdb", debug)
            self.assertIn("debug/lib/avcodec.lib", debug)
            self.assertEqual(set(payload(package, "static", "binary")), {"ffmpeg.exe", "ffplay.exe", "ffprobe.exe"})
            result = archive(package / "binary.zip", binary, b"notices", b"{}", b"primary")
            self.assertEqual(result["sha256"], file_hash(package / "binary.zip"))
            with zipfile.ZipFile(package / "binary.zip") as z:
                self.assertEqual(set(z.namelist()), set(binary) | {"LICENSE.txt", "share/ffmpeg/copyright", "share/ffmpeg/sbom.spdx.json"})

    def test_upload_session_is_rolled_back_on_failure(self):
        from unittest.mock import patch
        from release import release_record, upload_release, verify_assets
        release = release_record({"version": "9.1"}, {
            "x64-windows-static-lgpl": {"binary": {
                "file": "asset.zip", "sha256": "a" * 64, "size": 5}}},
            "2026-12-07", "ffmpeg-9.1-261207", "example/ffmpeg")
        draft = {"id": 123, "draft": True, "prerelease": False,
                 "tag_name": release["tag"], "body": "notes", "assets": []}
        remote = {"name": "asset.zip", "size": 5, "digest": "sha256:" + "a" * 64,
                  "browser_download_url": release["variants"]["x64-windows-static-lgpl"]["binary"]["url"]}
        full = {**draft, "assets": [{**remote, "browser_download_url": "https://github.com/example/ffmpeg/releases/download/untagged-draft/asset.zip"}]}
        with self.assertRaisesRegex(ValueError, "Published asset URL mismatch"):
            verify_assets({**full, "draft": False}, release)
        with patch("release.release_by_tag", return_value=None), \
                patch("release.subprocess.check_output", side_effect=[json.dumps(draft), json.dumps(full)]), \
                patch("release.run") as run, patch.dict("os.environ", {"GITHUB_SHA": "b" * 40}):
            upload_release("example/ffmpeg", release, Path("out"), "notes", True)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[0].args[:3], ("gh", "release", "upload"))
            self.assertEqual(run.call_args_list[1].args, ("gh", "api", "--method", "PATCH",
                "repos/example/ffmpeg/releases/123", "-F", "draft=false", "-f", "make_latest=true"))
        with patch("release.release_by_tag", return_value=None), \
                patch("release.subprocess.check_output", side_effect=[json.dumps(draft), json.dumps(draft)]), \
                patch("release.run", side_effect=[RuntimeError("upload interrupted"), None]) as run, \
                patch.dict("os.environ", {"GITHUB_SHA": "b" * 40}):
            with self.assertRaisesRegex(RuntimeError, "upload interrupted"):
                upload_release("example/ffmpeg", release, Path("out"), "notes", True)
            self.assertEqual(run.call_args_list[-1].args, ("gh", "api", "--method", "DELETE", "repos/example/ffmpeg/releases/123"))
        with patch("release.release_by_tag", return_value={**draft, "body": "unrelated"}), patch("release.run") as run:
            with self.assertRaisesRegex(ValueError, "Release already exists"):
                upload_release("example/ffmpeg", release, Path("out"), "notes", True)
            run.assert_not_called()

    def test_publication_revision_preserves_snapshot_tags(self):
        import os
        import subprocess
        from release import publication_tag
        from plan import digest
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, remote = root / "repo", root / "remote.git"
            repo.mkdir()
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()
            git("init", "-q")
            git("init", "--bare", str(remote))
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("commit", "--allow-empty", "-qm", "build")
            git("remote", "add", "origin", str(remote))
            commit = git("rev-parse", "HEAD")
            entry = {"version": "9.1"}
            variants = {"x64-windows-static-lgpl": {"binary": {
                "file": "ffmpeg-9.1_x64-windows-static-lgpl-261207.zip", "size": 1, "sha256": "a" * 64}}}
            previous = Path.cwd()
            os.chdir(repo)
            try:
                data = root / "data"
                data.mkdir()
                (data / "index.json").write_text('{"schema":1,"releases":[],"master":[]}')
                record = publication_tag(entry, variants, "2026-12-07", "example/ffmpeg", data)
                self.assertEqual(record["tag"], "ffmpeg-9.1-261207")
                annotation = {"repository_commit": commit, "release": record, "batch": digest(record)}
                git("tag", "-a", record["tag"], commit, "-m", json.dumps(annotation))
                git("push", "origin", "refs/tags/" + record["tag"])
                self.assertEqual(publication_tag(entry, variants, "2026-12-07", "example/ffmpeg", data), record)
                register(data, entry["version"], record)
                next_record = publication_tag(entry, variants, "2026-12-07", "example/ffmpeg", data)
                self.assertEqual(next_record["tag"], "ffmpeg-9.1-261207R2")
                self.assertEqual(git("rev-parse", "refs/tags/" + record["tag"] + "^{commit}"), commit)
                snapshot = {"version": "master", "pin": {"version": "9.2-dev", "ref": commit}}
                for tag in ("ffmpeg-master-261207", "ffmpeg-master-261207R2"):
                    git("tag", tag, commit)
                    git("push", "origin", "refs/tags/" + tag)
                self.assertEqual(publication_tag(snapshot, {}, "2026-12-07", "example/ffmpeg", data)["tag"],
                                 "ffmpeg-master-261207R3")
            finally:
                os.chdir(previous)

    def test_complete_publication_and_refuse_existing_release(self):
        from unittest.mock import patch
        import release
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, artifacts, output = [root / name for name in ("data", "artifacts", "output")]
            data.mkdir()
            (data / "index.json").write_text('{"schema":1,"releases":[],"master":[]}')
            day = "2026-12-07"
            entry = plan(["9.1"], data, force=True)[0]
            for row in entry["targets"]:
                folder = artifacts / ("9.1-" + row["slot"])
                folder.mkdir(parents=True)
                record = {"format": 1, "date": day, "recipe_hash": row["recipe_hash"], "source_pin": entry["source"]}
                for kind, name in asset_names("9.1", row["slot"], day).items():
                    path = folder / name
                    with zipfile.ZipFile(path, "w") as z:
                        z.writestr("fixture.txt", row["slot"] + kind)
                    record[kind] = {"file": name, "size": path.stat().st_size, "sha256": file_hash(path)}
                (folder / "variant.json").write_text(json.dumps(record))
            commit, repo = "a" * 40, "example/ffmpeg"
            env = {"GITHUB_REPOSITORY": repo, "GITHUB_SHA": commit}
            remote = {}
            calls = []
            def command(*args, **kwargs):
                calls.append(args)
                if args[:3] == ("gh", "release", "upload"):
                    for name in args[6:]:
                        p = Path(name)
                        remote["assets"].append({"name": p.name, "size": p.stat().st_size,
                            "digest": "sha256:" + file_hash(p),
                            "browser_download_url": f"https://github.com/{repo}/releases/download/{remote['tag_name']}/{p.name}"})
                elif args[:4] == ("gh", "api", "--method", "PATCH"):
                    self.assertEqual(len(remote["assets"]), 24)
                    self.assertIn("make_latest=true", args)
                    remote["draft"] = False
            def create(args, *, input=None, **kwargs):
                if input is None:
                    return json.dumps(remote)
                fields = json.loads(input)
                self.assertTrue(fields["draft"])
                remote.update(fields, id=1, assets=[])
                return json.dumps(remote)
            with patch.dict("os.environ", env), patch.object(release, "git", return_value=commit), \
                 patch.object(release, "publication_tag", side_effect=lambda p,v,d,r,data:
                     release.release_record(p,v,d,"ffmpeg-9.1-261207",r)), \
                 patch.object(release, "release_by_tag", side_effect=lambda *a: dict(remote) if remote else None), \
                 patch.object(release, "run", side_effect=command), \
                 patch.object(release.subprocess, "check_output", side_effect=create), \
                 patch.object(release, "push_data") as push:
                broken = next(artifacts.rglob("*.zip"))
                original = broken.read_bytes()
                broken.write_bytes(b"corrupt")
                with self.assertRaisesRegex(ValueError, "Corrupt"):
                    release.publish(entry, artifacts, day, data, output)
                self.assertEqual(calls, [])
                push.assert_not_called()
                broken.write_bytes(original)
                release.publish(entry, artifacts, day, data, output)
                self.assertFalse(remote["draft"])
                self.assertEqual(len(remote["assets"]), 24)
                self.assertEqual(remote["name"], "FFmpeg 9.1 - 2026-12-07")
                notes = remote["body"]
                rows = [line for line in notes.splitlines() if line.startswith("|")]
                self.assertEqual(rows[0], "| Architecture | Shared LGPL | Shared GPL | Static LGPL | Static GPL |")
                self.assertEqual([row.split("|")[1].strip() for row in rows[2:]], ["X64", "ARM64", "X86", "ARM"])
                self.assertEqual(notes.count("[Binary]("), 16)
                self.assertEqual(notes.count("[Debug]("), 8)
                for asset in remote["assets"]:
                    self.assertEqual(notes.count("(" + asset["browser_download_url"] + ")"), 1)
                self.assertIn("https://github.com/ffmpeg/ffmpeg/tree/n9.1", notes)
                record = json.loads((data / "releases/9.1.json").read_text())["releases"][0]
                self.assertEqual(len(record["variants"]), 16)
                self.assertNotIn("expires_at", record)
                self.assertIn("retained permanently", notes)
                before = list(calls)
                with self.assertRaisesRegex(ValueError, "Release already exists"):
                    release.upload_release(repo, json.loads((data / "releases/9.1.json").read_text())["releases"][0], output, notes, True)
                self.assertEqual(calls, before)
                self.assertEqual(len(json.loads((data / "releases/9.1.json").read_text())["releases"]), 1)
                self.assertEqual(plan(["9.1"], data), [])

                shard = data / "releases/9.1.json"
                history = json.loads(shard.read_text())
                recorded = history["releases"][0]["variants"]
                for variant in recorded.values():
                    variant["note"] = "ordinary-notice"
                shard.write_text(json.dumps(history))
                self.assertEqual(plan(["9.1"], data), [])
                recorded.pop(next(iter(recorded)))
                shard.write_text(json.dumps(history))
                partial = plan(["9.1"], data)[0]
                self.assertEqual(len(partial["jobs"]), 1)

                def download(*args):
                    self.assertEqual(args[:3], ("gh", "release", "download"))
                    name = args[args.index("--pattern") + 1]
                    destination = Path(args[args.index("--dir") + 1]) / name
                    destination.write_bytes((output / name).read_bytes())

                with patch.object(release, "run", side_effect=download):
                    collected = release.collect(partial, artifacts, day, root / "mixed", repo)
                self.assertEqual(len(collected), 16)
                self.assertTrue(all("note" not in variant for variant in collected.values()))
                self.assertEqual(json.loads(shard.read_text()), history)

    def test_data_publication_uses_git_push(self):
        from unittest.mock import Mock, call, patch
        from release import push_data
        data = Path("data")
        with patch("release.run") as run, \
             patch("release.subprocess.run", return_value=Mock(returncode=1)):
            push_data(data, "test")
            self.assertEqual(run.call_args_list, [
                call("git", "add", "-A", cwd=data),
                call("git", "commit", "-m", "Release test", cwd=data),
                call("git", "push", "origin", "HEAD:data", cwd=data),
            ])
        with patch("release.run") as run, \
             patch("release.subprocess.run", return_value=Mock(returncode=0)):
            push_data(data, "test")
            run.assert_called_once_with("git", "add", "-A", cwd=data)

    def test_manual_index_recovery_only_registers_missing_release(self):
        from unittest.mock import patch
        from plan import digest
        from release import recover
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "index.json").write_text('{"schema":1,"releases":[],"master":[]}')
            release = {"tag": "ffmpeg-9.1-261207", "date": "2026-12-07", "variants": {}}
            commit = "a" * 40
            annotation = {"release": release, "batch": digest(release), "repository_commit": commit}
            with patch.dict("os.environ", {"GITHUB_REPOSITORY": "example/ffmpeg"}), \
                 patch("release.git", side_effect=[json.dumps(annotation), commit] * 2), \
                 patch("release.run"), patch("release.verify_remote"), patch("release.push_data") as push:
                recover(release["tag"], data)
                shard = data / "releases/9.1.json"
                original = shard.read_bytes()
                with self.assertRaisesRegex(ValueError, "Release already registered"):
                    recover(release["tag"], data)
                self.assertEqual(shard.read_bytes(), original)
                push.assert_called_once_with(data, release["tag"])

    def test_pr_publication_preserves_master_pin_and_build_date(self):
        from unittest.mock import patch
        import release
        pin = {"version": "9.2-dev-100", "ref": "a" * 40, "sha512": "b" * 128}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = plan(["master"], root, validation=True, pin_master=lambda: pin)[0]
            base, head, built, merged, tree = ("1" * 40, "2" * 40, "3" * 40, "4" * 40, "5" * 40)
            receipt = {"run": "123", "pr": 7, "commit": built, "tree": tree, "date": "2026-12-07",
                       "base": base, "head": head, "plan": entry}
            repo = "example/ffmpeg"
            event = {"workflow_run": {"id": 123, "run_attempt": 2, "name": "Validate", "event": "pull_request",
                                      "conclusion": "success", "head_repository": {"full_name": repo},
                                      "pull_requests": [{"number": 7, "head": {"sha": head}, "base": {"sha": base}}]}}
            identity = {row["slot"]: row["recipe_hash"] for row in entry["targets"]}
            with patch("release.git", return_value=tree), patch("pr.recipe_identity", return_value=identity):
                release.validate_pr_plan(receipt, 123, 7, base, head, "master", pin)
                with self.assertRaisesRegex(ValueError, "does not match"):
                    release.validate_pr_plan(receipt, 123, 7, base, head, "master", {**pin, "ref": "c" * 40})
                with patch.dict(entry["source"], {"ref": "c" * 40}):
                    with self.assertRaisesRegex(ValueError, "Master source pin differs"):
                        release.validate_pr_plan(receipt, 123, 7, base, head, "master", pin)
            def revision(*args):
                return {("rev-parse", "HEAD"): merged,
                        ("rev-list", "--parents", "-n", "1", merged): f"{merged} {base}",
                        ("rev-parse", "HEAD^{tree}"): tree}[args]
            with patch.dict("os.environ", {"GITHUB_REPOSITORY": repo}), \
                 patch("release.git", side_effect=revision), patch("pr.series_hash", return_value="series"), patch("release.run") as git_run, \
                 patch("release.publish") as publish:
                with patch.dict(entry["source"], {"sha512": "c" * 128}):
                    with self.assertRaisesRegex(ValueError, "source differs"):
                        release.publish_validated(receipt, root, root, root, event)
                publish.assert_not_called()
                release.publish_validated(receipt, root, root, root, event)
                git_run.assert_called_with("git", "merge-base", "--is-ancestor", merged, "origin/main")
                publish.assert_called_once_with(entry, root, "2026-12-07", root, root, commit=merged,
                                                build={"run": "123", "commit": built, "tree": tree}, build_run=123)
                release_record = release.release_record(entry, {}, "2026-12-07", "ffmpeg-master-261207", repo)
                self.assertEqual(release_record["version"], pin["version"])
                self.assertEqual(release_record["commit"], pin["ref"])

    def test_master_release_notes_use_pinned_source_and_reused_urls(self):
        from unittest.mock import patch
        from release import release_notes
        pin = "a" * 40
        variants = {}
        for arch in ("x64", "arm64", "x86", "arm"):
            for linkage in ("shared", "static"):
                for license_mode in ("lgpl", "gpl"):
                    slot = f"{arch}-windows-{linkage}-{license_mode}"
                    variants[slot] = {kind: {"url": "https://example.invalid/" + name}
                                      for kind, name in asset_names("master", slot, "2026-12-01").items()}
        release = {"tag": "ffmpeg-master-261207R2", "date": "2026-12-07",
                   "version": "9.2-dev-1", "commit": pin, "variants": variants,
                   "expires_at": "2027-01-06T09:00:00Z"}
        with patch.dict("os.environ", {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2"}):
            notes = release_notes(release, {"repository": "ffmpeg/ffmpeg", "ref": pin}, "example/ffmpeg")
        self.assertEqual(release_title(release), "FFmpeg 9.2-dev-1 - 2026-12-07 R2")
        self.assertIn(f"https://github.com/ffmpeg/ffmpeg/commit/{pin}", notes)
        self.assertIn("https://github.com/example/ffmpeg/actions/runs/123", notes)
        self.assertIn(variants["x64-windows-shared-lgpl"]["debug"]["url"], notes)
        self.assertEqual(notes.count("[Binary]("), 16)
        self.assertEqual(notes.count("[Debug]("), 8)

        self.assertIn("2027-01-06T09:00:00Z", notes)
        self.assertIn("Git tag will be preserved", notes)

    def test_release_rejects_incomplete_or_corrupt_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            (data / "index.json").write_text('{"schema":1,"releases":[],"master":[]}')
            entry = plan(["9.1"], data, force=True)[0]
            day = "2026-12-07"
            artifacts = root / "artifacts"
            for row in entry["targets"]:
                folder = artifacts / ("9.1-" + row["slot"])
                folder.mkdir(parents=True)
                record = {"format": 1, "date": day, "recipe_hash": row["recipe_hash"], "source_pin": entry["source"]}
                for kind, name in asset_names("9.1", row["slot"], day).items():
                    path = folder / name
                    path.write_bytes(b"test asset")
                    record[kind] = {"file": name, "size": path.stat().st_size, "sha256": file_hash(path)}
                (folder / "variant.json").write_text(json.dumps(record))
            variants = collect(entry, artifacts, day, root / "publication", "example/ffmpeg")
            self.assertEqual(len(variants), 16)
            release = {"tag": "ffmpeg-9.1-261207", "date": day, "variants": variants}
            register(data, "9.1", release)
            self.assertEqual(json.loads((data / "index.json").read_text())["releases"], ["9.1"])
            self.assertEqual(json.loads((data / "releases/9.1.json").read_text())["releases"], [release])
            entry["targets"].pop()
            with self.assertRaisesRegex(ValueError, "complete"):
                collect(entry, artifacts, day, root / "incomplete", "example/ffmpeg")
            entry = plan(["9.1"], data, force=True)[0]
            next(artifacts.rglob("*.zip")).write_bytes(b"corrupted")
            with self.assertRaisesRegex(ValueError, "Corrupt"):
                collect(entry, artifacts, day, root / "corrupt", "example/ffmpeg")


if __name__ == "__main__":
    unittest.main()

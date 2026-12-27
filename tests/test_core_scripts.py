"""Test the public behavior of the standalone build scripts."""
import hashlib
import io
import json
import os
import subprocess
import tarfile
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from generate import ROOT, generate, recipe, versions
from plan import plan, targets, maintained
from dependencies import generate_dependencies, cache_keys, dependencies


class CoreScripts(unittest.TestCase):
    def test_patch_validation_applies_ordered_series_and_filters_original_plan(self):
        import check_patches
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode="w:gz") as stream:
                data = b"first\n"
                member = tarfile.TarInfo("upstream/configure")
                member.size = len(data)
                stream.addfile(member, io.BytesIO(data))
            raw = archive.getvalue()
            source = {"repository": "ffmpeg/ffmpeg", "ref": "n9.1",
                      "sha512": hashlib.sha512(raw).hexdigest()}
            pin = {"version": "9.2-dev-1", "ref": "a" * 40, "sha512": source["sha512"]}
            stable = {"version": "9.1", "source": source, "pin": None, "jobs": [{"slot": "stable"}]}
            master = {"version": "master", "source": {**source, "ref": pin["ref"]}, "pin": pin,
                      "jobs": [{"slot": "master"}]}
            reused = {**stable, "version": "8.1.3", "jobs": []}
            plan_file, outputs = root / "plan.json", root / "outputs"
            plan_file.write_text(json.dumps([master, stable, reused]), encoding="utf-8")
            def generate_port(version, destination, pin):
                port = destination / "port"
                patches = port / "patches"
                patches.mkdir(parents=True)
                def write(name, before, after):
                    (patches / name).write_text(
                        f"diff --git a/configure b/configure\n--- a/configure\n+++ b/configure\n"
                        f"@@ -1 +1 @@\n-{before}\n+{after}\n", encoding="utf-8")
                write("000-first.patch", "first", "second")
                write("001-second.patch", "second" if version == "9.1" else "absent", "third")
                return port
            with patch.object(check_patches, "generate", side_effect=generate_port) as generate_call, \
                 patch.object(check_patches.urllib.request, "urlopen", side_effect=lambda *a, **k: io.BytesIO(raw)), \
                 patch.object(sys, "argv", ["check_patches", "--plan", str(plan_file), "--failures", str(root / "failures")]), \
                 patch.dict(os.environ, {"GITHUB_OUTPUT": str(outputs)}):
                self.assertEqual(check_patches.main(), 1)
                fields = dict(line.split("=", 1) for line in outputs.read_text().splitlines())
                self.assertEqual(json.loads(fields["matrix"]), [stable, reused])
                self.assertEqual(fields["patch_failure"], "true")
                self.assertEqual(generate_call.call_count, 2)
                folder = root / "failures/master"
                self.assertEqual(json.loads((folder / "pin.json").read_text()), pin)
                self.assertEqual(json.loads((folder / "failure.json").read_text())["patch"], "001-second.patch")
                self.assertIn("patch does not apply", (folder / "patch.log").read_text())
                self.assertFalse((root / "failures/9.1").exists())
                with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                    check_patches.check({**stable, "source": {**source, "sha512": "0" * 128}}, root / "bad-checksum")
                self.assertFalse((root / "bad-checksum").exists())

    def test_changed_patch_scope_uses_effective_recipes(self):
        import check_patches
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

            def write(path, content):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

            def commit():
                git("add", "--all")
                git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "test")
                return git("rev-parse", "HEAD")

            git("init", "-q")
            base_recipe = "source: {repo: ffmpeg/ffmpeg, ref: 'n${VERSION}'}\npatches: [shared.patch, other.patch]\n"
            write("ffmpeg/base.yaml", base_recipe)
            write("ffmpeg/8.1.yaml", "source: {sha512: a}\n")
            write("ffmpeg/8.1.1.yaml", "source: {sha512: b}\npatches: [isolated.patch]\n")
            write("ffmpeg/9.1.yaml", "source: {sha512: c}\n")
            write("ffmpeg/master.yaml", "source: {ref: master}\n")
            for name in ("shared", "other", "isolated", "unused"):
                write(f"patches/{name}.patch", "initial\n")
            names = ["8.1", "8.1.1", "9.1"]
            baseline = commit()
            with patch.object(check_patches, "ROOT", root), \
                 patch.object(check_patches, "versions", side_effect=lambda: names) as enumerate_versions, \
                 patch.object(check_patches, "source_entry", side_effect=lambda name: {"version": name}) as source_entry, \
                 patch.object(check_patches, "check", return_value=True) as check:
                write("README.md", "unrelated\n")
                head = commit()
                output = root / "outputs"
                with patch.object(sys, "argv", ["check_patches", "--changed", baseline, head,
                                                "--failures", str(root / "failures")]), \
                     patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                    self.assertEqual(check_patches.main(), 0)
                self.assertEqual(output.read_text().strip(), "patch_failure=false")
                enumerate_versions.assert_not_called()
                source_entry.assert_not_called()
                check.assert_not_called()
                output.unlink()
                write("ffmpeg/base.yaml", base_recipe + "build: {options: changed}\n")
                write("patches/unused.patch", "unused change\n")
                previous = commit()
                self.assertEqual(check_patches.changed_versions(baseline, previous), [])
                write("patches/shared.patch", "shared change\n")
                head = commit()
                expected = ["8.1", "9.1", "master"]
                self.assertEqual(check_patches.changed_versions(baseline, head), expected)
                with patch.object(sys, "argv", ["check_patches", "--changed", previous, head,
                                                "--failures", str(root / "failures")]), \
                     patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                    self.assertEqual(check_patches.main(), 0)
                self.assertEqual([call.args[0] for call in source_entry.call_args_list], expected)
                self.assertEqual([call.args[0]["version"] for call in check.call_args_list], expected)
                output.unlink()
                write("ffmpeg/8.1.yaml", "source: {sha512: a}\npatches: [other.patch, shared.patch]\n")
                previous, head = head, commit()
                self.assertEqual(check_patches.changed_versions(previous, head), ["8.1"])
                write("ffmpeg/8.1.1.yaml", "source: {sha512: d}\npatches: [isolated.patch]\n")
                write("ffmpeg/9.1.1.yaml", "source: {sha512: e}\n")
                names.append("9.1.1")
                previous, head = head, commit()
                self.assertEqual(check_patches.changed_versions(previous, head), ["8.1.1", "9.1.1"])
                (root / "patches/isolated.patch").unlink()
                previous, head = head, commit()
                self.assertEqual(check_patches.changed_versions(previous, head), ["8.1.1"])
                write("scripts/generate.py", "changed\n")
                previous, head = head, commit()
                self.assertEqual(check_patches.changed_versions(previous, head), [*names, "master"])
                write("scripts/check_patches.py", "changed\n")
                previous, head = head, commit()
                self.assertEqual(check_patches.changed_versions(previous, head), [*names, "master"])

    def test_workflow_push_only_validates_and_build_all_is_manual(self):
        import yaml
        workflows = ROOT / ".github/workflows"
        build_all = yaml.safe_load((workflows / "build-all.yml").read_text())
        self.assertEqual(set(build_all[True]), {"workflow_dispatch"})
        push = yaml.safe_load((workflows / "check-patches.yml").read_text())
        self.assertEqual(set(push[True]), {"push"})
        steps = push["jobs"]["check"]["steps"]
        self.assertFalse(any("setup-vcpkg" in step.get("uses", "") for step in steps))
        self.assertEqual(steps[0]["with"]["fetch-depth"], 0)
        check = next(s for s in steps if s.get("name") == "Check Patches")
        self.assertEqual(check["env"]["BASE"], "${{ github.event.before }}")
        self.assertIn('scripts/check_patches.py --changed "$BASE" "$GITHUB_SHA"', check["run"])
        validate = yaml.safe_load((workflows / "validate.yml").read_text())["jobs"]["validate"]["steps"]
        self.assertEqual(validate[0]["with"]["fetch-depth"], 0)
        check = next(s for s in validate if s.get("name") == "Check Patches")
        self.assertEqual(check["env"]["BASE"], "${{ github.event.pull_request.base.sha }}")
        self.assertIn('scripts/check_patches.py --changed "$env:BASE" "$env:GITHUB_SHA"', check["run"])
        build = yaml.safe_load((workflows / "build-release.yml").read_text())["jobs"]
        steps = build["plan"]["steps"]
        ids = [step.get("id") for step in steps]
        self.assertLess(ids.index("plan"), ids.index("patches"))
        self.assertEqual(build["plan"]["outputs"]["matrix"], "${{ steps.patches.outputs.matrix }}")
        self.assertIn("needs.plan.outputs.matrix != '[]'", build["seed"]["if"])
        self.assertIn("needs.plan.outputs.matrix != '[]'", build["build"]["if"])
        self.assertIn("!inputs.dry_run", build["seed"]["if"])
        self.assertNotIn("inputs.dry_run", build["build"]["if"])
        self.assertEqual(build["build"]["with"]["dry_run"], "${{ inputs.dry_run }}")
        self.assertNotIn("if", next(s for s in steps if s.get("name") == "Check Patches"))
        self.assertNotIn("dry_run", yaml.safe_load((workflows / "validate.yml").read_text())["jobs"]["build"]["with"])
        version = yaml.safe_load((workflows / "build-version.yml").read_text())
        self.assertIn("github.ref == 'refs/heads/main'", version["jobs"]["publish"]["if"])
        self.assertIn("github.event_name != 'pull_request'", version["jobs"]["publish"]["if"])
        self.assertIn("!inputs.dry_run", version["jobs"]["publish"]["if"])
        self.assertFalse(version[True]["workflow_call"]["inputs"]["dry_run"]["default"])
        build_steps = version["jobs"]["build"]["steps"]
        install = next(s for s in build_steps if s.get("name") == "Build FFmpeg")
        self.assertNotIn("if", install)
        self.assertEqual(install["env"]["DRY_RUN"], "${{ inputs.dry_run }}")
        self.assertIn("if ($env:DRY_RUN -eq 'true')", install["run"])
        self.assertIn("$options += '--dry-run'", install["run"])
        self.assertIn("@options", install["run"])
        package = next(s for s in build_steps if s.get("name") == "Test and package SDK")
        self.assertEqual(package["if"], "!inputs.dry_run")
        upload = next(s for s in build_steps if s.get("with", {}).get("path") == "Release/")
        self.assertEqual(upload["if"], "!inputs.dry_run")
        failure_logs = next(s for s in build_steps if s.get("with", {}).get("name", "").startswith("build-logs-"))
        self.assertEqual(failure_logs["if"], "failure()")
        heal = yaml.safe_load((workflows / "auto-heal.yml").read_text())
        self.assertIn("startsWith(github.event.workflow_run.display_title, 'Dry Run: ')", heal["jobs"]["collect"]["if"])
        self.assertIn("needs.collect.outputs.dry_run == 'false'", heal["jobs"]["deliver"]["if"])
        self.assertIn("!inputs.dry_run", heal["jobs"]["refresh"]["if"])
        self.assertEqual(set(heal[True]["workflow_dispatch"]["inputs"]), {"run", "dry_run"})
        repair_steps = heal["jobs"]["repair"]["steps"]
        check = next(s for s in repair_steps if s.get("name") == "Check repaired patches")
        self.assertNotIn("if", check)
        self.assertIn("from check_patches import check", check["run"])
        self.assertNotIn("if", next(s for s in repair_steps if s.get("uses") == "./.github/actions/setup-vcpkg"))
        self.assertFalse(any(s.get("uses") == "./.github/actions/setup-python" for s in repair_steps))
        self.assertTrue(all("dry_run" not in s.get("if", "") for s in repair_steps))
        agent = next(s for s in repair_steps if s.get("name") == "Repair in isolated native build environment")
        self.assertEqual(agent["env"]["DRY_RUN"], "${{ needs.collect.outputs.dry_run }}")
        self.assertIn("if ($env:DRY_RUN -eq 'true')", agent["run"])
        self.assertIn("$env:VCPKG_INSTALL_OPTIONS += ' --dry-run'", agent["run"])
        self.assertIn("pi --mode json --provider ffmpeg", agent["run"])
        self.assertIn("--thinking high", agent["run"])
        self.assertNotIn("--tools", agent["run"])
        self.assertEqual(agent["env"]["OPENAI_API_KEY"], "${{ secrets.OPENAI_API_KEY }}")
        self.assertEqual(agent["env"]["OPENAI_BASE_URL"], "${{ vars.OPENAI_BASE_URL }}")
        for job in ("audit", "merge"):
            review = next(s for s in heal["jobs"][job]["steps"] if "pi --print" in s.get("run", ""))
            self.assertIn("--provider ffmpeg", review["run"])
            self.assertIn("--thinking high", review["run"])
            self.assertNotIn("--tools", review["run"])
            self.assertIn('cat "$RUNNER_TEMP/', review["run"])
            self.assertEqual(review["env"]["OPENAI_API_KEY"], "${{ secrets.OPENAI_API_KEY }}")
            self.assertEqual(review["env"]["OPENAI_BASE_URL"], "${{ vars.OPENAI_BASE_URL }}")
        self.assertIn("'--evidence','Release/audit'", package["run"])
        self.assertEqual(build_steps[-1], upload)
        self.assertNotIn("overwrite", upload["with"])
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        self.assertEqual([s for s in build_steps if s.get("uses", "").startswith("actions/upload-artifact@")],
                         [failure_logs, upload])
        for name in ("auto-heal", "build-version", "build-release", "check-patches", "seed-setup"):
            workflow = (workflows / (name + ".yml")).read_text()
            self.assertNotIn("overwrite:", workflow)
            self.assertNotIn("GITHUB_RUN_ATTEMPT", workflow)
            for line in workflow.splitlines():
                if "run_attempt" in line:
                    self.assertRegex(line.strip(), r"^name: (repair-feedback|build-logs-|patch-failures)")
        for job, name in (("collect", "repair-input"), ("repair", "repair-candidate"),
                          ("audit", "repair-audit"), ("deliver", "repair-delivery")):
            step = heal["jobs"][job]["steps"][-1]
            self.assertEqual(step["with"]["name"], name)
            self.assertNotIn("overwrite", step["with"])
            self.assertEqual(step["with"]["if-no-files-found"], "error")
            self.assertNotIn("always()", step.get("if", ""))
            self.assertNotIn("failure()", step.get("if", ""))
        self.assertFalse(any(s.get("uses", "").startswith("actions/upload-artifact@")
                             for s in heal["jobs"]["merge"]["steps"]))


    def test_publish_only_after_validated_merge(self):
        import yaml
        heal = yaml.safe_load((ROOT / ".github/workflows/auto-heal.yml").read_text())["jobs"]
        self.assertIn("github.event_name == 'workflow_run'", heal["merge"]["if"])
        self.assertEqual(heal["publish"]["needs"], "merge")
        self.assertIn("needs.merge.result == 'success'", heal["publish"]["if"])
        self.assertIn("needs.merge.outputs.number != ''", heal["publish"]["if"])
        self.assertIn("github.ref == 'refs/heads/main'", heal["publish"]["if"])
        self.assertEqual(heal["publish"]["concurrency"]["group"], "data-branch")
        downloads = [s["with"] for s in heal["publish"]["steps"] if s.get("uses", "").startswith("actions/download-artifact@")]
        self.assertEqual([d["artifact-ids"] for d in downloads],
                         ["${{ needs.merge.outputs.plan_id }}", "${{ needs.merge.outputs.artifact_ids }}"])
        self.assertTrue(all(d["run-id"] == "${{ github.event.workflow_run.id }}" for d in downloads))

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
            from versions import predecessor
            self.assertEqual(predecessor("9.1.1", data), ("9.1", release["tag"]))
            for variant in variants.values():
                variant["note"] = "ordinary-notice"
            shard.write_text(json.dumps({"releases": [release]}))
            self.assertEqual(plan(["9.1"], data), [])
            self.assertEqual(predecessor("9.1.1", data), ("9.1", release["tag"]))
            variants.pop(next(iter(variants)))
            shard.write_text(json.dumps({"releases": [release]}))
            partial = plan(["9.1"], data)[0]
            self.assertEqual(len(partial["jobs"]), 1)
            self.assertEqual(len(partial["targets"]), 16)
            for row in partial["targets"]:
                if row["reuse"] is not None:
                    self.assertEqual(row["reuse"], {key: value for key, value in variants[row["slot"]].items()
                                                    if key != "note"})
            for variant in variants.values():
                del variant["note"]
            shard.write_text(json.dumps({"releases": [release]}))
            self.assertEqual(plan(["9.1"], data)[0], partial)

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

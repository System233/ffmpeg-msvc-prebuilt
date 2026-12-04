"""Project recipe planning and native cache integration."""
import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from ffbuild import ci
from ffbuild.recipe import rows_for, overlay_identity, tree_hash
from ffbuild.recipe_plan import workflow_plan, make_version_plan
from ffbuild.versions import generate_ports, ROOT
from ffbuild.targets import select_targets
from ffbuild.state import PublishedState
from ffbuild.planner import plan_builds
from ffbuild.dependency_cache import prepare_profiles
from ffbuild.master import recipe_snapshot

class RecipePlanning(unittest.TestCase):
    def test_no_pending_jobs_skips_seed_and_native_tools(self):
        from native_fixture import release_record
        from ffbuild.catalog import register_release
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            port,=generate_ports(["8.1.3"],output=root/"initial")
            rows=rows_for("8.1.3",port,targets=select_targets(arch="x64-windows"),date="2026-12-01")
            register_release(root/"data",[release_record(row) for row in rows])
            state=PublishedState(directory=root/"data")
            with patch("ffbuild.release_trigger.maintained_targets",return_value=["8.1.3"]), \
                 patch("ffbuild.recipe_plan.PublishedState",return_value=state), \
                 patch("ffbuild.recipe_plan.dependency_plan",side_effect=AssertionError("No seed on no-op")):
                result=workflow_plan({"GITHUB_RUN_ATTEMPT":"1","GITHUB_SHA":"a"*40,"GITHUB_REF":"refs/heads/ci",
                    "TARGET_ARCH":"x64-windows"}, {},destination=root/"plan")
            self.assertEqual([], result["matrix"])
            self.assertEqual([], result["seeds"])
            self.assertFalse((root/"plan"/"dependencies").exists())

    def test_one_pass_for_multiple_versions_and_recipe_scoped_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with patch("ffbuild.release_trigger.maintained_targets",return_value=["8.1.3","9.1"]), \
                 patch("ffvcpkg.command",side_effect=AssertionError("Offline planner invoked vcpkg")):
                result=workflow_plan({"GITHUB_RUN_ATTEMPT":"1","GITHUB_SHA":"a"*40,"GITHUB_REF":"refs/heads/ci",
                      "VALIDATION_ONLY":"true","TARGET_ARCH":"x64-windows"}, {},destination=root)
            self.assertEqual(2,len(result["matrix"]))
            self.assertEqual(["x64-windows"],[s["triplet"] for s in result["seeds"]])
            for row in result["matrix"]:
                self.assertEqual(4,len(row["jobs"]))
                self.assertTrue(all("recipe_hash" in j and "abi_hash" not in j for j in row["jobs"]))
                self.assertTrue((root/"versions"/row["version"]/"ffbuild-plan.json").is_file())
            self.assertTrue((root/"dependencies"/"ffmpeg-deps"/"vcpkg.json").is_file())

    def test_recipe_changes_only_on_project_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            port,=generate_ports(["8.1.3"],output=root)
            targets=select_targets(arch="x64-windows")
            def rows(overlays="a"*64, date="2026-12-01"):
                return rows_for("8.1.3",port,targets=targets,date=date,overlays=overlays)
            baseline=rows()
            self.assertEqual([j["recipe_hash"] for j in baseline],[j["recipe_hash"] for j in rows(date="2026-12-02")])
            self.assertEqual(4,len({j["recipe_hash"] for j in baseline}))
            self.assertNotEqual(baseline[0]["recipe_hash"],rows("b"*64)[0]["recipe_hash"])
            with (port/"portfile.cmake").open("a",encoding="utf-8") as stream:
                stream.write("\n# changed recipe\n")
            self.assertNotEqual(baseline[0]["recipe_hash"],rows()[0]["recipe_hash"])

    def test_validation_contract_change_invalidates_reuse_not_binary_recipe(self):
        from native_fixture import release_record
        from ffbuild.catalog import register_release
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            port, = generate_ports(["8.1.3"], output=root / "ports")
            targets = select_targets(arch="x64-windows")
            with patch("ffbuild.recipe.validation_identity", return_value="a"*64):
                original = rows_for("8.1.3", port, targets=targets, date="2026-12-01")
            with patch("ffbuild.recipe.validation_identity", return_value="b"*64):
                changed = rows_for("8.1.3", port, targets=targets, date="2026-12-02")
            self.assertEqual([r["recipe_hash"] for r in original],
                             [r["recipe_hash"] for r in changed])
            register_release(root/"data", [release_record(row) for row in original])
            state = PublishedState(directory=root/"data")
            self.assertEqual([], plan_builds({"schema":3,"jobs":original}, state=state)["jobs"])
            result = plan_builds({"schema":3,"jobs":changed}, state=state)
            self.assertEqual(4,len(result["jobs"]))
            self.assertEqual(changed,result["required"])
            self.assertEqual([],result["reuse"])

    def test_master_catalog_requires_full_source_pin(self):
        from native_fixture import release_record
        from ffbuild.catalog import register_release
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            pin={"ref":"n9.2-1-g"+ "a"*7,"commit":"a"*40,"sha512":"b"*128}
            request={"yaml":"master","date":"2026-12-01",**pin}
            state=PublishedState(directory=root/"data")
            plan,_=make_version_plan("master",request=request,targets=select_targets(arch="x64-windows"),
                state=state,force=True,destination=root/"ports",overlays="d"*64)
            rows=plan["required"]
            register_release(root/"data",[release_record(row) for row in rows])
            state.refresh()
            self.assertEqual([],plan_builds({"schema":3,"jobs":rows},state=state)["jobs"])
            changed=[dict(r,source_pin=dict(r["source_pin"],sha512="c"*128),sha512="c"*128) for r in rows]
            self.assertEqual(len(rows),len(plan_builds({"schema":3,"jobs":changed},state=state)["jobs"]))
            # A readable historical release without a pin is not a hit for a modern row.
            legacy=root/"legacy"
            register_release(legacy,[{k:v for k,v in release_record(r).items() if k!="source_pin"} for r in rows])
            self.assertEqual(len(rows),len(plan_builds({"schema":3,"jobs":rows},
                state=PublishedState(directory=legacy))["jobs"]))

    def test_required_partition_rejects_missing_duplicate_or_modified_rows(self):
        import copy
        from ffbuild.planner import require_coverage
        rows = [{"id":"a","validation_hash":"a"*64},{"id":"b","validation_hash":"b"*64}]
        plan = {"required":rows, "jobs":[rows[0]], "reuse":[{"job":rows[1]}]}
        require_coverage(plan)
        for mutate in (lambda p:p["jobs"].clear(),
                       lambda p:p["jobs"].append(p["required"][1]),
                       lambda p:p["jobs"].__setitem__(0,dict(rows[0],validation_hash="c"*64))):
            broken = copy.deepcopy(plan)
            mutate(broken)
            with self.assertRaises(ValueError):
                require_coverage(broken)

    def test_worker_rejects_different_validation_contract(self):
        with patch("ffbuild.recipe.validation_identity", return_value="a"*64):
            ci.verify_validation_identity({"validation_hash":"a"*64})
            with self.assertRaisesRegex(ValueError,"acceptance contract"):
                ci.verify_validation_identity({"validation_hash":"b"*64})

    def test_recipe_tree_hash_is_portable_across_checkout_platforms(self):
        from ffbuild.recipe import digest, file_hash
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for name in ("a.cmake", "Z.cmake", "CMakeLists.txt"):
                (root/name).write_bytes(b"line1\r\nline2\r\n")
            expected=digest([(name,file_hash(root/name)) for name in sorted(("a.cmake","Z.cmake","CMakeLists.txt"))])
            self.assertEqual(expected,tree_hash(root))
            (root/"Z.cmake").write_bytes(b"line1\nline2\n")
            self.assertEqual(expected,tree_hash(root))

    def test_master_recipe_noop_does_not_resolve_source(self):
        with tempfile.TemporaryDirectory() as directory:
            state=Mock()
            state.master_recipes_match.return_value=True
            resolve=Mock(side_effect=AssertionError("No upstream query on recipe no-op"))
            plan,_=make_version_plan("master",request={"date":"2026-12-01"}, targets=select_targets(arch="x64-windows"),
                state=state,force=False,destination=Path(directory),overlays="a"*64,automatic=True,master_resolver=resolve)
            self.assertEqual([],plan["jobs"])
            resolve.assert_not_called()

    def test_seed_installs_profiles_separately_without_probes(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with patch("ffbuild.dependency_cache.command",side_effect=lambda args,**kw:args), \
                 patch("ffbuild.dependency_cache.subprocess.run") as run:
                prepare_profiles(root/"ffmpeg-deps","x64-windows",["one","two"],cache=root/"cache",install_root=root/"install")
            calls=[c.args[0] for c in run.call_args_list]
            self.assertEqual(2,len(calls))
            self.assertEqual(["ffmpeg-deps[one]","ffmpeg-deps[two]"],[c[1] for c in calls])
            self.assertNotEqual(*[next(x for x in c if x.startswith("--x-install-root=")) for c in calls])
            self.assertTrue(all("--dry-run" not in c and "--only-binarycaching" not in c for c in calls))

    def test_cli_scan_and_plan_are_offline(self):
        from ffbuild.cli import main
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with patch("ffvcpkg.command",side_effect=AssertionError("Native probe")):
                main(["scan","8.1.3","--target-arch","x64-windows","--generated-root",str(root/"ports"),"--output",str(root/"recipes.json")])
                main(["plan","--recipe-file",str(root/"recipes.json"),"--force","--output",str(root/"plan.json")])
            self.assertEqual(4,len(json.loads((root/"plan.json").read_text())["jobs"]))

    def test_worker_package_gates_dry_run_before_sdk_upload(self):
        job={"port":"ffmpeg","triplet":"x64-windows"}
        with patch.dict(os.environ,{"VCPKG_ROOT":"root","FFBUILD_JOB":json.dumps(job)}), \
             patch("ffbuild.compliance.find_ffmpeg_source",return_value=Path("source")), \
             patch("ffbuild.package.package_job") as package, \
             patch("ffbuild.publication.publish") as publish:
            ci.worker_package()
            package.assert_called_once_with(Path("root/packages/ffmpeg_x64-windows"),job,Path("Release"),
                                         installed_root=Path("root/installed"),source_tree=Path("source"))
            publish.assert_called_once_with(artifacts_dir=Path("Release"),data_dir=Path("data"),dry_run=True)
            package.side_effect=RuntimeError("license violation")
            publish.reset_mock()
            with self.assertRaisesRegex(RuntimeError,"license violation"):
                ci.worker_package()
            publish.assert_not_called()

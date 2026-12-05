"""Project recipe planning and native cache integration."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from ffbuild import ci
from ffbuild.recipe import rows_for, overlay_identity, tree_hash
from ffbuild.recipe_plan import workflow_plan, make_version_plan
from ffbuild.versions import ROOT
from ffbuild.generation import generate_ports
from ffbuild.targets import select_targets, load_targets
from ffbuild.state import PublishedState
from ffbuild.planner import plan_builds, scheduled_rows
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
            register_release(root/"data",[release_record(row,count=len(rows)) for row in rows])
            state=PublishedState(directory=root/"data")
            with patch("ffbuild.recipe_plan.select_targets",return_value=select_targets(arch="x64-windows")), \
                 patch("ffbuild.release_trigger.maintained_targets",return_value=["8.1.3"]), \
                 patch("ffbuild.recipe_plan.PublishedState",return_value=state), \
                 patch("ffbuild.deps.dependency_plan",side_effect=AssertionError("No seed on no-op")):
                result=workflow_plan({"GITHUB_RUN_ATTEMPT":"1","GITHUB_SHA":"a"*40,"GITHUB_REF":"refs/heads/main","GITHUB_EVENT_NAME":"workflow_dispatch",
                    "GITHUB_REPOSITORY":"test/repo","GITHUB_WORKFLOW_REF":"test/repo/.github/workflows/build-all.yml@refs/heads/main"}, {},destination=root/"plan")
            self.assertEqual([], result["matrix"])
            self.assertEqual([], result["seeds"])
            self.assertFalse((root/"plan"/"dependencies").exists())

    def test_one_pass_for_multiple_versions_and_recipe_scoped_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with patch("ffbuild.recipe_plan.select_targets",return_value=select_targets(arch="x64-windows")), \
                 patch("ffbuild.release_trigger.maintained_targets",return_value=["8.1.3","9.1"]), \
                 patch("ffvcpkg.command",side_effect=AssertionError("Offline planner invoked vcpkg")):
                result=workflow_plan({"GITHUB_RUN_ATTEMPT":"1","GITHUB_SHA":"a"*40,"GITHUB_REF":"refs/heads/ci",
                      "VALIDATION_ONLY":"true","SKIP_PUBLISH":"true","GITHUB_EVENT_NAME":"workflow_dispatch",
                      "GITHUB_REPOSITORY":"test/repo","GITHUB_WORKFLOW_REF":"test/repo/.github/workflows/build-all.yml@refs/heads/ci"}, {},destination=root)
            self.assertEqual(2,len(result["matrix"]))
            self.assertEqual(["x64-windows"],[s["triplet"] for s in result["seeds"]])
            for row in result["matrix"]:
                self.assertEqual(4,len(row["jobs"]))
                seed, = result["seeds"]
                self.assertTrue(seed["key"].startswith(seed["prefix"]))
                self.assertTrue(result["download_key"].startswith(result["download_prefix"]))
                plan = json.loads((root/"versions"/row["version"]/"ffbuild-plan.json").read_text())
                self.assertEqual([{"id":identifier} for identifier in plan["jobs"]],row["jobs"])
                self.assertFalse({"seed_keys","download_key","download_deps"} & plan["request"].keys())
                for job in scheduled_rows(plan):
                    loaded,cache = ci.worker_context(root,row["version"],job["id"],1,"a"*40)
                    self.assertEqual(job,loaded)
                    self.assertTrue("recipe_hash" in loaded and "abi_hash" not in loaded)
                    self.assertEqual((seed["key"],seed["prefix"]),(cache["seed_key"],cache["seed_prefix"]))
                identifier = row["jobs"][0]["id"]
                for args in ((row["version"],"unknown",1,"a"*40),
                             (row["version"],identifier,2,"a"*40),
                             (row["version"],identifier,1,"b"*40)):
                    with self.assertRaises(ValueError):
                        ci.worker_context(root,*args)
            self.assertTrue((root/"dependencies"/"ffmpeg-deps"/"vcpkg.json").is_file())
            first = result["matrix"][0]
            identifier = first["jobs"][0]["id"]
            original = ci.worker_context
            env = {"TARGET_VERSION":first["version"],"TARGET_ID":identifier,
                   "PLAN_ATTEMPT":"1","GITHUB_SHA":"a"*40,
                   "GITHUB_ENV":str(root/"env"),"GITHUB_OUTPUT":str(root/"outputs")}
            with patch.dict(os.environ,env),patch("ffbuild.ci.worker_context",
                    side_effect=lambda _,*args: original(root,*args)):
                ci.main(["worker-context"])
            emitted = dict(line.split("=",1) for line in (root/"env").read_text().splitlines())
            job, cache = original(root,first["version"],identifier,1,"a"*40)
            self.assertEqual({"FFBUILD_JOB":job},{k:json.loads(v) for k,v in emitted.items()})
            outputs = dict(line.split("=",1) for line in (root/"outputs").read_text().splitlines())
            self.assertEqual({"triplet":job["triplet"],"linkage":job["linkage"],**cache},outputs)
            # Even the single authoritative target cannot override the recipe.
            planfile=root/"versions"/first["version"]/"ffbuild-plan.json"
            saved=planfile.read_text()
            altered=json.loads(saved)
            for target in altered["required"]:
                if target["id"] == identifier:
                    target["package"]="ffmpeg[base]"
            planfile.write_text(json.dumps(altered))
            with self.assertRaisesRegex(ValueError,"recipe Feature closure"):
                original(root,first["version"],identifier,1,"a"*40)
            planfile.write_text(saved)
            file = root/"dependencies/seed.json"
            seed_plan = json.loads(file.read_text())
            seed_plan["seeds"] = []
            file.write_text(json.dumps(seed_plan))
            with self.assertRaisesRegex(ValueError,"dependency cache"):
                original(root,first["version"],identifier,1,"a"*40)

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

    def test_triplet_declaration_is_direct_recipe_input_without_abi_settings(self):
        import hashlib
        from ffbuild.recipe import overlay_identity
        from native_fixture import release_record
        from ffbuild.catalog import register_release
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            port, = generate_ports(["8.1.3"], output=root/"ports")
            targets = load_targets()
            def rows():
                return rows_for("8.1.3",port,targets=targets,date="2026-12-01")
            baseline = rows()
            for row in baseline:
                data = {"port":tree_hash(port), "overlays":overlay_identity(),
                        "features":row["package"].split("[",1)[1][:-1].split(","),
                        "triplet":{"name":row["triplet"],"content":(ROOT/"triplets"/
                            (row["triplet"]+".cmake")).read_text(encoding="utf-8")}}
                calculated=hashlib.sha256(json.dumps(data,ensure_ascii=False,sort_keys=True,
                    separators=(",",":")).encode("utf-8")).hexdigest()
                self.assertEqual(calculated,row["recipe_hash"])
            register_release(root/"data",[release_record(r,count=len(baseline)) for r in baseline])
            state = PublishedState(directory=root/"data")
            with patch.dict(os.environ,{"ARM_WINDOWS_SDK":"10.0.99999.0",
                    "VCPKG_INSTALL_OPTIONS":"--unrelated-abi-option",
                    "VCPKG_FORCE_DOWNLOADED_BINARIES":"0"}):
                self.assertEqual(baseline,rows())
                self.assertEqual([],plan_builds({"schema":3,"jobs":rows()},state=state)["jobs"])
            original = Path.read_text
            selected = ROOT/"triplets/arm-windows.cmake"
            def changed(path,*args,**kwargs):
                value=original(path,*args,**kwargs)
                return value+"\n# changed triplet\n" if path==selected else value
            with patch.object(Path,"read_text",changed):
                actual=rows()
            self.assertEqual(4,len([r for r in actual if r not in baseline]))
            self.assertTrue(all(r["triplet"]=="arm-windows" for r in actual if r not in baseline))
            self.assertEqual(4,len(plan_builds({"schema":3,"jobs":actual},state=state)["jobs"]))

    def test_master_symbolic_recipe_is_independent_of_real_source_version(self):
        from ffbuild.acceptance import target_identity
        from ffbuild.spec import resolve_features
        from ffbuild.versions import config
        from ffbuild.master import snapshot
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            placeholder=recipe_snapshot()
            self.assertEqual("master",placeholder["ref"])
            port,=generate_ports(["master"],output=root/"canonical",master=placeholder)
            manifest=json.loads((port/"vcpkg.json").read_text(encoding="utf-8"))
            self.assertEqual("master",manifest["version-string"])
            self.assertNotIn("version",manifest)
            self.assertIn('set(FFMPEG_VERSION "master")',(port/"portfile.cmake").read_text(encoding="utf-8"))
            targets=select_targets(arch="x64-windows")
            symbolic=rows_for("master",port,targets=targets,date="2026-12-01",snapshot=placeholder)
            self.assertTrue(all(r["version"]=="master" for r in symbolic))
            with self.assertRaisesRegex(ValueError,"Recipe-only Master"):
                plan_builds({"schema":3,"jobs":symbolic},state=Mock(),force=True)
            with self.assertRaises(ValueError):
                snapshot(placeholder)
            state=PublishedState(directory=root/"empty")
            real=[]
            for number,pin in enumerate((
                    {"ref":"n9.1-1-gaaaaaaa","commit":"a"*40,"sha512":"b"*128},
                    {"ref":"n42.7-99-gccccccc","commit":"c"*40,"sha512":"d"*128})):
                plan,actual=make_version_plan("master",request={"date":"2026-12-01",**pin},
                    targets=targets,state=state,force=True,destination=root/str(number),
                    overlays=overlay_identity())
                self.assertEqual([r["recipe_hash"] for r in symbolic],
                                 [r["recipe_hash"] for r in plan["required"]])
                self.assertEqual(pin["ref"].removeprefix("n"),
                    json.loads((actual/"vcpkg.json").read_text(encoding="utf-8"))["version"])
                self.assertEqual(set(resolve_features(config("master"),pin["ref"].removeprefix("n").split("-",1)[0]).definitions),
                    set(json.loads((actual/"vcpkg.json").read_text(encoding="utf-8"))["features"]))
                real.append(plan["required"])
            self.assertNotEqual(target_identity(real[0][0]),target_identity(real[1][0]))
            # Seed declaration and the offline master scan never resolve HEAD.
            from ffbuild.cli import main
            with patch("ffbuild.master.master_metadata",side_effect=AssertionError("unexpected upstream lookup")):
                main(["scan","master","--target-arch","x64-windows","--generated-root",
                      str(root/"scan-ports"),"--output",str(root/"scan.json")])
            self.assertEqual([r["recipe_hash"] for r in symbolic],
                [r["recipe_hash"] for r in json.loads((root/"scan.json").read_text())["jobs"]])

    def test_ci_and_tester_implementation_do_not_change_recipe_or_schedule_rebuild(self):
        from native_fixture import release_record
        from ffbuild.catalog import register_release
        from ffbuild.recipe import file_hash
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            port, = generate_ports(["8.1.3"], output=root / "ports")
            targets = select_targets(arch="x64-windows")
            def rows():
                return rows_for("8.1.3",port,targets=targets,date="2026-12-01")
            original = rows()
            register_release(root/"data", [release_record(row,count=len(original)) for row in original])
            state = PublishedState(directory=root/"data")
            for relative in (".github/workflows/build-version.yml",
                             ".github/actions/build-plan/action.yml",
                             "scripts/ffbuild/sdk_validation.py",
                             "scripts/ffbuild/recipe_plan.py",
                             "ports/ffmpeg-tester/CMakeLists.txt",
                             "ports/ffmpeg-tester/vcpkg.json",
                             "tests/test_sdk_validation.py"):
                def changed(path):
                    return "f"*64 if path.is_relative_to(ROOT) and path.relative_to(ROOT).as_posix()==relative else file_hash(path)
                with self.subTest(path=relative), patch("ffbuild.recipe.file_hash",side_effect=changed):
                    actual = rows()
                    self.assertEqual(original,actual)
                    self.assertEqual([],plan_builds({"schema":3,"jobs":actual},state=state)["jobs"])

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
            register_release(root/"data",[release_record(row,count=len(rows)) for row in rows])
            state.refresh()
            self.assertEqual([],plan_builds({"schema":3,"jobs":rows},state=state)["jobs"])
            changed=[dict(r,source_pin=dict(r["source_pin"],sha512="c"*128)) for r in rows]
            self.assertEqual(len(rows),len(plan_builds({"schema":3,"jobs":changed},state=state)["jobs"]))
            # A readable historical release without a pin is not a hit for a modern row.
            legacy=root/"legacy"
            register_release(legacy,[{k:v for k,v in release_record(r,count=len(rows)).items() if k!="source_pin"} for r in rows])
            self.assertEqual(len(rows),len(plan_builds({"schema":3,"jobs":rows},
                state=PublishedState(directory=legacy))["jobs"]))

    def test_target_contract_and_plan_date_reject_inconsistent_inputs(self):
        from ffbuild.targets import require_recipe_target
        from ffbuild.recipe import VersionRecipe
        from ffbuild.planner import plan_file, read_version_plan
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            rows,_=VersionRecipe("8.1.3",root).materialize(
                targets=select_targets(arch="x64-windows"),date="2026-12-05")
            row=rows[0]
            require_recipe_target(row)
            for change in ({"id":"wrong"},{"package":"ffmpeg[not-present]"},{"features":[]},
                           {"extra":True},{"license":"nonfree"},{"requested_features":[]},
                           {"source_version":"0.0"},{"linkage":"static" if row["linkage"]=="shared" else "shared"}):
                with self.subTest(change=change),self.assertRaises(ValueError):
                    require_recipe_target(dict(row,**change))
            missing=dict(row)
            missing.pop("features")
            with self.assertRaises(ValueError):
                require_recipe_target(missing)
            plan=plan_builds({"schema":3,"jobs":rows},state=PublishedState(directory=root/"data"),force=True)
            plan["request"]={"yaml":"8.1.3","date":"2026-12-05","plan_attempt":1}
            file=plan_file(root,"8.1.3")
            file.parent.mkdir(parents=True)
            file.write_text(json.dumps(plan))
            self.assertEqual(plan,read_version_plan(root,"8.1.3",1))
            plan["release_date"]="2026-12-04"
            file.write_text(json.dumps(plan))
            with self.assertRaisesRegex(ValueError,"Plan date"):
                read_version_plan(root,"8.1.3",1)
            del plan["release_date"]
            plan["request"]["date"]="2026-12-04"
            file.write_text(json.dumps(plan))
            with self.assertRaisesRegex(ValueError,"requested version or date"):
                read_version_plan(root,"8.1.3",1)

    def test_master_request_binds_describe_and_source_pin(self):
        from ffbuild.recipe import VersionRecipe
        from ffbuild.planner import require_request_targets
        pin={"ref":"n9.1-12-gaaaaaaa","commit":"a"*40,"sha512":"b"*128}
        with tempfile.TemporaryDirectory() as tmp:
            rows,_=VersionRecipe("master",Path(tmp)).materialize(
                targets=select_targets(arch="x64-windows"),date="2026-12-05",snapshot=pin)
            request=dict(pin,yaml="master",date="2026-12-05")
            require_request_targets(request,rows)
            for change in ({"date":"2026-12-04"},{"sha512":"c"*128},
                           {"commit":"d"*40},{"ref":"n9.1-13-gaaaaaaa"}):
                with self.subTest(change=change),self.assertRaises(ValueError):
                    require_request_targets(dict(request,**change),rows)

    def test_dependency_cache_namespace_rejects_foreign_tag_triplet_and_suffix(self):
        from ffbuild.dependency_cache import worker_cache
        from ffbuild.deps import cache_prefix
        from ffbuild.targets import ci_setting
        import copy
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            tag=ci_setting("VCPKG_TAG")
            triplet="x64-windows"
            prefix=cache_prefix(tag,triplet)
            download=cache_prefix(tag)
            plan={"download_key":download+"a"*16,"download_prefix":download,
                  "seeds":[{"triplet":triplet,"key":prefix+"b"*16,"prefix":prefix}]}
            file=root/"seed.json"
            file.write_text(json.dumps(plan))
            self.assertEqual(prefix,worker_cache(root,triplet)["seed_prefix"])
            for invalid in (cache_prefix("1900.01.01",triplet),cache_prefix(tag,"arm64-windows"),prefix):
                altered=copy.deepcopy(plan)
                altered["seeds"][0].update(prefix=invalid,key=invalid+"short" if invalid==prefix else invalid+"b"*16)
                file.write_text(json.dumps(altered))
                with self.assertRaisesRegex(ValueError,"cache identity"):
                    worker_cache(root,triplet)

    def test_required_partition_rejects_missing_duplicate_or_modified_rows(self):
        import copy
        from ffbuild.planner import require_coverage
        rows = [{"id":"a","recipe_hash":"a"*64},{"id":"b","recipe_hash":"b"*64}]
        plan = {"required":rows, "jobs":["a"], "reuse":[{"id":"b","record":{}}]}
        require_coverage(plan)
        for mutate in (lambda p:p["jobs"].clear(),
                       lambda p:p["jobs"].append("b"),
                       lambda p:p["jobs"].__setitem__(0,"unknown"),
                       lambda p:p.pop("required"),
                       lambda p:p["reuse"][0].update(worker={}),
                       lambda p:p["reuse"][0].pop("record")):
            broken = copy.deepcopy(plan)
            mutate(broken)
            with self.assertRaises(ValueError):
                require_coverage(broken)

    def test_plan_serializes_each_target_once_and_rejects_old_object_references(self):
        from ffbuild.planner import require_coverage, reuse_rows
        from ffbuild.worker_reuse import apply_reuse
        from ffbuild.acceptance import target_identity
        from ffbuild.recipe import VersionRecipe
        import copy
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            rows,_=VersionRecipe("8.1.3",root).materialize(
                targets=select_targets(arch="x64-windows"),date="2026-12-05")
            plan=plan_builds({"schema":3,"jobs":rows},force=True,
                             state=PublishedState(directory=root/"data"))
            row=rows[0]
            identity=target_identity(row)
            apply_reuse(plan,{identity:{"record":{"target":identity,"variant":row["id"]},
                                       "release_date":row["release_date"]}})
            self.assertEqual(rows,plan["required"])
            self.assertEqual([r["id"] for r in rows[1:]],plan["jobs"])
            self.assertEqual({"id","worker"},set(plan["reuse"][0]))
            serialized=json.dumps(plan,separators=(",",":"))
            restored=json.loads(serialized)
            require_coverage(restored)
            self.assertEqual(rows[1:],scheduled_rows(restored))
            self.assertEqual(row,reuse_rows(restored)[0]["job"])
            old=copy.deepcopy(restored)
            old["jobs"]=rows[1:]
            old["reuse"]=reuse_rows(restored)
            self.assertLess(len(serialized),len(json.dumps(old,separators=(",",":")))*0.65)
            with self.assertRaises(ValueError):
                require_coverage(old)
            with self.assertRaisesRegex(ValueError,"Duplicate required"):
                plan_builds({"schema":3,"jobs":[row,row]},force=True,
                            state=PublishedState(directory=root/"data"))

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
        from native_fixture import scan_fixture
        job=scan_fixture(version="8.1.3",targets=select_targets(arch="x64-windows"))["jobs"][0]
        with patch.dict(os.environ,{"VCPKG_ROOT":"root","FFBUILD_JOB":json.dumps(job)}), \
             patch("ffbuild.compliance.find_ffmpeg_source",return_value=Path("source")), \
             patch("ffbuild.package.package_job") as package, \
             patch("ffbuild.distribution.prepare_batch") as prepare:
            ci.worker_package()
            package.assert_called_once_with(Path("root/packages/ffmpeg_x64-windows"),job,Path("Release"),
                                         installed_root=Path("root/installed"),source_tree=Path("source"))
            prepare.assert_called_once_with(Path("Release"))
            package.side_effect=RuntimeError("license violation")
            prepare.reset_mock()
            with self.assertRaisesRegex(RuntimeError,"license violation"):
                ci.worker_package()
            prepare.assert_not_called()

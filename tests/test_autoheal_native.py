"""Representative validation and cross-architecture binary checks."""
import hashlib
import os
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from ffbuild.autoheal import build


def plan(*rows):
    return {"diagnostics": [{"job_id": i+1, "build_plan": {"triplet": t, "license": l, "linkage": k}}
                             for i, (t,l,k) in enumerate(rows)]}


def check(spec, *jobs):
    return {"spec": spec, "jobs": list(jobs), "reason": "same failure"}


def consumer_evidence(modules=None, *, linkage="shared", runtime="passed"):
    modules = modules or ("avcodec", "avdevice", "avfilter", "avformat", "avutil", "swresample", "swscale")
    result = []
    for cfg in ("release", "debug"):
        for mode in ("config", "module", "legacy", "pkgconfig", "component"):
            names = ["check-full", "check-full-cpp"]
            if mode == "component":
                names = ["check-component-avformat"]
            elif mode != "legacy":
                names += ["check-" + m for m in modules]
            if mode == "config" and linkage == "shared":
                names += ["check-crt-" + lang + "-" + crt for lang in ("c", "cpp") for crt in ("mt", "md")]
            for name in names:
                result.append({"id": f"installed.{mode}.{cfg}.{name}", "configure": "passed",
                               "compile_link": "passed", "runtime": runtime,
                               **({"reason": "host_architecture_incompatible"} if runtime == "skipped" else {})})
    return result


def pe(path, machine):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = bytearray(128)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 60, 64)
    data[64:68] = b"PE\0\0"
    struct.pack_into("<H", data, 68, machine)
    path.write_bytes(data)


def archive(path, machine):
    path.parent.mkdir(parents=True, exist_ok=True)
    header = b"object.obj/".ljust(16) + b"0".ljust(12) + b"0".ljust(6) + b"0".ljust(6) + b"0".ljust(8) + b"8".ljust(10) + b"`\n"
    path.write_bytes(b"!<arch>\n" + header + struct.pack("<H", machine) + bytes(6))


class NativeValidation(unittest.TestCase):



    def test_cross_arch_and_native_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installed, trees, packages = root/"installed",root/"buildtrees",root/"packages"
            triplet = "arm64-windows"
            prefix = installed/triplet
            machine = 0xaa64
            libs = ["avutil","avcodec","avformat","avdevice","avfilter","swresample","swscale"]
            names = {"check-full.exe", "check-full-cpp.exe"} | {f"check-{lib}.exe" for lib in libs}
            for config, suffix in ((prefix,"rel"),(prefix/"debug","dbg")):
                for lib in libs:
                    archive(config/"lib"/(lib+".lib"),machine)
                    pc = config/"lib/pkgconfig"/("lib"+lib+".pc")
                    pc.parent.mkdir(parents=True,exist_ok=True)
                    pc.touch()
                    pe(config/"bin"/(lib+"-1.dll"),machine)
                for name in names:
                    pe(trees/"ffmpeg-tester"/f"{triplet}-{suffix}"/name,machine)
            pe(prefix/"tools/ffmpeg/ffmpeg.exe",machine)
            job = {"yaml":"8.1.3","triplet":triplet,"package":"ffmpeg[base]","features":["ffmpeg"],
                   "license":"lgpl","linkage":"shared"}
            package=packages/f"ffmpeg_{triplet}"
            package.mkdir(parents=True)
            (package/"CONTROL").write_text("Package: ffmpeg\nVersion: 8.1.3\nPort-Version: 0\n\nFeature: ffmpeg\n")
            (package/"BUILD_INFO").write_text("LibraryLinkage: dynamic\n")
            with mock.patch.object(build,"_layout_paths",return_value=(installed,trees,packages)), \
                 mock.patch.object(build,"can_execute",return_value=False), \
                 mock.patch.object(build,"validate_installed",
                     side_effect=lambda *a, **kw: consumer_evidence(
                         libs, linkage=kw["linkage"], runtime="passed" if build.can_execute(triplet) else "skipped")) as sdk, \
                 mock.patch.object(build,"_run") as run:
                result=build.verify_outputs(job)
                self.assertEqual("skipped",result["runtime"]["status"])
                self.assertEqual({"release":9,"debug":9},result["tester_targets"])
                self.assertEqual(68, len(result["consumer_cases"]))
                sdk.assert_called_once()
                run.assert_not_called()
                (package/"BUILD_INFO").write_text("LibraryLinkage: unknown\n")
                with self.assertRaisesRegex(build.BuildFailure,"Invalid LibraryLinkage"):
                    build.verify_outputs(job)
                (package/"BUILD_INFO").write_text("LibraryLinkage: dynamic\n")
                pe(prefix/"bin/avcodec-1.dll",0x8664)
                with self.assertRaisesRegex(build.BuildFailure,"architecture mismatch"):
                    build.verify_outputs(job)
                pe(prefix/"bin/avcodec-1.dll",machine)
                with mock.patch.object(build,"can_execute",return_value=True), mock.patch.object(build,"job_dir",return_value=root), mock.patch("ffbuild.sdk_validation._runtime_env",return_value={}):
                    result=build.verify_outputs(job)
                    self.assertEqual(18,result["runtime"]["tester_executions"])
                    self.assertEqual(19,run.call_count)
                for selected, suffix in ((prefix, "rel"), (prefix / "debug", "dbg")):
                    for lib in ("postproc", "avresample"):
                        archive(selected / "lib" / (lib + ".lib"), machine)
                        pe(selected / "bin" / (lib + "-1.dll"), machine)
                        pc = selected / "lib/pkgconfig" / f"lib{lib}.pc"
                        pc.touch()
                        pe(trees / "ffmpeg-tester" / f"{triplet}-{suffix}" /
                           f"check-{lib}.exe", machine)
                libs.extend(("postproc", "avresample"))
                result = build.verify_outputs(job)
                self.assertEqual({"release": 11, "debug": 11}, result["tester_targets"])


    def test_native_workspace_isolation_and_recipe_bound_retest(self):
        """Run real directory management with the native compiler boundary simulated."""
        spec = "ffmpeg[all-gpl]:x64-windows"
        static = "ffmpeg[all-gpl,static]:x64-windows"
        versions = ("7.1.5","8.1.3")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = {"base_sha":"a"*40,"targets":{
                v:{"target_yaml":v,"base_sha":"a"*40,"triplets":["x64-windows"]}
                for v in versions}}
            current = {"tree":"b"*40,"changed":False}
            calls = []
            def job_for(value, data):
                selected = build.parse_spec(value)
                return {"yaml":data["target_yaml"],"package":selected.package,"triplet":selected.triplet,
                        "linkage":"static" if "static" in selected.roots else "shared"}
            def install(job, *, paths, **kw):
                calls.append((job["yaml"],job["package"],tuple(paths)))
                installed,trees,packages=build._layout_paths(job)
                for directory in (installed,trees,packages):
                    directory.mkdir(parents=True,exist_ok=True)
                    (directory/"sentinel").write_text(job["yaml"]+job["package"],encoding="utf-8")
            def verify(job):
                return {"spec":build.spec_string(job["package"],job["triplet"]),
                        "ffmpeg_build":"passed","consumer_compile_link":"passed","binary_inspection":"passed"}
            def identity(job,port):
                return job["yaml"]+job["package"]+("-changed" if current["changed"] and job["yaml"]=="7.1.5" else "")
            with mock.patch.object(build,"runtime_dir",return_value=root), \
                 mock.patch.object(build,"context",return_value=workspace), \
                 mock.patch.object(build,"job_for",side_effect=job_for), \
                 mock.patch.object(build,"prepare_port",return_value=root/"port"), \
                 mock.patch.object(build,"candidate_tree",side_effect=lambda _:current["tree"]), \
                 mock.patch.object(build,"feedback_identity",side_effect=identity), \
                 mock.patch.object(build,"build_env",return_value={}), \
                 mock.patch.object(build,"install_target",side_effect=install), \
                 mock.patch.object(build,"verify_outputs",side_effect=verify):
                build.build(versions[0],spec)
                build.build(versions[1],spec)
                build.build(versions[0],static)
                dirs=[build.target_dir(v,s) for v,s in ((versions[0],spec),(versions[1],spec),(versions[0],static))]
                self.assertEqual(3,len(set(dirs)))
                for d in dirs:
                    for n in ("installed","buildtrees","packages"):
                        self.assertTrue((d/n/"sentinel").is_file())
                self.assertEqual(3,len({paths for _,_,paths in calls}))
                (dirs[1]/"installed/keep").touch()
                (dirs[2]/"packages/keep").touch()
                (dirs[0]/"installed/remove").touch()
                build.build(versions[0],spec,clean=True)
                self.assertFalse((dirs[0]/"installed/remove").exists())
                self.assertTrue((dirs[1]/"installed/keep").is_file())
                self.assertTrue((dirs[2]/"packages/keep").is_file())
                # A different version's commit changes the Git tree without
                # changing this target's generated native recipe.
                current["tree"]="c"*40
                self.assertEqual("b"*40,build.successful_feedback(versions[1],workspace)[0]["tree"])
                self.assertEqual("c"*40,build.test(versions[1],spec,rebuild_tester=False)["tree"])
                current["changed"]=True
                with self.assertRaisesRegex(ValueError,"No successful"):
                    build.successful_feedback(versions[0],workspace)
                with self.assertRaisesRegex(build.BuildFailure,"current candidate"):
                    build.test(versions[0],spec,rebuild_tester=False)
                self.assertEqual(2,len(build.results(versions[0])))
                self.assertEqual(1,len(build.results(versions[1])))
                with self.assertRaisesRegex(ValueError,"not authorized"):
                    build.build("9.1",spec)
                with self.assertRaises(ValueError):
                    build.target_dir("../escape",spec)
                self.assertFalse((root/"active-spec.txt").exists())

    def test_prepare_multiple_versions_shares_exact_ci_dependency_plan(self):
        from ffbuild.autoheal import repair
        from ffbuild.deps import global_dependency_plan
        from ffbuild.targets import ci_setting
        from ffbuild.port import ffmpeg_port_name
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            sha="a"*40
            workspace={"base_sha":sha,"targets":{
                "7.1.5":{"base_sha":sha,"allow_new":False,"target_yaml":"7.1.5","triplets":["x64-windows"],
                         "source_snapshot":{"vcpkg_tag":ci_setting("VCPKG_TAG")}},
                "8.1.3":{"base_sha":sha,"allow_new":False,"target_yaml":"8.1.3","triplets":["arm64-windows","x64-windows"],
                         "source_snapshot":{"vcpkg_tag":ci_setting("VCPKG_TAG")}}}}
            old=Path.cwd()
            try:
                os.chdir(root)
                with mock.patch.object(build,"runtime_dir",return_value=root/"runtime"), \
                     mock.patch.object(repair,"git_text",return_value=sha):
                    prepared=repair.prepare_workspace(workspace)
                    self.assertEqual(["arm64-windows","x64-windows"],[s["triplet"] for s in json.loads(prepared["seeds"])])
                    ports={v:root/"runtime/ports"/ffmpeg_port_name(v) for v in workspace["targets"]}
                    self.assertEqual(2,len(set(ports.values())))
                    for port in ports.values():
                        self.assertEqual("ffmpeg",json.loads((port/"vcpkg.json").read_text())["name"])
                    ci=global_dependency_plan(ports,root/"ci")
                    self.assertEqual(ci["download_key"],prepared["download_key"])
                    self.assertEqual(ci["download_prefix"],prepared["download_prefix"])
                    self.assertEqual([s for s in ci["seeds"] if s["triplet"] in
                                      ("arm64-windows","x64-windows")],json.loads(prepared["seeds"]))
                    self.assertEqual({v:build.contract(port) for v,port in ports.items()},
                                     json.loads((root/"runtime/contract.json").read_text()))
                    self.assertEqual(workspace,json.loads((root/"agent_context.json").read_text()))
                    # Context and contract digests bind the entire authorized set.
                    with mock.patch.object(build,"ROOT",root), mock.patch.dict(os.environ,{
                        "FFBUILD_REPAIR_BASE":sha,
                        "FFBUILD_REPAIR_CONTEXT_SHA256":prepared["context_sha256"],
                        "FFBUILD_REPAIR_CONTRACT_SHA256":prepared["contract_sha256"]}):
                        self.assertEqual(workspace,build.context())
                        (root/"agent_context.json").write_text("{}")
                        with self.assertRaisesRegex(ValueError,"context was modified"):
                            build.context()
                    with mock.patch.object(build,"prefetch_source") as source, \
                         mock.patch.object(build,"generate_ports",side_effect=AssertionError("Repeated Port generation")), \
                         mock.patch.object(build,"check_worktree"), \
                         mock.patch.object(build,"bindings",return_value={"context_sha256":"fixture","contract_sha256":prepared["contract_sha256"]}):
                        build.preflight(workspace)
                    self.assertEqual(2,source.call_count)
            finally:
                os.chdir(old)

    def test_invalid_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/"bad"
            file.write_bytes(b"MZ")
            with self.assertRaises(ValueError):
                build.pe_machine(file)
            file.write_bytes(b"!<arch>\n")
            with self.assertRaises(ValueError):
                build.coff_archive_machines(file)

    def test_pinned_source_preparation_and_cache_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = b"verified source"
            digest = hashlib.sha512(payload).hexdigest()
            archive_path = root/"downloads/ffmpeg-ffmpeg-n8.1.1.tar.gz"
            archive_path.parent.mkdir()
            archive_path.write_bytes(payload)
            data = {"target_yaml":"8.1.1"}
            with mock.patch.dict(os.environ, {"VCPKG_ROOT":str(root), "FFBUILD_CACHE_DIR":str(root/"cache")}), \
                 mock.patch.object(build,"config",return_value={"source":{"ref":"n${VERSION}","sha512":digest}}), \
                 mock.patch.object(build,"runtime_dir",return_value=root), \
                 mock.patch.object(build,"vcpkg_command",side_effect=lambda args, **kwargs:args), \
                 mock.patch.object(build,"_run") as run:
                build.prefetch_source(data)
                run.assert_not_called()
                archive_path.write_bytes(b"wrong")
                build.prefetch_source(data)
                self.assertFalse(archive_path.exists())
                self.assertEqual(["x-download",str(archive_path),digest,
                                  "--url=https://github.com/ffmpeg/ffmpeg/archive/n8.1.1.tar.gz"],run.call_args.args[0])
                self.assertEqual(build.cache_dir("x64-windows"),build.cache_dir("arm64-windows"))






    def test_preflight_only_prepares_source_and_toolchain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            data={"base_sha":"a"*40,"targets":{"8.1.3":{"triplets":["x64-windows"],"allow_new":False}}}
            with mock.patch.object(build,"require_port_contract") as port, \
                 mock.patch.object(build,"check_worktree"), \
                 mock.patch.object(build,"prefetch_source") as source, \
                 mock.patch.object(build,"runtime_dir",return_value=root), \
                 mock.patch.object(build,"bindings",return_value={"context_sha256":"a"}):
                build.preflight(data)
            port.assert_called_once_with(root/"ports/ffmpeg-8-1-3","8.1.3")
            source.assert_called_once_with(data["targets"]["8.1.3"])
            self.assertTrue((root/"ready.json").is_file())

    def test_prepare_exports_bindings_once_and_only_cache_outputs(self):
        from ffbuild.autoheal.cli import main
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            result={"base":"a"*40,"context_sha256":"b"*64,"contract_sha256":"c"*64,
                    "download_key":"download","download_prefix":"prefix","seeds":"[]"}
            with mock.patch("ffbuild.autoheal.workspace.prepare_collected",return_value=result.copy()) as prepare, \
                 mock.patch.dict(os.environ,{"GITHUB_ENV":str(root/"env"),"GITHUB_OUTPUT":str(root/"out")}):
                main(["prepare","--collection",str(root/"collection"),"--collection-sha256","d"*64])
            prepare.assert_called_once_with(root/"collection","d"*64)
            self.assertEqual({"FFBUILD_REPAIR_BASE":result["base"],
                              "FFBUILD_REPAIR_CONTEXT_SHA256":result["context_sha256"],
                              "FFBUILD_REPAIR_CONTRACT_SHA256":result["contract_sha256"]},
                             dict(line.split("=",1) for line in (root/"env").read_text().splitlines()))
            self.assertEqual({k:result[k] for k in ("download_key","download_prefix","seeds")},
                             dict(line.split("=",1) for line in (root/"out").read_text().splitlines()))

    def test_audit_artifacts_are_attempt_scoped(self):
        import yaml
        from ffbuild.versions import ROOT
        jobs = yaml.safe_load((ROOT/".github/workflows/auto-heal.yml").read_text(encoding="utf-8"))["jobs"]
        for job_name, job in jobs.items():
            for step in job.get("steps", []):
                name = step.get("with", {}).get("name", "")
                if step.get("uses", "").startswith("actions/upload-artifact") and name.startswith("autoheal-"):
                    self.assertIn("a${{ github.run_attempt }}", name)
                if step.get("uses", "").startswith("actions/download-artifact"):
                    producer, output = step["with"]["artifact-ids"].removeprefix("${{ needs.").removesuffix(" }}").split(".outputs.")
                    self.assertIn(producer, job["needs"])
                    binding = jobs[producer]["outputs"][output]
                    upload_id = binding.removeprefix("${{ steps.").removesuffix(".outputs.artifact-id }}")
                    upload, = [s for s in jobs[producer]["steps"] if s.get("id")==upload_id]
                    self.assertTrue(upload["uses"].startswith("actions/upload-artifact"))
                    self.assertIn("a${{ github.run_attempt }}",upload["with"]["name"])
        self.assertEqual("${{ needs.audit.outputs.attempt }}", jobs["deliver"]["env"]["FFBUILD_AUDIT_ATTEMPT"])

    def test_native_feedback_preserves_results_and_redacts_logs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root/"targets/8.1.3/x64-windows/all-gpl"
            native = target / "buildtrees" / "ffmpeg" / "compile.err"
            native.parent.mkdir(parents=True)
            def attempt(value, fail):
                native.write_text(value + " sk-fixturecredential1234567890", encoding="utf-8")
                (target / "build.log").write_text(value, encoding="utf-8")
                if fail:
                    raise build.BuildFailure("fixture failure")
                return {"tree": "a"*40, "ffmpeg_build": "passed"}
            with mock.patch.object(build, "runtime_dir", return_value=root):
                with self.assertRaises(build.BuildFailure):
                    build.record_feedback("build", "8.1.3", "ffmpeg[all-gpl]:x64-windows", lambda: attempt("first", True))
                build.record_feedback("build", "8.1.3", "ffmpeg[all-gpl]:x64-windows", lambda: attempt("second", False))
            snapshots = {}
            for folder in (root / "pi/build-logs").iterdir():
                status = json.loads((folder / "outcome.log").read_text())["status"]
                snapshots[status] = (folder / "build.log").read_text()
                self.assertEqual(snapshots[status] + " [redacted]",
                                 (folder / "buildtrees/ffmpeg/compile.err").read_text())
            self.assertEqual({"failed": "first", "passed": "second"}, snapshots)

    def test_log_storage_failure_does_not_change_build_result(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(build, "runtime_dir", return_value=Path(temp)):
            with mock.patch.object(build.tempfile, "mkdtemp", side_effect=OSError("fixture disk error")):
                self.assertEqual({"result": "pass"}, build.record_feedback("build", "8.1.3", "ffmpeg[all-gpl]:x64-windows", lambda: {"result": "pass"}))
                def fail():
                    raise build.BuildFailure("actual build failure")
                with self.assertRaisesRegex(build.BuildFailure, "actual build failure"):
                    build.record_feedback("build", "8.1.3", "ffmpeg[all-gpl]:x64-windows", fail)

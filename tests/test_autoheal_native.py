"""Representative validation and cross-architecture binary checks."""
import copy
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
            job = {"triplet":triplet,"package":"ffmpeg[all-gpl]","features":["ffmpeg"],"linkage":"shared"}
            with mock.patch.object(build,"_layout_paths",return_value=(installed,trees,packages)), \
                 mock.patch.object(build,"_read_control",return_value=(None,None,{"ffmpeg","core"},None)), \
                 mock.patch.object(build,"_layout",return_value="shared"), \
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
                pe(prefix/"bin/avcodec-1.dll",0x8664)
                with self.assertRaisesRegex(build.BuildFailure,"architecture mismatch"):
                    build.verify_outputs(job)
                pe(prefix/"bin/avcodec-1.dll",machine)
                with mock.patch.object(build,"can_execute",return_value=True), mock.patch.object(build,"runtime_dir",return_value=root), mock.patch("ffbuild.sdk_validation._runtime_env",return_value={}):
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
            data={"triplets":["x64-windows"]}
            with mock.patch.object(build,"prepare_port") as port, \
                 mock.patch.object(build,"prefetch_source") as source, \
                 mock.patch.object(build,"runtime_dir",return_value=root), \
                 mock.patch.object(build,"bindings",return_value={"context_sha256":"a"}):
                build.preflight(data)
            port.assert_called_once_with(data)
            source.assert_called_once_with(data)
            self.assertTrue((root/"ready.json").is_file())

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
                    producer, output = name.removeprefix("${{ needs.").removesuffix(" }}").split(".outputs.")
                    self.assertIn(producer, job["needs"])
                    self.assertIn(output, jobs[producer]["outputs"])
                    self.assertIn("a${{ github.run_attempt }}", jobs[producer]["outputs"][output])
        self.assertEqual("${{ needs.audit.outputs.attempt }}", jobs["deliver"]["env"]["FFBUILD_AUDIT_ATTEMPT"])

    def test_native_feedback_preserves_results_and_redacts_logs(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-secret"}):
            root = Path(temp)
            native = root / "buildtrees" / "ffmpeg" / "compile.err"
            native.parent.mkdir(parents=True)
            def attempt(value, fail):
                native.write_text(value + " fixture-secret", encoding="utf-8")
                (root / "build.log").write_text(value, encoding="utf-8")
                if fail:
                    raise build.BuildFailure("fixture failure")
                return {"tree": "a"*40, "ffmpeg_build": "passed"}
            with mock.patch.object(build, "runtime_dir", return_value=root):
                with self.assertRaises(build.BuildFailure):
                    build.record_feedback("build", "fixture", lambda: attempt("first", True))
                build.record_feedback("build", "fixture", lambda: attempt("second", False))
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
                self.assertEqual({"result": "pass"}, build.record_feedback("build", "fixture", lambda: {"result": "pass"}))
                def fail():
                    raise build.BuildFailure("actual build failure")
                with self.assertRaisesRegex(build.BuildFailure, "actual build failure"):
                    build.record_feedback("build", "fixture", fail)

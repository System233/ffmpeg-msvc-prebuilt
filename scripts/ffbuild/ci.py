"""GitHub Actions native execution adapters; planning is in recipe_plan."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
from .builder import patch_arm_sdk, submit_dependencies
from .github import write_outputs
from .native_platform import MSVC_GENERATOR
from .targets import BuildTarget


def worker_context(directory: Path, version: str, identifier: str, generation: int,
                   repository_commit: str) -> tuple[BuildTarget,dict[str,str]]:
    from .planner import read_version_plan, planned_row
    from .identity import commit_sha
    from .targets import ci_setting, require_target_recipe
    from .dependency_cache import worker_cache
    plan = read_version_plan(directory,version,generation)
    request = plan["request"]
    if (request["repository_commit"] != commit_sha(repository_commit)
            or request["vcpkg_tag"] != ci_setting("VCPKG_TAG")):
        raise ValueError("Worker plan differs from checkout or vcpkg version")
    row = planned_row(plan,identifier)
    require_target_recipe(row)
    return row, worker_cache(directory / "dependencies",row["triplet"])


def configure_worker() -> None:
    row, cache = worker_context(Path("build-plan"),os.environ["TARGET_VERSION"],
                                os.environ["TARGET_ID"],int(os.environ["PLAN_ATTEMPT"]),
                                os.environ["GITHUB_SHA"])
    write_outputs({"FFBUILD_JOB":row},Path(os.environ["GITHUB_ENV"]))
    write_outputs({"triplet":row["triplet"],"linkage":row["linkage"],**cache})


def worker_build() -> None:
    from .native_build import load_job, install_target
    from .port import ffmpeg_port_name
    from ffvcpkg import environment
    job = load_job("FFBUILD_JOB")
    cache = Path(os.environ["FFBUILD_CACHE_DIR"])
    env = environment(dict(os.environ, VCPKG_BINARY_SOURCES=f"clear;files,{cache},read"))
    port = Path("build-plan/ports") / ffmpeg_port_name(job["yaml"])
    if not port.is_dir():
        raise FileNotFoundError(f"Missing planned version Port: {port.name}")
    install_target(job, port=port.resolve(), paths=[], env=env)


def worker_package() -> None:
    from .native_build import load_job
    from .package import package_job
    from .compliance import find_ffmpeg_source
    from .distribution import prepare_batch
    root = Path(os.environ["VCPKG_ROOT"])
    job = load_job("FFBUILD_JOB")
    package_job(root / "packages" / f"{job['port']}_{job['triplet']}", job, Path("Release"),
                installed_root=root / "installed", source_tree=find_ffmpeg_source(root / "buildtrees"))
    prepare_batch(Path("Release"))

def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m ffbuild.ci")
    command = parser.add_subparsers(dest="command", required=True)
    command.add_parser("configure")
    command.add_parser("worker-context")
    command.add_parser("worker-build")
    command.add_parser("worker-package")
    submission = command.add_parser("submit-dependencies")
    submission.add_argument("--triplet")
    prepare = command.add_parser("prepare-host")
    prepare.add_argument("--triplet", required=True)
    sdk = command.add_parser("verify-sdk")
    sdk.add_argument("--artifacts-dir", required=True, type=Path)
    sdk.add_argument("--pkgconf", type=Path)
    sdk.add_argument("--generator", default=MSVC_GENERATOR)
    sdk.add_argument("--report", type=Path)
    installed = command.add_parser("verify-installed-sdk")
    installed.add_argument("--job-env", default="FFBUILD_JOB")
    installed.add_argument("--installed-root", type=Path)
    installed.add_argument("--pkgconf", type=Path)
    installed.add_argument("--report", type=Path)
    installed.add_argument("--generator", default=MSVC_GENERATOR)
    args = parser.parse_args(argv)
    if args.command == "configure":
        from .targets import workflow_defaults, ci_setting, matrix_axes
        matrix_axes()
        values = {name: ci_setting(name) for name in workflow_defaults()}
        from ffvcpkg import environment, install_options
        environment(values)
        install_options(values["VCPKG_INSTALL_OPTIONS"])
        # Keep the literal paths used by actions/cache: its cache version
        # includes the configured path and compression implementation.
        temp = os.environ["RUNNER_TEMP"]
        root = f"{temp}/ffbuild/vcpkg"
        values.update(VCPKG_ROOT=root, VCPKG_DOWNLOADS=f"{root}/downloads",
                      FFBUILD_CACHE_DIR=f"{temp}/ffbuild/vcpkg-cache", FFBUILD_REPAIR_DIR=f"{temp}/ffheal")
        write_outputs(values,Path(os.environ["GITHUB_ENV"]))
        if "GITHUB_OUTPUT" in os.environ:
            write_outputs({"vcpkg_tag": values["VCPKG_TAG"], "vcpkg_root": values["VCPKG_ROOT"],
                            "cache_dir": values["FFBUILD_CACHE_DIR"],
                            "downloads_dir": values["VCPKG_DOWNLOADS"],
                            "repair_dir": values["FFBUILD_REPAIR_DIR"]})
    elif args.command == "worker-context":
        configure_worker()
    elif args.command == "worker-build":
        worker_build()
    elif args.command == "worker-package":
        worker_package()
    elif args.command == "submit-dependencies":
        submit_dependencies(vcpkg_root=Path(os.environ["VCPKG_ROOT"]), triplet=args.triplet)
    elif args.command == "prepare-host":
        if args.triplet == "arm-windows":
            patch_arm_sdk()
    elif args.command in ("verify-sdk", "verify-installed-sdk"):
        from .sdk_validation import assert_report, validate_directory, validate_installed
        from .native_build import load_job
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.unlink(missing_ok=True)
        try:
            if args.command == "verify-sdk":
                pkgconf = args.pkgconf
                if pkgconf is None and os.environ.get("GITHUB_ACTIONS") == "true":
                    pkgconf = Path(os.environ["VCPKG_ROOT"]) / "installed/x64-windows/tools/pkgconf/pkgconf.exe"
                job = load_job("FFBUILD_JOB") if os.environ.get("FFBUILD_JOB") else None
                results = validate_directory(args.artifacts_dir, generator=args.generator, pkgconf=pkgconf,
                                             expected_job=job)
            else:
                job = load_job(args.job_env)
                installed_root = args.installed_root or Path(os.environ["VCPKG_ROOT"]) / "installed"
                pkgconf = args.pkgconf or installed_root / "x64-windows/tools/pkgconf/pkgconf.exe"
                results = validate_installed(installed_root / job["triplet"], triplet=job["triplet"],
                                             linkage=job["linkage"], features=job["features"],
                                             generator=args.generator, pkgconf=pkgconf)
            if not results or len({row["id"] for row in results}) != len(results):
                raise ValueError("Incomplete or duplicate SDK acceptance evidence")
            runtime_skipped = sum(row["runtime"] == "skipped" for row in results)
            record = {"schema": 1, "suite": args.command, "passed": True,
                      "runtime_skipped": runtime_skipped, "results": results}
            if args.command == "verify-sdk":
                # In CI use the independent Plan, not the distribution's
                # self-reported Feature inventory. Standalone CLI use retains
                # the distribution metadata as its declared contract.
                if job is None:
                    import yaml
                    from .identity import METADATA_SUFFIX
                    metadata, = args.artifacts_dir.glob("*"+METADATA_SUFFIX)
                    job = yaml.safe_load(metadata.read_text(encoding="utf-8"))
            if job is None:
                raise ValueError("Missing SDK validation target")
            assert_report(record, args.command, job)
        except Exception as exc:
            if args.report:
                args.report.write_text(json.dumps({"schema": 1, "suite": args.command,
                                                   "passed": False, "error": str(exc)[-8000:]},
                                                  indent=2) + "\n", encoding="utf-8")
            raise
        if args.report:
            args.report.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        suffix = f"; {runtime_skipped} runtime skips (host architecture incompatible)" if runtime_skipped else ""
        print(f"{args.command}: {len(results)} cases passed{suffix}", flush=True)


if __name__ == "__main__":
    main()

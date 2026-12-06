"""GitHub Actions commands for planning and native execution."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
from .builder import patch_arm_sdk, submit_dependencies
from .github import write_outputs
from .native_platform import PKGCONF_PATH
from .targets import BuildTarget
from .identity import FFMPEG_PORT
from .planner import PLAN_DIR


def worker_context(directory: Path, version: str, identifier: str, generation: int,
                   repository_commit: str) -> tuple[BuildTarget,dict[str,str]]:
    from .planner import read_version_plan, planned_row
    from .identity import commit_sha
    from .targets import ci_setting
    from .recipe import require_compiled_target
    from .port import ffmpeg_port_name
    from .dependency_cache import cache_settings, read_seed_plan
    plan = read_version_plan(directory,version,generation)
    request = plan["request"]
    if (request["repository_commit"] != commit_sha(repository_commit)
            or request["vcpkg_tag"] != ci_setting("VCPKG_TAG")):
        raise ValueError("Worker plan differs from checkout or vcpkg version")
    row = planned_row(plan,identifier)
    require_compiled_target(row,directory/"ports"/ffmpeg_port_name(version))
    return row, cache_settings(read_seed_plan(directory / "dependencies"), row["triplet"])


def configure_worker() -> None:
    row, cache = worker_context(PLAN_DIR,os.environ["TARGET_VERSION"],
                                os.environ["TARGET_ID"],int(os.environ["PLAN_ATTEMPT"]),
                                os.environ["GITHUB_SHA"])
    write_outputs({"FFBUILD_JOB":row},Path(os.environ["GITHUB_ENV"]))
    if row["triplet"] == "arm-windows":
        patch_arm_sdk()
    write_outputs(cache)


def worker_build() -> None:
    from .native_build import load_job, install_target
    from .port import ffmpeg_port_name
    from ffvcpkg import environment
    job = load_job("FFBUILD_JOB")
    cache = Path(os.environ["FFBUILD_CACHE_DIR"])
    env = environment(dict(os.environ, VCPKG_BINARY_SOURCES=f"clear;files,{cache},read"))
    port = (PLAN_DIR / "ports") / ffmpeg_port_name(job["yaml"])
    if not port.is_dir():
        raise FileNotFoundError(f"Missing planned version Port: {port.name}")
    install_target(job, port=port.resolve(), paths=[], env=env)


def sdk_report(suite: str, job: BuildTarget, validate) -> None:
    from .sdk_validation import assert_report
    from .acceptance import SDK_REPORT_FILES
    report = Path(SDK_REPORT_FILES[suite])
    report.unlink(missing_ok=True)
    try:
        results = validate()
        skipped = sum(row["runtime"] == "skipped" for row in results)
        record = {"schema": 1, "suite": suite, "passed": True,
                  "runtime_skipped": skipped, "results": results}
        assert_report(record, suite, job)
    except Exception as exc:
        report.write_text(json.dumps({"schema": 1, "suite": suite, "passed": False,
                                      "error": str(exc)[-8000:]},indent=2)+"\n",encoding="utf-8")
        raise
    report.write_text(json.dumps(record,indent=2)+"\n",encoding="utf-8")
    print(f"{suite}: {len(results)} cases passed; {skipped} runtime skips",flush=True)


def worker_package() -> None:
    from .native_build import load_job
    from .package import package_job
    from .compliance import find_ffmpeg_source
    from .distribution import prepare_batch
    from .sdk_validation import validate_installed, validate_directory
    root = Path(os.environ["VCPKG_ROOT"])
    job = load_job("FFBUILD_JOB")
    installed = root / "installed"
    pkgconf = installed / PKGCONF_PATH
    if job["linkage"] == "static":
        sdk_report("verify-installed-sdk",job,lambda: validate_installed(
            installed / job["triplet"],triplet=job["triplet"],linkage=job["linkage"],
            features=job["features"],pkgconf=pkgconf))
    release = Path("Release")
    package_job(root / "packages" / f"{FFMPEG_PORT}_{job['triplet']}",job,release,
                installed_root=installed,source_tree=find_ffmpeg_source(root / "buildtrees"))
    prepare_batch(release)
    sdk_report("verify-sdk",job,lambda: validate_directory(release,pkgconf=pkgconf,expected_job=job))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m ffbuild.ci")
    command = parser.add_subparsers(dest="command", required=True)
    command.add_parser("plan")
    command.add_parser("configure")
    command.add_parser("worker-context")
    command.add_parser("worker-build")
    command.add_parser("worker-package")
    submission = command.add_parser("submit-dependencies")
    submission.add_argument("--triplet")
    args = parser.parse_args(argv)
    if args.command == "plan":
        from .planner import workflow_plan
        result = workflow_plan()
        write_outputs(result)
        print(f"Planned {len(result['matrix'])} versions, {sum(len(v['jobs']) for v in result['matrix'])} builds.", flush=True)
    elif args.command == "configure":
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


if __name__ == "__main__":
    main()

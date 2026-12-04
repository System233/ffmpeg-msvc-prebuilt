"""GitHub Actions native execution adapters; planning is in recipe_plan."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
from .builder import patch_arm_sdk, submit_dependencies


def cache_request(kind: str, *, tag: str, deps_hash: str) -> dict[str, str]:
    # Compatibility for Repair's original declaration digest. No ABI input.
    if kind != "downloads":
        raise ValueError("Only source downloads use this request")
    prefix = f"ffbuild-downloads-{tag}-"
    return {"key": prefix + deps_hash[:16], "prefix": prefix}


def _cache_outputs(request: dict, path: Path | None = None) -> None:
    with open(path or os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for key, value in request.items():
            output.write(f"{key}={value}\n")


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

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
    from .publication import publish
    root = Path(os.environ["VCPKG_ROOT"])
    job = load_job("FFBUILD_JOB")
    package_job(root / "packages" / f"{job['port']}_{job['triplet']}", job, Path("Release"),
                installed_root=root / "installed", source_tree=find_ffmpeg_source(root / "buildtrees"))
    publish(artifacts_dir=Path("Release"), data_dir=Path("data"), dry_run=True)

def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m ffbuild.ci")
    command = parser.add_subparsers(dest="command", required=True)
    command.add_parser("configure")
    command.add_parser("worker-build")
    command.add_parser("worker-package")
    submission = command.add_parser("submit-dependencies")
    submission.add_argument("--triplet")
    prepare = command.add_parser("prepare-host")
    prepare.add_argument("--triplet", required=True)
    sdk = command.add_parser("verify-sdk")
    sdk.add_argument("--artifacts-dir", required=True, type=Path)
    sdk.add_argument("--pkgconf", type=Path)
    sdk.add_argument("--generator", default="Visual Studio 17 2022")
    sdk.add_argument("--report", type=Path)
    installed = command.add_parser("verify-installed-sdk")
    installed.add_argument("--job-env", default="FFBUILD_JOB")
    installed.add_argument("--installed-root", type=Path)
    installed.add_argument("--pkgconf", type=Path)
    installed.add_argument("--report", type=Path)
    installed.add_argument("--generator", default="Visual Studio 17 2022")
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
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as output:
            for key, value in values.items():
                if "\n" in value or "\r" in value:
                    raise ValueError(f"Multiline CI setting: {key}")
                output.write(f"{key}={value}\n")
        if "GITHUB_OUTPUT" in os.environ:
            _cache_outputs({"vcpkg_tag": values["VCPKG_TAG"], "vcpkg_root": values["VCPKG_ROOT"],
                            "cache_dir": values["FFBUILD_CACHE_DIR"],
                            "downloads_dir": values["VCPKG_DOWNLOADS"],
                            "repair_dir": values["FFBUILD_REPAIR_DIR"]})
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
        from .sdk_validation import validate_directory, validate_installed
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.unlink(missing_ok=True)
        try:
            if args.command == "verify-sdk":
                pkgconf = args.pkgconf
                if pkgconf is None and os.environ.get("GITHUB_ACTIONS") == "true":
                    pkgconf = Path(os.environ["VCPKG_ROOT"]) / "installed/x64-windows/tools/pkgconf/pkgconf.exe"
                results = validate_directory(args.artifacts_dir, generator=args.generator, pkgconf=pkgconf)
            else:
                from .native_build import load_job
                job = load_job(args.job_env)
                installed_root = args.installed_root or Path(os.environ["VCPKG_ROOT"]) / "installed"
                pkgconf = args.pkgconf or installed_root / "x64-windows/tools/pkgconf/pkgconf.exe"
                results = validate_installed(installed_root / job["triplet"], triplet=job["triplet"],
                                             linkage=job["linkage"], features=job["features"],
                                             generator=args.generator, pkgconf=pkgconf)
            if not results or len({row["id"] for row in results}) != len(results):
                raise ValueError("Incomplete or duplicate SDK acceptance evidence")
        except Exception as exc:
            if args.report:
                args.report.write_text(json.dumps({"schema": 1, "suite": args.command,
                                                   "passed": False, "error": str(exc)[-8000:]},
                                                  indent=2) + "\n", encoding="utf-8")
            raise
        runtime_skipped = sum(row["runtime"] == "skipped" for row in results)
        if args.report:
            args.report.write_text(json.dumps({"schema": 1, "suite": args.command,
                                               "passed": True, "runtime_skipped": runtime_skipped,
                                               "results": results}, indent=2) + "\n",
                                   encoding="utf-8")
        suffix = f"; {runtime_skipped} runtime skips (host architecture incompatible)" if runtime_skipped else ""
        print(f"{args.command}: {len(results)} cases passed{suffix}", flush=True)


if __name__ == "__main__":
    main()

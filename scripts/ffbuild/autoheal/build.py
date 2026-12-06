"""Native in-runner repair builds with ordinary vcpkg dependency caching."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from ..identity import SourcePin, UPSTREAM_URL, FFMPEG_PORT, TESTER_PORT

from ffvcpkg import command as vcpkg_command, environment
from ..native_build import install_target, verify_native_package
from ..targets import Target, compile_target, parse_package
from ..spec import resolve_features
from ..sdk_validation import (_sdk_modules, tester_targets,
                              assert_installed_evidence, validate_installed)
from ..native_platform import (PE_MACHINE as _MACHINE, NATIVE_RUNTIME_TRIPLETS as _NATIVE_RUNTIME,
                               pe_machine, coff_archive_machines, can_execute, PKGCONF_PATH)
from ..process import PRIVATE_RUNNER_ENV as _PRIVATE_RUNNER_ENV
from ..versions import ROOT, TRIPLETS, config
from ..generation import generate_ports
from ..identity import version_name
from .scope import check_worktree

_SPEC = re.compile(r"ffmpeg\[(all-(?:gpl|lgpl|nonfree))(,static)?\]:([a-z0-9-]+)\Z")


class EnvironmentFailure(RuntimeError):
    """The repair agent must not fix the infrastructure or external packages."""


class BuildFailure(RuntimeError):
    """A native FFmpeg or consumer validation failed."""


def bindings() -> dict:
    return {"context_sha256": os.environ["FFBUILD_REPAIR_CONTEXT_SHA256"],
            "contract_sha256": os.environ["FFBUILD_REPAIR_CONTRACT_SHA256"]}


def context() -> dict:
    raw = (ROOT / "agent_context.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != bindings()["context_sha256"]:
        raise ValueError("Prepared repair context was modified")
    data = json.loads(raw)
    if (data["base_sha"] != os.environ["FFBUILD_REPAIR_BASE"]
            or not isinstance(data.get("targets"),dict) or not data["targets"]):
        raise ValueError("Repair context is not bound to the supervisor")
    from ..identity import commit_sha
    commit_sha(data["base_sha"])
    for version, target in data["targets"].items():
        if (version_name(version) != target["target_yaml"] or target["base_sha"] != data["base_sha"]
                or type(target["allow_new"]) is not bool
                or not target["triplets"] or not set(target["triplets"]) <= set(TRIPLETS)):
            raise ValueError("Invalid prepared target context")
    return data


def target_context(version: str, data: dict) -> dict:
    version = version_name(version)
    if version not in data["targets"]:
        raise ValueError("Version is not authorized for this repair")
    return data["targets"][version]


def runtime_dir() -> Path:
    return Path(os.environ["FFBUILD_REPAIR_DIR"]).resolve()


def cache_dir(triplet: str) -> Path:
    if triplet not in TRIPLETS:
        raise ValueError("Unknown target triplet")
    return Path(os.environ["FFBUILD_CACHE_DIR"]).resolve()


def parse_spec(value: str) -> Target:
    match = _SPEC.fullmatch(value) if isinstance(value, str) else None
    if not match or match[3] not in TRIPLETS:
        raise ValueError("Use ffmpeg[all-gpl[,static]]:<triplet> (or all-nonfree/all-lgpl)")
    _, roots = parse_package(value.split(":", 1)[0])
    return Target(match[3], roots)


def spec_string(package: str, triplet: str) -> str:
    return package + ":" + triplet


def source_for(data: dict, source: dict) -> SourcePin:
    from ..identity import resolve_source_pin
    return resolve_source_pin(source,data["target_yaml"],
                              snapshot=data["source_snapshot"] if data["target_yaml"] == "master" else None)


def version_for(data: dict) -> str:
    return (data["source_snapshot"]["ref"].removeprefix("n").split("-", 1)[0]
            if data["target_yaml"] == "master" else data["target_yaml"])


def job_for(value: str, data: dict) -> dict:
    target = parse_spec(value)
    if target.triplet not in data["triplets"]:
        raise ValueError("Target triplet was not prepared for this incident")
    yaml = version_name(data["target_yaml"])
    return dict(compile_target(resolve_features(config(yaml),version_for(data)), target),
                yaml=yaml)


def contract(port: Path) -> dict:
    manifest = json.loads((port / "vcpkg.json").read_text(encoding="utf-8"))
    return {"dependencies": manifest["dependencies"], "defaults": manifest["default-features"],
            "features": {key: item.get("dependencies", []) for key, item in manifest["features"].items()},
            "policy": (port / "constraints.cmake").read_text(encoding="utf-8")}


def prepare_port(data: dict, workspace: dict) -> Path:
    check_worktree({v:t["allow_new"] for v,t in workspace["targets"].items()}, workspace["base_sha"], ROOT, allow_empty=True)
    master = ({key: data["source_snapshot"][key] for key in ("ref", "commit", "sha512")}
              if data["target_yaml"] == "master" else None)
    port = generate_ports([data["target_yaml"]], master=master,
                          output=runtime_dir()/"ports")[0]
    require_port_contract(port,data["target_yaml"])
    return port


def require_port_contract(port: Path, version: str) -> None:
    raw = (runtime_dir() / "contract.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != bindings()["contract_sha256"]:
        raise ValueError("Prepared dependency contract was modified")
    if contract(port) != json.loads(raw)[version]:
        raise ValueError("Candidate changed the baseline dependency/feature/license contract")


def prefetch_source(data: dict) -> None:
    """Verify/download the pinned source before model execution."""
    pin = source_for(data,config(data["target_yaml"])["source"])
    ref,digest = pin["ref"],pin["sha512"]
    if not re.fullmatch(r"[a-zA-Z0-9._-]+", ref) or not re.fullmatch(r"[0-9a-fA-F]{128}", digest):
        raise EnvironmentFailure("Invalid pinned source identity")
    archive = Path(os.environ["VCPKG_ROOT"]) / "downloads" / f"ffmpeg-ffmpeg-{ref}.tar.gz"
    archive.parent.mkdir(parents=True, exist_ok=True)
    if archive.is_file():
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha512").hexdigest() == digest.lower():
                return
        archive.unlink()
    try:
        _run(vcpkg_command(["x-download", str(archive), digest,
                            f"--url={UPSTREAM_URL}/archive/{ref}.tar.gz"], env=os.environ),
             env=dict(os.environ), log=runtime_dir() / "sources" / (data["target_yaml"] + ".log"))
    except (OSError, BuildFailure) as exc:
        raise EnvironmentFailure("Pinned FFmpeg source could not be prepared") from exc


def preflight(workspace: dict) -> None:
    """Bind the source and toolchain; native install resolves actual dependencies."""
    ready = runtime_dir() / "ready.json"
    ready.unlink(missing_ok=True)
    from ..port import ffmpeg_port_name
    check_worktree({v:t["allow_new"] for v,t in workspace["targets"].items()},
                   workspace["base_sha"],ROOT,allow_empty=True)
    for version,data in workspace["targets"].items():
        require_port_contract(runtime_dir()/"ports"/ffmpeg_port_name(version),version)
        prefetch_source(data)
    if any("arm-windows" in data["triplets"] for data in workspace["targets"].values()):
        from ..builder import patch_arm_sdk
        patch_arm_sdk()
    ready.write_text(json.dumps(bindings()), encoding="utf-8")
    print("Repair source and toolchain ready; dependency cache misses use native install.", flush=True)


def _run(args: list[str], *, env: dict, log: Path, cwd: Path = ROOT) -> None:
    """Stream build output and retain its log, without passing model/GitHub secrets."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w", encoding="utf-8") as stream:
        with subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace") as proc:
            if proc.stdout is None:
                raise RuntimeError("Native build output pipe unavailable")
            for line in proc.stdout:
                stream.write(line)
                print(line, end="", flush=True)
            code = proc.wait()
    if code:
        raise BuildFailure(f"Command failed ({code}); log: {log}")


def build_env(triplet: str) -> dict:
    env = {key: value for key, value in os.environ.items() if key.upper() not in _PRIVATE_RUNNER_ENV}
    env["VCPKG_BINARY_SOURCES"] = f"clear;files,{cache_dir(triplet)},read"
    return environment(env)


def _remove(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def target_dir(version: str, spec: str) -> Path:
    """Separate every fixed-name native package by version and target."""
    version = version_name(version)
    target = parse_spec(spec)
    return runtime_dir()/"targets"/version/target.triplet/"-".join(target.roots)


def job_dir(job: dict) -> Path:
    return target_dir(job["yaml"], spec_string(job["package"], job["triplet"]))


def _layout_paths(job: dict) -> tuple[Path, Path, Path]:
    root = job_dir(job)
    return root / "installed", root / "buildtrees", root / "packages"


def _native_paths(job: dict) -> list[str]:
    installed, buildtrees, packages = _layout_paths(job)
    return [f"--x-install-root={installed}", f"--x-buildtrees-root={buildtrees}",
            f"--x-packages-root={packages}"]


def _remove_targets(job: dict, env: dict, ports: tuple[str, ...] = (TESTER_PORT, FFMPEG_PORT)) -> None:
    triplet = job["triplet"]
    installed, _, _ = _layout_paths(job)
    status = installed / "vcpkg" / "status"
    if not status.is_file():
        return
    text = status.read_text(encoding="utf-8")
    targets = []
    for port in ports:
        if any(f"Package: {port}\n" in entry + "\n" and f"Architecture: {triplet}\n" in entry + "\n"
               and "Status: install ok installed" in entry for entry in text.split("\n\n")):
            targets.append(f"{port}:{triplet}")
    if targets:
        _run(vcpkg_command(["remove", *targets, "--recurse", f"--overlay-triplets={ROOT / 'triplets'}", *_native_paths(job)], env=env),
             env=env, log=job_dir(job) / "remove.log")


def verify_outputs(job: dict) -> dict:
    installed, buildtrees, packages = _layout_paths(job)
    triplet = job["triplet"]
    package = packages / f"ffmpeg_{triplet}"
    try:
        features,_ = verify_native_package(package,job)
    except (OSError,ValueError) as exc:
        raise BuildFailure(str(exc)) from exc
    prefix = installed / triplet
    tools = prefix / "tools" / FFMPEG_PORT
    libs = sorted(_sdk_modules(prefix, required=job["features"], installed=True))
    if _sdk_modules(prefix / "debug", required=job["features"], installed=True) != set(libs):
        raise BuildFailure("Release/Debug Tester module inventory differs")
    expected = {name + ".exe" for name in tester_targets(libs)}
    testers = {}
    for cfg, suffix in (("release", "rel"), ("debug", "dbg")):
        folder = buildtrees / TESTER_PORT / f"{triplet}-{suffix}"
        paths = sorted(folder.rglob("check-*.exe"))
        if {p.name for p in paths} != expected or len(paths) != len(expected):
            raise BuildFailure(f"Incomplete {cfg} Tester executables ({len(paths)}/{len(expected)})")
        testers[cfg] = paths
        selected = prefix if cfg == "release" else prefix / "debug"
        for lib in libs:
            candidates = list((selected / "lib").glob(f"*{lib}*.lib"))
            if not candidates:
                raise BuildFailure(f"Missing {cfg} consumer library: {lib}")
            for path in candidates:
                if coff_archive_machines(path) != {_MACHINE[triplet]}:
                    raise BuildFailure(f"COFF library architecture mismatch: {path}")
    cli = [tools / (name + ".exe") for name in ("ffmpeg", "ffprobe", "ffplay") if name in features]
    binaries = [*cli, *testers["release"], *testers["debug"]]
    if job["linkage"] == "shared":
        for selected in (prefix, prefix / "debug"):
            dlls = list((selected / "bin").glob("*.dll"))
            for lib in libs:
                if not any(p.name.startswith(lib + "-") or p.name.startswith(lib + ".") for p in dlls):
                    raise BuildFailure(f"Missing shared library {lib} in {selected}")
            binaries.extend(dlls)
    if any(pe_machine(path) != _MACHINE[triplet] for path in binaries):
        raise BuildFailure("Target PE architecture mismatch")
    runtime: dict = {"status": "skipped", "reason": "host_architecture_incompatible"}
    execute = can_execute(triplet)
    if triplet in _NATIVE_RUNTIME and not execute:
        raise EnvironmentFailure("Required native x64/x86 runtime execution is unavailable")
    if execute:
        from ..sdk_validation import _runtime_env
        def isolated(bin_dir: Path) -> dict:
            return {k: v for k, v in _runtime_env(bin_dir).items()
                    if k.upper() not in _PRIVATE_RUNNER_ENV}
        smoke = job_dir(job) / "smoke"
        _remove(smoke)
        smoke.mkdir(parents=True)
        count = 0
        for cfg, paths in testers.items():
            selected = prefix if cfg == "release" else prefix / "debug"
            for path in paths:
                isolated_exe = smoke / (cfg + "-" + path.name)
                shutil.copyfile(path, isolated_exe)
                try:
                    _run([str(isolated_exe)], env=isolated(selected / "bin"), cwd=smoke,
                         log=smoke / (cfg + "-" + path.stem + ".log"))
                    count += 1
                finally:
                    # Static consumer images can be hundreds of MB each.
                    # Keep the log, not a redundant copy of the executable.
                    isolated_exe.unlink(missing_ok=True)
        for path in cli:
            isolated_exe = smoke / path.name
            shutil.copyfile(path, isolated_exe)
            _run([str(isolated_exe), "-version"], env=isolated(prefix / "bin"), cwd=smoke,
                 log=smoke / (path.stem + "-version.log"))
        if (tools / "ffmpeg.exe") in cli and "x264" in features:
            ffmpeg = str(smoke / "ffmpeg.exe")
            env = isolated(prefix / "bin")
            sample = smoke / "sample.mp4"
            _run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=10",
                  "-t", "1", "-c:v", "libx264", str(sample)], env=env, cwd=smoke, log=smoke / "encode.log")
            _run([ffmpeg, "-v", "error", "-i", str(sample), "-f", "null", "-"],
                 env=env, cwd=smoke, log=smoke / "decode.log")
        runtime = {"status": "passed", "tester_executions": count, "cli_executions": len(cli)}
    try:
        consumer_cases = validate_installed(
            prefix, triplet=triplet, linkage=job["linkage"], features=job["features"],
            pkgconf=installed / PKGCONF_PATH)
        assert_installed_evidence(consumer_cases, libs, linkage=job["linkage"], runtime=runtime["status"])
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise BuildFailure(f"Independent SDK consumer validation failed: {exc}") from exc
    return {"spec": spec_string(job["package"], triplet),
            "ffmpeg_build": "passed", "consumer_compile_link": "passed",
            "binary_inspection": "passed", "tester_targets": {k: len(v) for k, v in testers.items()},
            "tester_modules": libs,
            "tester_cases": {k: sorted(p.stem for p in v) for k, v in testers.items()},
            "runtime": runtime, "consumer_cases": consumer_cases}


def candidate_tree(data: dict) -> str:
    root = ROOT
    paths = check_worktree({v:t["allow_new"] for v,t in data["targets"].items()}, data["base_sha"], root, allow_empty=True)
    if paths:
        subprocess.run(["git", "add", "--", *paths], cwd=root, check=True)
    return subprocess.check_output(["git", "write-tree"], cwd=root, text=True).strip()


def feedback_identity(job: dict, port: Path) -> str:
    """Bind local native output to the exact pinned recipe and selected target."""
    from ..recipe import digest, tree_hash, triplet_recipe
    from ..deps import dependency_identity
    return digest({"port":tree_hash(port), "job":job,
                   "dependencies":dependency_identity(), "triplet":triplet_recipe(job["triplet"])})


def build(version: str, value: str, *, clean: bool = False) -> dict:
    workspace = context()
    data = target_context(version, workspace)
    job = job_for(value, data)
    port = prepare_port(data, workspace)
    tree = candidate_tree(workspace)
    identity = feedback_identity(job, port)
    triplet = job["triplet"]
    env = build_env(triplet)
    installed, buildtrees, packages = _layout_paths(job)
    root = job_dir(job)
    root.mkdir(parents=True, exist_ok=True)
    (root / "last-result.json").unlink(missing_ok=True)
    if clean:
        for path in (installed, buildtrees, packages):
            _remove(path)
    else:
        _remove_targets(job, env)
    for name in (FFMPEG_PORT, TESTER_PORT):
        _remove(buildtrees / name)
        _remove(packages / f"{name}_{triplet}")
    log = root / "build.log"
    error = None
    try:
        install_target(job, port=port, paths=_native_paths(job), env=env,
                       run=lambda args: _run(args, env=env, log=log))
    except BuildFailure as exc:
        error = exc
    if error:
        from .policy import INFRA_ERROR, VCPKG_PACKAGE_FAILURE, TARGET_PORTS
        text = log.read_text(encoding="utf-8", errors="replace")
        if INFRA_ERROR.search(text) or any(name.lower() not in TARGET_PORTS for name in VCPKG_PACKAGE_FAILURE.findall(text)):
            raise EnvironmentFailure(str(error))
        raise error
    result = verify_outputs(job)
    if candidate_tree(workspace) != tree:
        raise BuildFailure("Candidate changed during the local build")
    result.update(tree=tree, yaml=version, recipe_identity=identity)
    (root / "last-result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def test(version: str, value: str, *, rebuild_tester: bool = True) -> dict:
    """Re-run consumer tests (or smoke only) on the exact selected target."""
    workspace = context()
    data = target_context(version, workspace)
    job = job_for(value, data)
    port = prepare_port(data, workspace)
    triplet = job["triplet"]
    root = job_dir(job)
    previous = root / "last-result.json"
    tree = candidate_tree(workspace)
    identity = feedback_identity(job, port)
    if not previous.is_file():
        raise BuildFailure("Build the selected version and target before testing it")
    prior = json.loads(previous.read_text(encoding="utf-8"))
    if (prior.get("yaml") != version or prior.get("recipe_identity") != identity
            or prior.get("spec") != spec_string(job["package"], triplet)
            or any(prior.get(k) != "passed" for k in
                   ("ffmpeg_build","consumer_compile_link","binary_inspection"))):
        raise BuildFailure("Build the current candidate before testing it")
    previous.unlink(missing_ok=True)
    installed, buildtrees, packages = _layout_paths(job)
    if rebuild_tester:
        env = build_env(triplet)
        _remove_targets(job, env, (TESTER_PORT,))
        _remove(buildtrees / TESTER_PORT)
        _remove(packages / f"{TESTER_PORT}_{triplet}")
        install_target(job, port=port, paths=_native_paths(job), env=env,
                       run=lambda args: _run(args, env=env, log=root / "tester.log"))
    result = verify_outputs(job)
    if candidate_tree(workspace) != tree:
        raise BuildFailure("Candidate changed during local testing")
    result.update(tree=tree, yaml=version, recipe_identity=identity)
    (root / "last-result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def record_feedback(action: str, version: str, spec: str, operation) -> dict:
    """Keep diagnostic snapshots without changing the native operation result."""
    from .trace import redact
    outcome = {"action": action, "yaml": version, "spec": spec, "status": "interrupted"}
    try:
        result = operation()
        outcome.update(status="passed", result=result)
        return result
    except Exception as exc:
        outcome.update(status="failed", error=str(exc))
        raise
    finally:
        try:
            root = target_dir(version, spec)
            logs = runtime_dir() / "pi" / "build-logs"
            logs.mkdir(parents=True, exist_ok=True)
            folder = Path(tempfile.mkdtemp(prefix=f"{time.time_ns()}-{action}-", dir=logs))
            (folder / "outcome.log").write_text(redact(json.dumps(outcome, indent=2)), encoding="utf-8")
            paths = [root / name for name in ("build.log", "tester.log", "remove.log")]
            for directory in (root / "buildtrees" / FFMPEG_PORT, root / "buildtrees" / TESTER_PORT, root / "smoke"):
                if directory.is_dir():
                    paths.extend(p for p in directory.rglob("*") if p.suffix.lower() in (".log", ".err", ".out"))
            for path in paths:
                if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                    continue
                dest = folder / path.relative_to(root)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with path.open(encoding="utf-8", errors="replace") as source, dest.open("w", encoding="utf-8") as stream:
                    for line in source:
                        stream.write(redact(line))
        except (OSError, ValueError) as exc:
            print("[Build feedback] Warning: " + redact(str(exc)), flush=True)
        print(f"[Build feedback] {action} {version} {spec}: {outcome['status']}", flush=True)


def results(version: str) -> list[dict]:
    version = version_name(version)
    records = []
    for file in sorted((runtime_dir()/"targets"/version).glob("*/*/last-result.json")):
        if (file.is_symlink() or not file.is_file() or file.stat().st_size > 2*1024*1024
                or not file.resolve().is_relative_to(runtime_dir())):
            raise ValueError("Invalid native feedback file")
        record = json.loads(file.read_text(encoding="utf-8"))
        if (record.get("yaml") != version
                or target_dir(version,record["spec"])/"last-result.json" != file):
            raise ValueError("Native feedback belongs to another target")
        records.append(record)
    return records


def successful_feedback(version: str, workspace: dict) -> list[dict]:
    """Require actual native feedback for the final version's effective recipe.

    Unrelated later commits do not invalidate the native output. The record's
    original Git tree is retained for review; recipe identity is derived
    anew from the selected pinned Port, target and validation contract.
    """
    data = target_context(version,workspace)
    port = prepare_port(data,workspace)
    matches = []
    for result in results(version):
        if any(result.get(k) != "passed" for k in
               ("ffmpeg_build","consumer_compile_link","binary_inspection")):
            continue
        job = job_for(result["spec"],data)
        if result.get("recipe_identity") == feedback_identity(job,port):
            matches.append(result)
    if not matches:
        raise ValueError("No successful representative native build recorded for "+version)
    return matches


def status() -> dict:
    workspace = context()
    return {"targets": {version:{"triplets":data["triplets"],
            "runtime_targets":[t for t in data["triplets"] if can_execute(t)],
            "results":results(version)} for version,data in workspace["targets"].items()}}

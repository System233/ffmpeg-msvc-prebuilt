"""Native in-runner repair builds; no publication and no third-party rebuilds."""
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

from ffvcpkg import command as vcpkg_command, environment
from ..cache_guard import (verify_dependency_cache, verify_no_dependency_builds, restore_dependencies,
                           installed_abis, require_target_plan, install_target)
from ..native_abi import native_abi_query
from ..package import _layout, _read_control, _verify_native_package_abi
from ..targets import Target, compile_target, load_targets, parse_package
from ..sdk_validation import (_sdk_modules, expected_modules, tester_targets,
                              assert_installed_evidence, validate_installed)
from ..native_platform import (PE_MACHINE as _MACHINE, NATIVE_RUNTIME_TRIPLETS as _NATIVE_RUNTIME,
                               pe_machine, coff_archive_machines, can_execute)
from ..process import PRIVATE_RUNNER_ENV as _PRIVATE_RUNNER_ENV
from ..versions import GENERATED_PORTS, ROOT, TRIPLETS, config, generate_ports, source_root
from .models import version_name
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
    if (data["target_yaml"] != os.environ["FFBUILD_REPAIR_TARGET"]
            or data["base_sha"] != os.environ["FFBUILD_REPAIR_BASE"]):
        raise ValueError("Repair context is not bound to the supervisor")
    return data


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
    package, roots = parse_package(value.split(":", 1)[0])
    return Target(package, match[3], roots)


def spec_string(package: str, triplet: str) -> str:
    return package + ":" + triplet


def pin_args(data: dict) -> dict:
    if data["target_yaml"] != "master":
        return {}
    snapshot = data["source_snapshot"]
    return {"source_version": snapshot["ref"], "ref": snapshot["commit"],
            "sha512": snapshot["sha512"]}


def version_for(data: dict) -> str:
    return (data["source_snapshot"]["ref"].removeprefix("n").split("-", 1)[0]
            if data["target_yaml"] == "master" else data["target_yaml"])


def job_for(value: str, data: dict) -> dict:
    target = parse_spec(value)
    if target.triplet not in data["triplets"]:
        raise ValueError("Target triplet was not prepared for this incident")
    yaml = version_name(data["target_yaml"])
    return dict(compile_target(config(yaml), version_for(data), target),
                yaml=yaml, port="ffmpeg", tester_port="ffmpeg-tester")


def contract(port: Path) -> dict:
    manifest = json.loads((port / "vcpkg.json").read_text(encoding="utf-8"))
    return {"dependencies": manifest["dependencies"], "defaults": manifest["default-features"],
            "features": {key: item.get("dependencies", []) for key, item in manifest["features"].items()},
            "policy": (port / "policy.cmake").read_text(encoding="utf-8")}


def prepare_port(data: dict) -> Path:
    check_worktree(data["target_yaml"], data["base_sha"], source_root(), allow_empty=True)
    master = ({key: data["source_snapshot"][key] for key in ("ref", "commit", "sha512")}
              if data["target_yaml"] == "master" else None)
    port = generate_ports([data["target_yaml"]], master=master)[0]
    raw = (runtime_dir() / "contract.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != bindings()["contract_sha256"]:
        raise ValueError("Prepared dependency contract was modified")
    original = json.loads(raw)
    if contract(port) != original:
        raise ValueError("Candidate changed the baseline dependency/feature/license contract")
    return port


def cached_abis(job: dict, port: Path) -> dict[str, str]:
    cache = cache_dir(job["triplet"])
    try:
        abis = native_abi_query([job["package"], "ffmpeg-tester"], job["triplet"],
                                port_overlay=port, env=build_env(job["triplet"]),
                                evidence=runtime_dir() / "abi-evidence" / "targets" / job["triplet"] /
                                (job["license"] + "-" + job["linkage"]))
        verify_dependency_cache(job, cache, abi_map=abis)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        raise EnvironmentFailure(str(exc)) from exc
    return abis


def prefetch_source(data: dict) -> None:
    """Verify/download the pinned source before model execution."""
    pin = pin_args(data)
    source = config(data["target_yaml"])["source"]
    ref = pin.get("ref") or source["ref"].replace("${VERSION}", data["target_yaml"])
    digest = pin.get("sha512") or source["sha512"]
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
                            f"--url=https://github.com/ffmpeg/ffmpeg/archive/{ref}.tar.gz"], env=os.environ),
             env=dict(os.environ), log=runtime_dir() / "source-download.log")
    except (OSError, BuildFailure) as exc:
        raise EnvironmentFailure("Pinned FFmpeg source could not be prepared") from exc


def preflight(data: dict) -> None:
    """Restore exact dependency graphs before invoking the model. Fill a missing Seed locally."""
    from ..seed import populate_cache, load_seed_plan, DEFAULT_PLAN
    ready = runtime_dir() / "ready.json"
    ready.unlink(missing_ok=True)
    port = prepare_port(data)
    prefetch_source(data)
    configured = set(load_targets())
    for triplet in data["triplets"]:
        seed_plan = load_seed_plan(DEFAULT_PLAN, triplet)
        cache = cache_dir(triplet)
        cache.mkdir(parents=True, exist_ok=True)
        populate_cache(triplet=triplet, plan=seed_plan, cache_dir=cache,
                       evidence=runtime_dir() / "abi-evidence" / "preflight" / triplet)
        specs = set()
        failed = {}
        for diagnostic in data["diagnostics"]:
            plan = diagnostic["build_plan"]
            if plan["triplet"] != triplet:
                continue
            value = spec_string(plan["package"], triplet)
            specs.add(value)
            failed[value] = plan
            suffix = ",static" if plan["linkage"] == "static" else ""
            representative = spec_string(f"ffmpeg[all-gpl{suffix}]", triplet)
            if parse_spec(representative) in configured:
                specs.add(representative)
        for value in sorted(specs):
            graph = cached_abis(job_for(value, data), port)
            previous = failed.get(value, {})
            old_abi = previous.get("abi_hash")
            if old_abi and old_abi != graph[f"ffmpeg_{triplet}"]:
                print(f"Original failed ABI differs on the current Runner for {value}: "
                      f"{old_abi} -> {graph[f'ffmpeg_{triplet}']}", flush=True)
            old_graph = previous.get("native_graph_sha256")
            if old_graph:
                from ..native_abi import graph_digest
                if old_graph != graph_digest(graph):
                    print(f"Original native graph differs on the current Runner for {value}", flush=True)
    ready.write_text(json.dumps(bindings()), encoding="utf-8")
    print("Repair dependency environment ready.", flush=True)


def _run(args: list[str], *, env: dict, log: Path, cwd: Path = ROOT) -> None:
    """Stream build output and retain its log, without passing model/GitHub secrets."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w", encoding="utf-8") as stream:
        with subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace") as proc:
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


def _layout_paths() -> tuple[Path, Path, Path]:
    root = runtime_dir()
    return root / "installed", root / "buildtrees", root / "packages"


def _native_paths() -> list[str]:
    installed, buildtrees, packages = _layout_paths()
    return [f"--x-install-root={installed}", f"--x-buildtrees-root={buildtrees}",
            f"--x-packages-root={packages}"]


def _remove_targets(triplet: str, env: dict, ports: tuple[str, ...] = ("ffmpeg-tester", "ffmpeg")) -> None:
    installed, _, _ = _layout_paths()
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
        _run(vcpkg_command(["remove", *targets, "--recurse", f"--overlay-triplets={ROOT / 'triplets'}", *_native_paths()], env=env),
             env=env, log=runtime_dir() / "remove.log")


def verify_outputs(job: dict, abi: str) -> dict:
    installed, buildtrees, packages = _layout_paths()
    triplet = job["triplet"]
    package = packages / f"ffmpeg_{triplet}"
    _verify_native_package_abi(package, "ffmpeg", abi)
    _, _, features, _ = _read_control(package)
    features -= {"core"}
    if features != set(job["features"]) or _layout(package) != job["linkage"]:
        raise BuildFailure("Installed FFmpeg feature closure or linkage differs from the selected target")
    prefix = installed / triplet
    _verify_native_package_abi(prefix, "ffmpeg", abi)
    tools = prefix / "tools" / "ffmpeg"
    libs = sorted(_sdk_modules(prefix, required=job["features"], installed=True))
    if _sdk_modules(prefix / "debug", required=job["features"], installed=True) != set(libs):
        raise BuildFailure("Release/Debug Tester module inventory differs")
    expected = {name + ".exe" for name in tester_targets(libs)}
    testers = {}
    for cfg, suffix in (("release", "rel"), ("debug", "dbg")):
        folder = buildtrees / "ffmpeg-tester" / f"{triplet}-{suffix}"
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
    runtime = {"status": "skipped", "reason": "host_architecture_incompatible"}
    execute = can_execute(triplet)
    if triplet in _NATIVE_RUNTIME and not execute:
        raise EnvironmentFailure("Required native x64/x86 runtime execution is unavailable")
    if execute:
        from ..sdk_validation import _runtime_env
        def isolated(bin_dir: Path) -> dict:
            return {k: v for k, v in _runtime_env(bin_dir).items()
                    if k.upper() not in _PRIVATE_RUNNER_ENV}
        smoke = runtime_dir() / "smoke"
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
            pkgconf=installed / "x64-windows/tools/pkgconf/pkgconf.exe")
        assert_installed_evidence(consumer_cases, libs, linkage=job["linkage"], runtime=runtime["status"])
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise BuildFailure(f"Independent SDK consumer validation failed: {exc}") from exc
    return {"spec": spec_string(job["package"], triplet), "abi_hash": abi,
            "ffmpeg_build": "passed", "consumer_compile_link": "passed",
            "binary_inspection": "passed", "tester_targets": {k: len(v) for k, v in testers.items()},
            "tester_modules": libs,
            "tester_cases": {k: sorted(p.stem for p in v) for k, v in testers.items()},
            "runtime": runtime, "consumer_cases": consumer_cases, "external_dependency_builds": 0}


def candidate_tree(data: dict) -> str:
    root = source_root()
    paths = check_worktree(data["target_yaml"], data["base_sha"], root, allow_empty=True)
    if paths:
        subprocess.run(["git", "add", "--", *paths], cwd=root, check=True)
    return subprocess.check_output(["git", "write-tree"], cwd=root, text=True).strip()


def build(value: str, *, clean: bool = False) -> dict:
    data = context()
    job = job_for(value, data)
    port = prepare_port(data)
    tree = candidate_tree(data)
    triplet = job["triplet"]
    env = build_env(triplet)
    installed, buildtrees, packages = _layout_paths()
    root = runtime_dir()
    state = root / "active-spec.txt"
    current = spec_string(job["package"], triplet)
    (root / "last-result.json").unlink(missing_ok=True)
    if clean or not state.is_file() or state.read_text(encoding="utf-8") != current:
        for path in (installed, buildtrees, packages):
            _remove(path)
    else:
        _remove_targets(triplet, env)
    for name in ("ffmpeg", "ffmpeg-tester"):
        _remove(buildtrees / name)
        _remove(packages / f"{name}_{triplet}")
    state.write_text(current, encoding="utf-8")
    log = root / "build.log"
    try:
        restored = restore_dependencies(job, cache_dir(triplet), port=port, installed=installed,
                                        paths=_native_paths(), env=env, candidate=True,
                                        run=lambda args: _run(args, env=env, log=root / "restore-dependencies.log"))
        abi = restored[f"ffmpeg_{triplet}"]
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        raise EnvironmentFailure(str(exc)) from exc
    error = None
    try:
        install_target(job, port=port, paths=_native_paths(), env=env,
                       run=lambda args: _run(args, env=env, log=log))
    except BuildFailure as exc:
        error = exc
    try:
        verify_no_dependency_builds(job, buildtrees)
    except RuntimeError as exc:
        raise EnvironmentFailure(str(exc)) from exc
    if error:
        from .policy import INFRA_ERROR, VCPKG_PACKAGE_FAILURE, TARGET_PORTS
        text = log.read_text(encoding="utf-8", errors="replace")
        if INFRA_ERROR.search(text) or any(name.lower() not in TARGET_PORTS for name in VCPKG_PACKAGE_FAILURE.findall(text)):
            raise EnvironmentFailure(str(error))
        raise error
    result = verify_outputs(job, abi)
    if candidate_tree(data) != tree:
        raise BuildFailure("Candidate changed during the local build")
    result["tree"] = tree
    (root / "last-result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def test(value: str, *, rebuild_tester: bool = True) -> dict:
    """Re-run consumer tests (or smoke only) on the exact active candidate."""
    data = context()
    job = job_for(value, data)
    port = prepare_port(data)
    triplet = job["triplet"]
    abis = cached_abis(job, port)
    abi = abis[f"ffmpeg_{triplet}"]
    current = spec_string(job["package"], triplet)
    root = runtime_dir()
    previous = root / "last-result.json"
    tree = candidate_tree(data)
    if not previous.is_file() or json.loads(previous.read_text(encoding="utf-8")).get("tree") != tree:
        raise BuildFailure("Build the current candidate before testing it")
    state = root / "active-spec.txt"
    if not state.is_file() or state.read_text(encoding="utf-8") != current:
        raise BuildFailure("Build the selected variant first")
    previous.unlink(missing_ok=True)
    installed, buildtrees, packages = _layout_paths()
    _verify_native_package_abi(packages / f"ffmpeg_{triplet}", "ffmpeg", abi)
    if rebuild_tester:
        env = build_env(triplet)
        _remove_targets(triplet, env, ("ffmpeg-tester",))
        _remove(buildtrees / "ffmpeg-tester")
        _remove(packages / f"ffmpeg-tester_{triplet}")
        tester = f"ffmpeg-tester_{triplet}"
        if installed_abis(installed) != {key: value for key, value in abis.items() if key != tester}:
            raise EnvironmentFailure("Installed dependency/FFmpeg ABI graph differs before Tester rebuild")
        try:
            require_target_plan(job, port=port, paths=_native_paths(), env=env, expected={tester})
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
            raise EnvironmentFailure(str(exc)) from exc
        try:
            install_target(job, port=port, paths=_native_paths(), env=env,
                           run=lambda args: _run(args, env=env, log=root / "tester.log"))
        finally:
            try:
                verify_no_dependency_builds(job, buildtrees)
            except RuntimeError as exc:
                raise EnvironmentFailure(str(exc)) from exc
    result = verify_outputs(job, abi)
    if candidate_tree(data) != tree:
        raise BuildFailure("Candidate changed during local testing")
    result["tree"] = tree
    (root / "last-result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def record_feedback(action: str, spec: str, operation) -> dict:
    """Retain each native attempt's logs and result, including failures."""
    from .repair import redact
    root = runtime_dir()
    logs = root / "pi" / "build-logs"
    logs.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=f"{time.time_ns()}-{action}-", dir=logs))
    started = time.time_ns()
    outcome = {"action": action, "spec": spec}
    try:
        result = operation()
        outcome.update(status="passed", result=result)
        return result
    except Exception as exc:
        outcome.update(status="failed", error=str(exc))
        raise
    finally:
        # vcpkg's stdout alone often contains only paths to compiler logs.
        # Copy freshly written native logs before the next build removes them.
        paths = [root / name for name in ("build.log", "restore-dependencies.log", "tester.log", "remove.log")]
        for directory in (root / "buildtrees" / "ffmpeg", root / "buildtrees" / "ffmpeg-tester", root / "smoke"):
            if directory.is_dir():
                paths.extend(p for p in directory.rglob("*") if p.suffix.lower() in (".log", ".err", ".out"))
        for path in paths:
            if (not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root.resolve())
                    or path.stat().st_mtime_ns < started):
                continue
            dest = folder / path.relative_to(root)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with path.open(encoding="utf-8", errors="replace") as source, dest.open("w", encoding="utf-8") as stream:
                for line in source:
                    stream.write(redact(line))
        (folder / "outcome.log").write_text(redact(json.dumps(outcome, indent=2)), encoding="utf-8")
        print(f"[Build feedback] {action} {spec}: {outcome['status']}", flush=True)


def status() -> dict:
    data = context()
    file = runtime_dir() / "last-result.json"
    return {"target": data["target_yaml"], "triplets": data["triplets"],
            "runtime_targets": [t for t in data["triplets"] if can_execute(t)],
            "last_result": json.loads(file.read_text(encoding="utf-8")) if file.is_file() else None}

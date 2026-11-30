"""Plan and populate a shared cache from native vcpkg dependency graphs.

Global preparation resolves a generated dependency-only Port; standalone
and repair paths can use exact observed target graphs. No synthetic ABI or
arbitrary union of incompatible feature profiles. Direct installation
batches are independently verified by vcpkg before they may build.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import zipfile
import zlib
from pathlib import Path

from ffvcpkg import command as vcpkg_command, environment

from .native_abi import abi_identifier, graph_digest, native_abi_query
from .port import ffmpeg_port_name
from .targets import load_targets
from .versions import GENERATED_PORTS, ROOT, TRIPLETS, has_source, versions

TARGET_PORTS = frozenset({"ffmpeg", "ffmpeg-tester"})
DEFAULT_PLAN = GENERATED_PORTS / "seed-plan.json"
_SPEC = re.compile(r"([a-z0-9][a-z0-9-]*)\[([a-z0-9,-]+)\]:([a-z0-9][a-z0-9-]*)")
_ABI = re.compile(r"[0-9a-f]{64}")


def external_batch(abis: dict[str, str], specs: dict[str, str], triplet: str) -> dict:
    if set(abis) != set(specs):
        raise ValueError("Native ABI and package spec graphs differ")
    targets = {f"ffmpeg_{triplet}", f"ffmpeg-tester_{triplet}"}
    if not targets.issubset(abis):
        raise ValueError("Native target graph missing FFmpeg or Tester")
    forbidden = {k for k in abis if abi_identifier(k)[0] in TARGET_PORTS} - targets
    if forbidden:
        raise ValueError("Unexpected target package in native dependency graph")
    batch = {"abis": {k: v for k, v in abis.items() if k not in targets},
             "specs": {k: v for k, v in specs.items() if k not in targets}}
    validate_batch(batch)
    return batch


def validate_batch(batch: dict) -> None:
    if set(batch) != {"abis", "specs"} or not batch["abis"] or set(batch["abis"]) != set(batch["specs"]):
        raise ValueError("Incomplete external dependency batch")
    for key, abi in batch["abis"].items():
        name, triplet = abi_identifier(key)
        spec = _SPEC.fullmatch(batch["specs"][key])
        if (name in TARGET_PORTS or name == "ffmpeg-deps" or not _ABI.fullmatch(abi) or not spec or
                (spec[1], spec[3]) != (name, triplet) or
                "core" not in spec[2].split(",")):
            raise ValueError(f"Invalid external dependency ABI/spec: {key}")


def abi_set(batches: list[dict]) -> set[str]:
    if not batches:
        raise ValueError("Empty dependency plan")
    for batch in batches:
        validate_batch(batch)
    return {abi for batch in batches for abi in batch["abis"].values()}


def seed_hash(batches: list[dict]) -> str:
    return hashlib.sha256("\n".join(sorted(abi_set(batches))).encode("utf-8")).hexdigest()


def _pairs(batches: list[dict]) -> set[tuple[str, str]]:
    return {pair for batch in batches for pair in batch["abis"].items()}


def _unique(batches: list[dict]) -> list[dict]:
    return list({graph_digest(batch): batch for batch in batches}.values())


def select_batches(batches: list[dict]) -> list[dict]:
    """Cover all external ABIs using only observed native target graphs.

    Equal package ABI/specs do not imply co-installability: unrelated Ports
    can own identical installed files. A synthetic union can pass dry-run
    but fail during installation. Never create such a union. Choose original
    graphs that cover the complete package/ABI/spec set instead.
    """
    candidates = _unique(batches)
    for batch in candidates:
        validate_batch(batch)
    def entries(batch):
        return {(key, abi, batch["specs"][key]) for key, abi in batch["abis"].items()}
    remaining = set().union(*(entries(batch) for batch in candidates))
    selected = []
    while remaining:
        best = min(candidates, key=lambda batch: (-len(entries(batch) & remaining),
                                                  len(batch["abis"]), graph_digest(batch)))
        covered = entries(best) & remaining
        if not covered:
            raise RuntimeError("Native dependency batch selection lost ABI coverage")
        remaining -= covered
        selected.append(best)
        candidates.remove(best)
    if _pairs(selected) != _pairs(batches):
        raise RuntimeError("Dependency batch selection lost native ABI coverage")
    return selected


def verify_batch(batch: dict, triplet: str, *, binary: Path | None = None,
                 evidence: Path | None = None) -> None:
    validate_batch(batch)
    specs: dict[str, str] = {}
    actual = native_abi_query(sorted(batch["specs"].values()), triplet,
                             binary=binary, specs=specs, evidence=evidence)
    if actual != batch["abis"] or specs != batch["specs"]:
        missing = set(batch["abis"].items()) - set(actual.items())
        unexpected = set(actual.items()) - set(batch["abis"].items())
        raise RuntimeError(f"Direct dependency ABI drift for {triplet}: "
                           f"missing={sorted(missing)}, unexpected={sorted(unexpected)}, "
                           f"specs_equal={specs == batch['specs']}")


def _manifest_signature(manifest: dict, roots: tuple[str, ...]) -> str:
    # Only remove fields irrelevant to dependency resolution. A requested leaf
    # with no dependency/support metadata (e.g. static) cannot alter external
    # dependencies. Keep every dependency edge, platform and default feature.
    graph = {k: v for k, v in manifest.items() if k not in
             {"version", "version-string", "version-semver", "version-date",
              "port-version", "description", "homepage", "license", "maintainers"}}
    graph["features"] = {k: {n: v for n, v in f.items() if n != "description"}
                         for k, f in graph.get("features", {}).items()}
    selected = [f for f in roots if f not in graph["features"] or graph["features"][f]]
    return graph_digest({"manifest": graph, "roots": sorted(selected)})


def seed_identity(*, triplet: str, overlay: Path = GENERATED_PORTS,
                  binary: Path | None = None, evidence: Path | None = None,
                  dependency_batches: dict | None = None) -> tuple[str, dict]:
    """Derive required ABI coverage from the actual generated version Ports."""
    if triplet not in TRIPLETS:
        raise ValueError(f"Unsupported FFmpeg Triplet: {triplet}")
    names = [v for v in versions() if has_source(v)]
    if (overlay / ffmpeg_port_name("master") / "vcpkg.json").is_file():
        names.append("master")
    targets = [t for t in load_targets() if t.triplet == triplet]
    if not names or not targets:
        raise ValueError(f"No supported dependency targets for {triplet}")
    groups: dict[str, list[tuple[str, str]]] = {}
    for name in names:
        port = overlay / ffmpeg_port_name(name)
        manifest = json.loads((port / "vcpkg.json").read_text(encoding="utf-8"))
        if manifest.get("name") != "ffmpeg":
            raise ValueError(f"Expected stable ffmpeg Port: {name}")
        for target in targets:
            signature = _manifest_signature(manifest, target.roots)
            groups.setdefault(signature, []).append((name, target.package))
    original = []
    for index, group in enumerate(groups.values()):
        observed = [dependency_batches[(name, triplet, package)] for name, package in group
                    if dependency_batches is not None and (name, triplet, package) in dependency_batches]
        if observed:
            # Reuse actual native graphs, including any distinct observations;
            # never substitute a synthetic feature union.
            original.extend(observed)
            continue
        name, package = group[0]
        specs: dict[str, str] = {}
        graph = native_abi_query([package, "ffmpeg-tester"], triplet,
                                 port_overlay=overlay / ffmpeg_port_name(name), binary=binary,
                                 specs=specs, evidence=evidence / f"target-{index}" if evidence else None)
        original.append(external_batch(graph, specs, triplet))
    batches = select_batches(original)
    # A direct native request must preserve the original graph exactly.
    for index, batch in enumerate(batches):
        verify_batch(batch, triplet, binary=binary,
                     evidence=evidence / f"direct-{index}" if evidence else None)
    result = {"triplet": triplet, "batches": batches}
    result["key"] = seed_hash(batches)
    return result["key"], result


def aggregate_seed_identity(*, triplet: str, port: Path, features: list[str],
                            binary: Path | None = None,
                            evidence: Path | None = None) -> tuple[str, dict]:
    """Resolve maximal declared profiles once; omit the virtual package ABI."""
    from time import perf_counter
    if triplet not in TRIPLETS or not features or len(features) != len(set(features)):
        raise ValueError("Invalid aggregate Seed profiles")
    batches = []
    for feature in features:
        if not re.fullmatch(re.escape(triplet) + r"-[1-9][0-9]*", feature):
            raise ValueError("Invalid aggregate Seed feature")
        started = perf_counter()
        specs = {}
        abis = native_abi_query([f"ffmpeg-deps[{feature}]"], triplet,
                               port_overlay=port, binary=binary, specs=specs,
                               evidence=evidence / feature if evidence else None)
        virtual = f"ffmpeg-deps_{triplet}"
        if set(abis) != set(specs) or virtual not in abis:
            raise ValueError("Native aggregate dependency graph is incomplete")
        batch = {"abis": {k: v for k, v in abis.items() if k != virtual},
                 "specs": {k: v for k, v in specs.items() if k != virtual}}
        validate_batch(batch)
        batches.append(batch)
        print(f"Seed {feature}: {len(batch['abis'])} native dependencies in {perf_counter()-started:.2f}s", flush=True)
    # Preparation verifies the exact native direct requests before any build.
    # Each version additionally checks its actual graph and falls back if
    # native dependency features or ABIs differ from this aggregate.
    selected = select_batches(batches)
    result = {"triplet": triplet, "batches": selected, "key": seed_hash(selected)}
    return result["key"], result


def validate_plan(plan: dict, triplet: str, expected: str | None = None) -> dict:
    if triplet not in TRIPLETS:
        raise ValueError(f"Unsupported FFmpeg Triplet: {triplet}")
    if not isinstance(plan, dict) or set(plan) != {"triplet", "batches", "key"}:
        raise ValueError("Invalid dependency plan")
    if plan["triplet"] != triplet or seed_hash(plan["batches"]) != plan["key"]:
        raise ValueError("Invalid dependency plan identity")
    if expected is not None and plan["key"] != expected:
        raise RuntimeError(f"Seed plan identity mismatch for {triplet}: planned {expected}, actual {plan['key']}")
    return plan


class SeedCoverageError(RuntimeError):
    """A valid shared Seed does not cover the current native target graph."""


def verify_target_coverage(plans: dict, evidence: Path) -> int:
    """Check every actual target scan against the shared external ABI union."""
    graphs = sorted(evidence.rglob("graph.json"))
    if not graphs:
        raise ValueError("Missing actual target ABI evidence")
    count = 0
    for path in graphs:
        graph = json.loads(path.read_text(encoding="utf-8"))
        targets = [abi_identifier(k)[1] for k in graph if abi_identifier(k)[0] == "ffmpeg"]
        if len(targets) != 1:
            raise ValueError("Expected exactly one FFmpeg target in ABI evidence")
        triplet = targets[0]
        plan = validate_plan(plans[triplet], triplet)
        if f"ffmpeg-tester_{triplet}" not in graph:
            raise ValueError("Missing Tester ABI evidence")
        targets = {f"ffmpeg_{triplet}", f"ffmpeg-tester_{triplet}"}
        if {k for k in graph if abi_identifier(k)[0] in TARGET_PORTS} != targets:
            raise ValueError("Unexpected target package in ABI evidence")
        external = {(k, v) for k, v in graph.items() if k not in targets}
        if not external or external - _pairs(plan["batches"]):
            raise SeedCoverageError(f"Seed missing actual target ABI coverage: {path}: "
                               f"{sorted(external - _pairs(plan['batches']))}")
        count += 1
    return count


def load_seed_plan(path: Path, triplet: str, expected: str | None = None) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    return validate_plan(data[triplet], triplet, expected)


class CacheUnavailable(RuntimeError):
    """The native cache cannot supply the current dependency graph."""

    def __init__(self, message: str, abis=()):
        super().__init__(message)
        self.abis = set(abis)


def require_seed_archives(plan: dict, cache: Path) -> set[str]:
    missing = []
    required = abi_set(plan["batches"])
    for abi in sorted(required):
        archive = cache / abi[:2] / (abi + ".zip")
        if not archive.is_file() or not archive.stat().st_size:
            missing.append(abi)
    if missing:
        raise CacheUnavailable(f"Seed cache incomplete: {len(missing)} native ABI archives absent\n" +
                           "\n".join(missing), missing)
    return required



def export_seed_archives(plan: dict, cache: Path, destination: Path) -> None:
    """Export just this plan's verified ABI archives without pruning the shared cache."""
    import shutil
    required = require_seed_archives(plan, cache)
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    for abi in sorted(required):
        relative = Path(abi[:2]) / (abi + ".zip")
        target = destination / relative
        target.parent.mkdir(exist_ok=True)
        try:
            os.link(cache / relative, target)
        except OSError:
            shutil.copyfile(cache / relative, target)


def prune_seed_cache(plan: dict, cache: Path) -> int:
    """Remove obsolete ABI archives only in the explicitly supplied CI cache.

    Never call this on the shared local/repair cache (which may contain other
    Triplets). Only vcpkg files-provider archive names are eligible.
    """
    required = require_seed_archives(plan, cache)
    removed = 0
    for archive in cache.glob("*/*.zip"):
        if (not archive.is_symlink() and not archive.parent.is_symlink() and
                _ABI.fullmatch(archive.stem) and archive.parent.name == archive.stem[:2] and
                archive.stem not in required):
            archive.unlink()
            removed += 1
    return removed

def prepare_seed(*, triplet: str, overlay: Path = GENERATED_PORTS,
                 binary: Path | None = None, install_root: Path | None = None,
                 only_downloads: bool = False, plan: dict | None = None,
                 cache_only: bool = False, cache_dir: Path | None = None,
                 evidence: Path | None = None) -> tuple[str, ...]:
    """Execute validated external-only batches in isolated installation roots."""
    if triplet not in TRIPLETS:
        raise ValueError(f"Unsupported FFmpeg Triplet: {triplet}")
    if only_downloads and cache_only:
        raise ValueError("Download-only and cache-only are mutually exclusive")
    if plan is None:
        _, plan = seed_identity(triplet=triplet, overlay=overlay, binary=binary, evidence=evidence)
    validate_plan(plan, triplet)
    if cache_only:
        if cache_dir is None:
            raise ValueError("Cache-only Seed requires an explicit binary cache")
        require_seed_archives(plan, cache_dir)
    root = install_root or Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir())) / "ffbuild-seed-roots"
    completed = []
    for index, batch in enumerate(plan["batches"]):
        if not only_downloads:
            verify_batch(batch, triplet, binary=binary,
                         evidence=evidence / f"batch-{index}" if evidence else None)
        _execute_batch(batch, triplet, index=index, total=len(plan["batches"]),
                       binary=binary, root=root, cache_dir=cache_dir,
                       only_downloads=only_downloads, read_only=cache_only)
        completed.append(graph_digest(batch))
    return tuple(completed)


def _execute_batch(batch: dict, triplet: str, *, index: int, total: int,
                   binary: Path | None, root: Path, cache_dir: Path | None,
                   only_downloads: bool = False, read_only: bool = False) -> None:
    from .cache_guard import installed_abis
    root.mkdir(parents=True, exist_ok=True)
    env = environment()
    if cache_dir is not None:
        env["VCPKG_BINARY_SOURCES"] = f"clear;files,{cache_dir.resolve()},{'read' if read_only else 'readwrite'}"
    with tempfile.TemporaryDirectory(prefix=f"seed-{index}-", dir=root) as temporary:
        arguments = ["install", *sorted(batch["specs"].values()), f"--triplet={triplet}",
                     "--recurse", f"--x-install-root={temporary}",
                     f"--overlay-ports={(ROOT / 'ports').resolve()}",
                     f"--overlay-triplets={(ROOT / 'triplets').resolve()}",
                     "--no-print-usage"]
        if only_downloads:
            arguments.append("--only-downloads")
        elif read_only:
            arguments.extend(("--only-binarycaching", "--clean-packages-after-build"))
        else:
            arguments.extend(("--clean-buildtrees-after-build", "--clean-packages-after-build"))
        phase = "download" if only_downloads else ("verify" if read_only else "populate")
        print(f"vcpkg Seed {triplet}: {phase} batch {index + 1}/{total}", flush=True)
        try:
            subprocess.run(vcpkg_command(arguments, binary=binary, env=env),
                           cwd=ROOT, env=env, check=True)
        except subprocess.CalledProcessError as exc:
            if read_only:
                raise CacheUnavailable(f"Native cache restore failed for batch {index + 1}", batch["abis"].values()) from exc
            raise
        if not only_downloads and installed_abis(Path(temporary)) != batch["abis"]:
            raise CacheUnavailable(f"Installed dependency ABIs differ from batch {index + 1}", batch["abis"].values())


def discard_damaged_archives(batches: list[dict], cache: Path, affected: set[str]) -> int:
    """Remove only demonstrably damaged local files after a failed restore.

    The native files provider deliberately does not replace an existing ZIP.
    Normal cache hits and successful population never run this recovery scan.
    """
    removed = 0
    packages = {abi: abi_identifier(key)[0] for batch in batches
                for key, abi in batch["abis"].items() if abi in affected}
    for abi, package in packages.items():
        if not _ABI.fullmatch(abi):
            raise ValueError("Invalid cache archive identity")
        archive = cache / abi[:2] / (abi + ".zip")
        if not archive.is_file() or archive.is_symlink() or archive.parent.is_symlink():
            continue
        try:
            with zipfile.ZipFile(archive) as z:
                info = z.read(f"share/{package}/vcpkg_abi_info.txt")
                damaged = hashlib.sha256(info).hexdigest() != abi or z.testzip() is not None
        except (zipfile.BadZipFile, KeyError, EOFError, zlib.error):
            damaged = True
        if damaged:
            archive.unlink()
            removed += 1
            print(f"Removed damaged local dependency archive: {package} {abi}", flush=True)
    return removed


def populate_cache(*, triplet: str, plan: dict, cache_dir: Path,
                   evidence: Path | None = None, binary: Path | None = None,
                   install_root: Path | None = None) -> bool:
    """Fill missing/unusable archives and verify each batch independently."""
    validate_plan(plan, triplet)
    root = install_root or Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir())) / "ffbuild-seed-roots"
    refreshed = False
    for index, batch in enumerate(plan["batches"]):
        verify_batch(batch, triplet, binary=binary,
                     evidence=evidence / f"batch-{index}" if evidence else None)
        options = dict(index=index, total=len(plan["batches"]), binary=binary,
                       root=root, cache_dir=cache_dir)
        # A different cache key does not mean that a batch needs population.
        # Skip an inevitably failing native restore only if archives are absent.
        archives = [cache_dir / abi[:2] / (abi + ".zip") for abi in set(batch["abis"].values())]
        complete = True
        for path in archives:
            if not path.is_file():
                complete = False
            elif path.stat().st_size == 0:
                complete = False
                if not path.is_symlink() and not path.parent.is_symlink():
                    path.unlink()
        if complete:
            try:
                _execute_batch(batch, triplet, **options, read_only=True)
                continue
            except CacheUnavailable as exc:
                print(f"Refreshing native dependency cache: {exc}", flush=True)
                discard_damaged_archives([batch], cache_dir, exc.abis)
        _execute_batch(batch, triplet, **options)
        try:
            _execute_batch(batch, triplet, **options, read_only=True)
        except CacheUnavailable as exc:
            if not discard_damaged_archives([batch], cache_dir, exc.abis):
                raise
            _execute_batch(batch, triplet, **options)
            _execute_batch(batch, triplet, **options, read_only=True)
        refreshed = True
    return refreshed

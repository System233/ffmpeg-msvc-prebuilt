"""One source of truth for FFmpeg YAML inheritance and port generation."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .port import ffmpeg_port_name, generate_port
from .spec import read_spec, resolve_features

ROOT = Path(__file__).resolve().parents[2]
GENERATED_PORTS = ROOT / "_work" / "ffbuild" / "generated-ports"
from .native_platform import PE_MACHINE

# Supported binary architectures, not the configured CI selection.
TRIPLETS = tuple(sorted(PE_MACHINE))
LICENSE_PROFILES = ("lgpl", "gpl", "nonfree")


def verification_source_root() -> Path:
    """Location reserved for the failed-source data in independent Verify."""
    if os.environ.get("GITHUB_JOB") == "verify" and os.environ.get("GITHUB_ACTIONS") == "true":
        return Path(os.environ["FFBUILD_REPAIR_DIR"]).resolve() / "candidate-source"
    return ROOT


def source_root() -> Path:
    """Before preparation, inspection uses the trusted checkout."""
    candidate = verification_source_root()
    return candidate if candidate.is_dir() else ROOT


def versions() -> list[str]:
    return sorted(
        (p.stem for p in (source_root() / "ffmpeg").glob("*.yaml") if p.stem not in {"base", "master"}),
        key=lambda s: tuple(int(x) for x in s.split(".")),
    )


def config(name: str) -> dict[str, Any]:
    return read_spec(name, directory=source_root() / "ffmpeg")[0]


def spec_files(name: str) -> set[str]:
    root = source_root()
    return {path.relative_to(root).as_posix() for path in read_spec(name, directory=root / "ffmpeg")[1]}


def has_source(name: str) -> bool:
    source = config(name).get("source", {})
    return bool(source.get("ref") and source.get("sha512"))


def latest_per_family(items: list[str]) -> list[str]:
    latest: dict[str, str] = {}
    for version in items:
        if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version):
            continue
        family = ".".join(version.split(".")[:2])
        if family not in latest or tuple(map(int, version.split("."))) > tuple(map(int, latest[family].split("."))):
            latest[family] = version
    return [latest[key] for key in sorted(latest, key=lambda s: tuple(map(int, s.split("."))))]


def maintained_versions(items: list[str]) -> list[str]:
    """Latest release in every major, plus latest release of every LTS line."""
    from .identity import is_lts
    latest = {}
    for version in items:
        if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version):
            continue
        number = tuple(map(int, version.split(".")))
        number += (0,) * (3 - len(number))
        key = number[0]
        if key not in latest or number > latest[key][0]:
            latest[key] = (number, version)
    selected = {value[1] for value in latest.values()}
    selected.update(latest_per_family([v for v in items if is_lts(v)]))
    return sorted(selected, key=lambda v: tuple(map(int, v.split("."))))


def generate_ports(names: list[str] | None = None, *, output: Path | None = None,
                   master: dict[str, str] | None = None,
                   include_deps: bool = False) -> list[Path]:
    """Generate selected Ports; 'deps' always covers all supported versions.

    The internal version-only default remains available to scan and repair.
    The public CLI requests include_deps for a full generation.
    """
    from .deps import DEPENDENCY_PORT, generate_dependency_port, is_dependency_port
    from .master import recipe_snapshot

    full = names is None
    selected = ([name for name in versions() if has_source(name)]
                if full else list(dict.fromkeys(names)))
    if full and master is not None:
        selected.append("master")
    want_deps = include_deps or "deps" in selected
    selected = [name for name in selected if name != "deps"]
    if not selected and not want_deps:
        raise ValueError("No source-backed FFmpeg versions selected")
    known = set(versions())
    for name in selected:
        if name != "master" and (name not in known or not has_source(name)):
            raise ValueError(f"Not a source-backed FFmpeg version: {name}")
    if ("master" in selected) != (master is not None):
        raise ValueError("Master generation requires a pinned source snapshot")

    destination = output or GENERATED_PORTS
    if destination.is_symlink():
        raise ValueError("Generated Port directory cannot be a symlink")
    destination = destination.resolve()
    if destination == ROOT or destination in ROOT.parents or (destination.exists() and not destination.is_dir()):
        raise ValueError("Invalid generated Port directory")
    if full and destination != GENERATED_PORTS.resolve() and destination.exists():
        # Explicit local output may not overwrite unrelated user files.
        for entry in destination.iterdir():
            if entry.is_symlink() or (entry.name != "seed-plan.json" and
                    not is_dependency_port(entry) and
                    not (entry.is_dir() and (entry / "vcpkg.json").is_file()
                         and (entry / "policy.cmake").is_file()
                         and (entry / "portfile.cmake").is_file())):
                raise ValueError(f"Output directory contains non-generated content: {entry.name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".generated-ports-", dir=destination.parent) as temporary:
        stage = Path(temporary)
        results = []
        for name in selected:
            pin = (dict(source_version=master["ref"], ref=master["commit"], sha512=master["sha512"])
                   if name == "master" else {})
            results.append(generate_port(name, destination=stage, source_root=source_root(), **pin))
        if want_deps:
            # Derive global dependencies from fresh generated manifests, never
            # from the existing output directory or the selected version subset.
            # Only the requested version Ports and deps leave the staging area.
            normalized = recipe_snapshot()
            available = dict(zip(selected, results))
            with tempfile.TemporaryDirectory(prefix="dependency-inputs-", dir=stage) as inputs:
                dependency_ports = []
                for name in [*(name for name in versions() if has_source(name)), "master"]:
                    if name in available and (name != "master" or master == normalized):
                        dependency_ports.append(available[name])
                    else:
                        pin = (dict(source_version=normalized["ref"], ref=normalized["commit"],
                                    sha512=normalized["sha512"]) if name == "master" else {})
                        dependency_ports.append(generate_port(name, destination=Path(inputs),
                                                              source_root=source_root(), **pin))
                dependency_port = stage / DEPENDENCY_PORT
                generate_dependency_port(dependency_ports, dependency_port)
                results.append(dependency_port)
        if full:
            # Replace the generated set, including any obsolete dependency plan.
            if destination.exists():
                shutil.rmtree(destination)
            stage.rename(destination)
        else:
            # Update selected directories without removing other generated Ports.
            destination.mkdir(parents=True, exist_ok=True)
            for port in results:
                target = destination / port.name
                if target.is_symlink() or (target.exists() and not target.is_dir()):
                    raise ValueError(f"Invalid generated Port directory: {target.name}")
                if port.name == DEPENDENCY_PORT and target.exists() and not is_dependency_port(target):
                    raise ValueError("Output directory contains non-generated content: " + target.name)
            for port in results:
                target = destination / port.name
                if target.exists():
                    shutil.rmtree(target)
                port.rename(target)
    return [destination / port.name for port in results]


def feature_version(name: str, source_version: str | None = None) -> str:
    if name != "master":
        return name
    if not source_version:
        raise ValueError("Master feature resolution requires a pinned source version")
    version = source_version.removeprefix("n").split("-", 1)[0]
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version):
        raise ValueError("Invalid pinned Master source version")
    return version


def dependency_names(name: str, license_: str, *, source_version: str | None = None) -> set[str]:
    compiled = resolve_features(config(name), feature_version(name, source_version))
    active = compiled.closure([f"all-{license_}"])
    all_packages = (entry for feature in active for entry in compiled.packages.get(feature, ()))
    names = {p if isinstance(p, str) else p.get("name", "") for p in all_packages}
    names.update(p if isinstance(p, str) else p.get("name", "")
                 for p in compiled.host_packages)
    return (names - {""}) | {"ffmpeg-tester"}


def validate_variant(name: str, license_: str, *, source_version: str | None = None) -> list[str]:
    try:
        compiled = resolve_features(config(name), feature_version(name, source_version))
        return compiled.policy_errors(compiled.closure([f"all-{license_}"]))
    except (ValueError, KeyError) as error:
        return [str(error)]

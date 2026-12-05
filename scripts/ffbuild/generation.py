"""Materialize a set of native Ports without coupling the version catalog to generation."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from .versions import ROOT, GENERATED_PORTS, versions, has_source, source_root
from .port import generate_port
from .deps import DEPENDENCY_PORT, generate_dependency_manifest, global_dependency_manifests, is_dependency_port


def generate_ports(names: list[str] | None = None, *, output: Path | None = None,
                   master: dict[str, str] | None = None,
                   include_deps: bool = False) -> list[Path]:
    """Generate selected Ports; 'deps' always covers all supported versions.

    The internal version-only default remains available to scan and repair.
    The public CLI requests include_deps for a full generation.
    """
    full = names is None
    selected = ([name for name in versions() if has_source(name)]
                if names is None else list(dict.fromkeys(names)))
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
            pin = {}
            if name == "master":
                if master is None:
                    raise ValueError("Master generation requires a pinned source snapshot")
                pin = dict(source_version=master["ref"],ref=master["commit"],sha512=master["sha512"])
            results.append(generate_port(name, destination=stage, source_root=source_root(), **pin))
        if want_deps:
            dependency_port = stage / DEPENDENCY_PORT
            generate_dependency_manifest(global_dependency_manifests(dict(zip(selected,results))),
                                         dependency_port)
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

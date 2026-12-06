"""Materialize a set of native Ports without coupling the version catalog to generation."""
from __future__ import annotations

import shutil
from collections.abc import Collection, Iterator
from contextlib import contextmanager
import tempfile
from pathlib import Path

from .versions import ROOT, GENERATED_PORTS, versions, has_source
from .port import ffmpeg_port_name
from .recipe import VersionRecipe
from .deps import DEPENDENCY_PORT, generate_dependency_manifest, global_dependency_manifests, is_dependency_port


@contextmanager
def generated_tree(destination: Path, names: Collection[str] | None = None) -> Iterator[Path]:
    """Stage generation, then replace the caller's owned output entries."""
    if destination.is_symlink():
        raise ValueError("Generated output cannot be a symlink")
    output = destination.resolve()
    if output == ROOT or output in ROOT.parents or (output.exists() and not output.is_dir()):
        raise ValueError("Invalid generated output directory")
    for name in names or ():
        path = output / name
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError("Invalid generated output namespace: " + name)
    output.parent.mkdir(parents=True,exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=".ffbuild-generation-",dir=output.parent))
    stage = scratch / "current"
    preserve = False
    try:
        stage.mkdir()
        yield stage
        output.mkdir(parents=True,exist_ok=True)
        namespaces = sorted(set(names) if names is not None else
                            {p.name for p in output.iterdir()} | {p.name for p in stage.iterdir()})
        backup = scratch / "previous"
        backup.mkdir()
        moved = []
        installed = []
        try:
            for name in namespaces:
                old = output / name
                if old.exists():
                    old.rename(backup/name)
                    moved.append(name)
            for name in namespaces:
                new = stage / name
                if new.exists():
                    new.rename(output/name)
                    installed.append(name)
        except OSError:
            try:
                for name in reversed(installed):
                    (output/name).rename(stage/name)
                for name in reversed(moved):
                    (backup/name).rename(output/name)
            except OSError as exc:
                # Do not destroy the only remaining copy of the old output.
                preserve = True
                raise RuntimeError(f"Generation rollback failed; retained output at {scratch}") from exc
            raise
    finally:
        if not preserve:
            shutil.rmtree(scratch)


def generate_ports(names: list[str] | None = None, *, output: Path | None = None,
                   master: dict[str, str] | None = None) -> list[Path]:
    """Generate selected Ports, or all releases, Master recipe and deps."""
    full = names is None
    selected = ([*(name for name in versions() if has_source(name)), "master", "deps"]
                if names is None else list(dict.fromkeys(names)))
    want_deps = "deps" in selected
    selected = [name for name in selected if name != "deps"]
    if not selected and not want_deps:
        raise ValueError("No source-backed FFmpeg versions selected")
    known = set(versions())
    for name in selected:
        if name != "master" and (name not in known or not has_source(name)):
            raise ValueError(f"Not a source-backed FFmpeg version: {name}")
    if master is not None and "master" not in selected:
        raise ValueError("Master source snapshot requires Master generation")

    destination = output or GENERATED_PORTS
    if full and destination.resolve() != GENERATED_PORTS.resolve() and destination.exists():
        # Explicit local output may not overwrite unrelated user files.
        for entry in destination.iterdir():
            if entry.is_symlink() or (not is_dependency_port(entry) and
                    not (entry.is_dir() and (entry / "vcpkg.json").is_file()
                         and (entry / "constraints.cmake").is_file()
                         and (entry / "portfile.cmake").is_file())):
                raise ValueError(f"Output directory contains non-generated content: {entry.name}")
    names_to_replace = [ffmpeg_port_name(name) for name in selected]
    if want_deps:
        names_to_replace.append(DEPENDENCY_PORT)
        existing = destination / DEPENDENCY_PORT
        if existing.exists() and not is_dependency_port(existing):
            raise ValueError("Output directory contains non-generated content: " + existing.name)
    with generated_tree(destination, None if full else names_to_replace) as stage:
        results = [VersionRecipe(name,stage).generate(master if name=="master" else None)
                   for name in selected]
        if want_deps:
            dependency_port = stage / DEPENDENCY_PORT
            generate_dependency_manifest(global_dependency_manifests(dict(zip(selected,results))),
                                         dependency_port)
            results.append(dependency_port)
    return [destination / port.name for port in results]

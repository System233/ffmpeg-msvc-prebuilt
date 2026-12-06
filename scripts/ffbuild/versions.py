"""One source of truth for FFmpeg YAML inheritance and port generation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .spec import read_spec
from .identity import RELEASE_VERSION

ROOT = Path(__file__).resolve().parents[2]
GENERATED_PORTS = ROOT / "_work" / "ffbuild" / "generated-ports"
from .native_platform import PE_MACHINE

# Supported binary architectures, not the configured CI selection.
TRIPLETS = tuple(sorted(PE_MACHINE))


def versions(directory: Path | None = None) -> list[str]:
    return sorted(
        (p.stem for p in (directory if directory is not None else ROOT / "ffmpeg").glob("*.yaml")
         if RELEASE_VERSION.fullmatch(p.stem)),
        key=lambda s: tuple(int(x) for x in s.split(".")),
    )


def config(name: str, *, directory: Path | None = None) -> dict[str, Any]:
    return read_spec(name, directory=directory if directory is not None else ROOT / "ffmpeg")[0]


def has_source(name: str, *, directory: Path | None = None) -> bool:
    source = config(name, directory=directory).get("source", {})
    return bool(source.get("ref") and source.get("sha512"))


def latest_per_family(items: list[str]) -> list[str]:
    latest: dict[str, str] = {}
    for version in items:
        if not RELEASE_VERSION.fullmatch(version):
            continue
        family = ".".join(version.split(".")[:2])
        if family not in latest or tuple(map(int, version.split("."))) > tuple(map(int, latest[family].split("."))):
            latest[family] = version
    return [latest[key] for key in sorted(latest, key=lambda s: tuple(map(int, s.split("."))))]


def maintained_versions(items: list[str]) -> list[str]:
    """Latest release in every major, plus latest release of every LTS line."""
    from .identity import is_lts
    latest: dict[int,tuple[tuple[int,...],str]] = {}
    for version in items:
        if not RELEASE_VERSION.fullmatch(version):
            continue
        number = tuple(map(int, version.split(".")))
        number += (0,) * (3 - len(number))
        key = number[0]
        if key not in latest or number > latest[key][0]:
            latest[key] = (number, version)
    selected = {value[1] for value in latest.values()}
    selected.update(latest_per_family([v for v in items if is_lts(v)]))
    return sorted(selected, key=lambda v: tuple(map(int, v.split("."))))


def maintained_source_versions(directory: Path | None = None) -> list[str]:
    return maintained_versions([v for v in versions(directory) if has_source(v,directory=directory)])

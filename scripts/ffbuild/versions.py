"""One source of truth for FFmpeg YAML inheritance and port generation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .spec import read_spec, resolve_features
from .identity import RELEASE_VERSION

ROOT = Path(__file__).resolve().parents[2]
GENERATED_PORTS = ROOT / "_work" / "ffbuild" / "generated-ports"
from .native_platform import PE_MACHINE

# Supported binary architectures, not the configured CI selection.
TRIPLETS = tuple(sorted(PE_MACHINE))


def source_root() -> Path:
    return ROOT


def versions(directory: Path | None = None) -> list[str]:
    return sorted(
        (p.stem for p in (directory if directory is not None else source_root() / "ffmpeg").glob("*.yaml")
         if RELEASE_VERSION.fullmatch(p.stem)),
        key=lambda s: tuple(int(x) for x in s.split(".")),
    )


def config(name: str, *, directory: Path | None = None) -> dict[str, Any]:
    return read_spec(name, directory=directory if directory is not None else source_root() / "ffmpeg")[0]


def spec_files(name: str) -> set[str]:
    root = source_root()
    return {path.relative_to(root).as_posix() for path in read_spec(name, directory=root / "ffmpeg")[1]}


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


def feature_version(name: str, source_version: str | None = None) -> str:
    if name != "master":
        return name
    if not source_version:
        raise ValueError("Master feature resolution requires a pinned source version")
    version = source_version.removeprefix("n").split("-", 1)[0]
    if not RELEASE_VERSION.fullmatch(version):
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

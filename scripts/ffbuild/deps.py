"""Generate a dependency-only Port from project declarations.
Profiles preserve separate dependency requests; vcpkg resolves the actual
transitive graph at install time. A cache miss can fall back to native build.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .spec import _platform_applies
from .targets import Target, load_targets
from .versions import ROOT

DEPENDENCY_PORT = "ffmpeg-deps"
_DESCRIPTION = "Generated FFmpeg dependency-only Port"


def is_dependency_port(port: Path) -> bool:
    """Recognize only the generator-owned directory for safe replacement."""
    if port.name != DEPENDENCY_PORT or port.is_symlink() or not port.is_dir():
        return False
    if {entry.name for entry in port.iterdir()} != {"vcpkg.json", "portfile.cmake", "copyright"}:
        return False
    if any(entry.is_symlink() or not entry.is_file() for entry in port.iterdir()):
        return False
    try:
        manifest = json.loads((port / "vcpkg.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and manifest.get("name") == DEPENDENCY_PORT and manifest.get("description") == _DESCRIPTION


def dependency_port_profiles(port: Path) -> dict[str, list[str]]:
    """Read the generated profile names used by native Seed planning."""
    if not is_dependency_port(port):
        raise ValueError("Expected a generated dependency-only Port")
    manifest = json.loads((port / "vcpkg.json").read_text(encoding="utf-8"))
    profiles = {}
    for feature in manifest["features"]:
        match = re.fullmatch(r"([a-z0-9-]+)-([1-9][0-9]*)", feature)
        if not match:
            raise ValueError(f"Invalid dependency profile: {feature}")
        profiles.setdefault(match[1], []).append(feature)
    return {triplet: sorted(names, key=lambda name: int(name.rsplit("-", 1)[1]))
            for triplet, names in profiles.items()}


def _declaration(entry: str | dict) -> dict:
    dep = {"name": entry} if isinstance(entry, str) else dict(entry)
    if not isinstance(dep.get("name"), str) or not dep["name"]:
        raise ValueError("Invalid dependency declaration")
    return dep


def dependency_profile(manifest: dict, target: Target, tester: dict) -> frozenset[str]:
    """Project selected FFmpeg and Tester roots onto external dependencies.

    Resolve only self-feature edges in the generated FFmpeg manifest.
    Preserve all external declaration fields, including platform expressions,
    host, requested features and default-features. Never expand third-party
    transitive dependencies ourselves.
    """
    if manifest.get("name") != "ffmpeg" or tester.get("name") != "ffmpeg-tester":
        raise ValueError("Invalid FFmpeg dependency profile manifests")
    roots = list(target.roots) + manifest.get("default-features", [])
    selected = set()
    declarations = set()

    def add(entry):
        dep = _declaration(entry)
        platform = dep.get("platform")
        # A conditional host dependency can use a different context; retain
        # it for native resolution. Target declarations keep their conditions.
        if platform and not dep.get("host") and not _platform_applies(platform, target.triplet):
            return
        if dep["name"] == "ffmpeg":
            if dep.get("host") or set(dep) - {"name", "features", "platform", "default-features"}:
                raise ValueError("Unsupported FFmpeg self-dependency declaration")
            roots.extend(dep.get("features", []))
            return
        if dep["name"] in ("ffmpeg-tester", DEPENDENCY_PORT):
            raise ValueError("Unexpected target package in dependency profile")
        declarations.add(json.dumps(dep, sort_keys=True, separators=(",", ":")))

    for entry in manifest.get("dependencies", []) + tester.get("dependencies", []):
        add(entry)
    while roots:
        feature = roots.pop()
        if feature in selected or feature == "core":
            continue
        selected.add(feature)
        if feature not in manifest.get("features", {}):
            raise ValueError(f"Missing FFmpeg dependency feature: {feature}")
        for entry in manifest["features"][feature].get("dependencies", []):
            add(entry)
    if not declarations:
        raise ValueError("Empty FFmpeg dependency profile")
    return frozenset(declarations)


def maximal_profiles(profiles: set[frozenset[str]]) -> list[frozenset[str]]:
    """Cover declaration subsets without joining incomparable profiles."""
    if not profiles:
        raise ValueError("No FFmpeg dependency profiles")
    return sorted((p for p in profiles if not any(p < q for q in profiles)),
                  key=lambda p: (-len(p), sorted(p)))


def generate_dependency_port(ports: list[Path], destination: Path, *,
                             targets: tuple[Target, ...] | None = None,
                             tester: dict | None = None) -> dict[str, list[str]]:
    """Emit a virtual Port with isolated features per architecture/profile."""
    manifests = [json.loads((port / "vcpkg.json").read_text(encoding="utf-8")) for port in ports]
    return generate_dependency_manifest(manifests, destination, targets=targets, tester=tester)


def generate_dependency_manifest(manifests: list[dict], destination: Path, *,
                                 targets: tuple[Target, ...] | None = None,
                                 tester: dict | None = None) -> dict[str, list[str]]:
    targets = load_targets() if targets is None else targets
    if tester is None:
        tester = json.loads((ROOT / "ports/ffmpeg-tester/vcpkg.json").read_text(encoding="utf-8"))
    if not manifests or not targets:
        raise ValueError("No generated FFmpeg Ports or dependency targets")
    features = {}
    by_triplet = {}
    for triplet in sorted({target.triplet for target in targets}):
        profiles = {dependency_profile(manifest, target, tester)
                    for manifest in manifests for target in targets if target.triplet == triplet}
        maximal = maximal_profiles(profiles)
        names = []
        for index, profile in enumerate(maximal, 1):
            name = f"{triplet}-{index}"
            names.append(name)
            features[name] = {
                "description": f"FFmpeg dependency profile {index} for {triplet}",
                "dependencies": [json.loads(entry) for entry in sorted(profile)],
            }
        by_triplet[triplet] = names
        print(f"Dependency profiles {triplet}: {len(profiles)} distinct, {len(maximal)} maximal", flush=True)
    destination.mkdir(parents=True, exist_ok=True)
    manifest = {"name": DEPENDENCY_PORT, "version": "1.0.0",
                "description": _DESCRIPTION,
                "features": features}
    (destination / "vcpkg.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (destination / "portfile.cmake").write_text(
        'file(INSTALL "${CMAKE_CURRENT_LIST_DIR}/copyright" DESTINATION "${CURRENT_PACKAGES_DIR}/share/${PORT}")\n',
        encoding="utf-8")
    (destination / "copyright").write_text(
        "FFmpeg dependency packages: see individual package copyrights.\n", encoding="utf-8")
    return by_triplet

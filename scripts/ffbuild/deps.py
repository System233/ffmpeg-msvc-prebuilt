"""Generate a dependency-only Port from project declarations.
Profiles preserve separate dependency requests; vcpkg resolves the actual
transitive graph at install time. A cache miss can fall back to native build.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .spec import _platform_applies
from .identity import FFMPEG_PORT, TESTER_PORT
from .targets import Target, load_targets, ci_setting
from .versions import ROOT, versions, has_source
from .recipe import digest, tree_hash, resolver_recipe, triplet_recipe

DEPENDENCY_PORT = "ffmpeg-deps"
SEED_FILENAME = "seed.json"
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
    profiles: dict[str,list[str]] = {}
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
    if manifest.get("name") != FFMPEG_PORT or tester.get("name") != TESTER_PORT:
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
        if dep["name"] == FFMPEG_PORT:
            if dep.get("host") or set(dep) - {"name", "features", "platform", "default-features"}:
                raise ValueError("Unsupported FFmpeg self-dependency declaration")
            roots.extend(dep.get("features", []))
            return
        if dep["name"] in (TESTER_PORT, DEPENDENCY_PORT):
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


def generate_dependency_manifest(manifests: list[dict], destination: Path, *,
                                 targets: tuple[Target, ...] | None = None,
                                 tester: dict | None = None) -> dict[str, list[str]]:
    targets = load_targets() if targets is None else targets
    if tester is None:
        tester = json.loads((ROOT / "ports" / TESTER_PORT / "vcpkg.json").read_text(encoding="utf-8"))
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


def cache_prefix(tag: str, triplet: str | None = None) -> str:
    return f"ffbuild-downloads-{tag}-" if triplet is None else f"ffbuild-seed-{tag}-{triplet}-"


def dependency_identity(root: Path = ROOT) -> str:
    """Global cache input for repository-owned external overlay Ports."""
    entries = {}
    for port in sorted((root/"ports").iterdir()):
        manifest_path = port/"vcpkg.json"
        if not manifest_path.is_file():
            continue
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest["name"] in (FFMPEG_PORT,TESTER_PORT,DEPENDENCY_PORT):
            continue
        name = manifest["name"]
        if name in entries:
            raise ValueError("Duplicate external overlay Port: " + name)
        entries[name] = tree_hash(port)
    return digest({**resolver_recipe(root),"overlays":entries})


def dependency_plan(manifests: list[dict], targets, destination: Path):
    """Generate dependency-only Port and stable cache identities; never query vcpkg."""
    dep = destination / DEPENDENCY_PORT
    profiles = generate_dependency_manifest(manifests, dep, targets=tuple(targets))
    manifest = json.loads((dep / "vcpkg.json").read_text(encoding="utf-8"))
    tag = ci_setting("VCPKG_TAG")
    overlays = dependency_identity()
    # Download identity is the global declaration set, not files, sources or
    # FFmpeg's version. Restores stay within the same vcpkg tag.
    all_declarations = sorted({json.dumps(entry, sort_keys=True, separators=(",", ":"))
        for feature in manifest["features"].values() for entry in feature["dependencies"]})
    download_deps = digest(all_declarations)
    download_prefix = cache_prefix(tag)
    download_key = download_prefix + download_deps[:16]
    seeds = []
    for triplet, names in sorted(profiles.items()):
        key = digest({"overlays": overlays, "triplet": triplet_recipe(triplet),
                      "profiles": [manifest["features"][name]["dependencies"] for name in names]})
        prefix = cache_prefix(tag,triplet)
        seeds.append({"triplet": triplet, "features": names,
                      "key": prefix + key[:16], "prefix": prefix})
    return {"seeds": seeds, "download_key": download_key, "download_prefix": download_prefix}


def global_dependency_manifests(ports: dict[str,Path]) -> list[dict]:
    """One global dependency declaration set for CLI, CI and repair preparation."""
    from .port import manifest_for
    from .spec import resolve_features
    from .versions import config
    profiles = []
    for name in [*(v for v in versions() if has_source(v)), "master"]:
        if name in ports:
            profiles.append(json.loads((ports[name]/"vcpkg.json").read_text(encoding="utf-8")))
            if name != "master":
                continue
        # Always retain the normalized Master declaration as well as a
        # selected real Master snapshot, deduplicated by dependency_plan.
        recipe = config(name)
        profiles.append(manifest_for(resolve_features(recipe,name),name))
    return profiles


def global_dependency_plan(ports: dict[str,Path], destination: Path) -> dict:
    return dependency_plan(global_dependency_manifests(ports),load_targets(),destination)

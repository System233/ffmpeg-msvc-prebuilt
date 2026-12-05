"""CI build targets expressed as native vcpkg package specifications.

The declared features are compiled against the current version's feature
graph to form a deterministic *requested* feature closure.  The packager
checks that vcpkg actually produced this closure before publication.
"""

from __future__ import annotations

import re
import os
from itertools import product
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, Literal


from .spec import FeatureSet, resolve_features
from .versions import ROOT
from .identity import SourcePin, LINKAGES, PUBLIC_LICENSES


_PACKAGE = re.compile(r"^ffmpeg(?:\[([a-z0-9+._-]+(?:,[a-z0-9+._-]+)*)\])?$")


@dataclass(frozen=True)
class Target:
    package: str
    triplet: str
    roots: tuple[str, ...]


class NativeTarget(TypedDict):
    package: str
    triplet: str
    features: list[str]
    license: Literal["lgpl", "gpl", "nonfree"]
    linkage: Literal["static", "shared"]


class TargetRequest(NativeTarget):
    yaml: str
    version: str
    source_version: str
    source_ref: str
    ref: str
    sha512: str
    release_date: str
    port: str
    tester_port: str
    requested_features: list[str]
    expected_variants: int


class BuildTarget(TargetRequest):
    id: str
    recipe_hash: str
    source_pin: SourcePin


class BlockedTarget(TypedDict):
    yaml: str
    triplet: str
    package: str
    errors: list[str]


def parse_package(value: str) -> tuple[str, tuple[str, ...]]:
    if not isinstance(value, str) or not (match := _PACKAGE.fullmatch(value)):
        raise ValueError(f"Expected an FFmpeg vcpkg[features] package spec, got {value!r}")
    roots = tuple(sorted(set((match.group(1) or "").split(",")) - {""}))
    if not roots:
        raise ValueError("An explicit FFmpeg feature selection is required")
    return f"{value.split('[', 1)[0]}[{','.join(roots)}]", roots


def parse_ci_env(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name) or name in values or not value.strip():
            raise ValueError(f"Invalid CI environment declaration: {line!r}")
        values[name] = value.strip()
    return values


@lru_cache(maxsize=1)
def workflow_defaults() -> dict[str, str]:
    """The shared version-controlled environment is also the local default."""
    return parse_ci_env((ROOT / ".github/ci.env").read_text(encoding="utf-8"))


def ci_setting(name: str) -> str:
    value = os.environ.get(name)
    if value is None:
        value = workflow_defaults()[name]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Empty CI setting: {name}")
    return value


def matrix_axes(environ: dict[str, str] | None = None) -> dict[str, tuple[str, ...]]:
    from .native_platform import PE_MACHINE
    allowed = {"TRIPLETS":set(PE_MACHINE),"LICENSES":set(PUBLIC_LICENSES),
               "LINKAGES":set(LINKAGES)}
    axes = {}
    for key, supported in allowed.items():
        value = ci_setting(key) if environ is None else environ.get(key)
        if not isinstance(value, str):
            raise ValueError(f"Missing matrix declaration: {key}")
        values = tuple(value.split())
        if not values or len(values) != len(set(values)) or not set(values) <= supported:
            raise ValueError(f"Invalid {key}: {values!r}")
        axes[key] = values
    return axes


def configured_triplets() -> tuple[str, ...]:
    return matrix_axes()["TRIPLETS"]


def load_targets(*, environ: dict[str, str] | None = None) -> tuple[Target, ...]:
    axes = matrix_axes(environ)
    targets = []
    for triplet, license_, linkage in product(axes["TRIPLETS"], axes["LICENSES"], axes["LINKAGES"]):
        if not (ROOT / "triplets" / f"{triplet}.cmake").is_file():
            raise ValueError(f"Missing vcpkg triplet: {triplet}")
        package, roots = parse_package(f"ffmpeg[all-{license_}{',static' if linkage == 'static' else ''}]")
        targets.append(Target(package, triplet, roots))
    return tuple(targets)


def compile_target(config: dict, version: str, target: Target, *, graph: FeatureSet | None = None) -> NativeTarget:
    graph = graph if graph is not None else resolve_features(config, version)
    # Match the platform-conditioned self-dependency edges in the generated
    # vcpkg manifest, rather than expecting disabled Features in CONTROL.
    selected = graph.closure(target.roots, triplet=target.triplet)
    failures = graph.policy_errors(selected)
    if failures:
        raise ValueError("; ".join(failures))
    features = sorted(selected)
    mode = "nonfree" if "license-nonfree" in selected else ("gpl" if "license-gpl" in selected else "lgpl")
    linkage = "static" if "static" in selected else "shared"
    return {"package": target.package, "triplet": target.triplet,
            "features": features,
            "license": mode, "linkage": linkage}


def select_targets(*, arch: str = "", license_: str = "") -> tuple[Target, ...]:
    targets = tuple(t for t in load_targets()
                    if (not arch or t.triplet == arch) and
                    (not license_ or f"all-{license_}" in t.roots))
    if not targets:
        raise ValueError("No matching native targets")
    return targets


def require_complete_targets(rows: list[dict], *, version: str,
                             targets: tuple[Target, ...]) -> None:
    expected = {(t.triplet, t.package) for t in targets}
    identities = [(r.get("triplet"), r.get("package")) for r in rows]
    actual = set(identities)
    if (not expected or len(identities) != len(actual) or actual != expected
            or any(r.get("yaml") != version for r in rows)):
        raise ValueError(f"Incomplete CI target matrix: missing={sorted(expected-actual, key=str)}, "
                         f"unexpected={sorted(actual-expected, key=str)}, "
                         f"duplicates={len(identities)-len(actual)}")


def build_requests(*, version: str = "", history: bool = False,
                   targets: tuple[Target, ...] | None = None,
                   snapshot: dict[str, str] | None = None,
                   selected_versions: list[str] | None = None, release_date: str | None = None,
                   configuration: dict | None = None) -> tuple[list[TargetRequest], list[BlockedTarget]]:
    """Expand repository Feature selections without invoking vcpkg."""
    from .versions import config, has_source, maintained_versions, versions
    from .identity import utc_release_date, date_suffix
    targets = targets if targets is not None else load_targets()
    if configuration is not None and (not version or selected_versions is not None):
        raise ValueError("Explicit recipe data requires exactly one version")
    if selected_versions is not None and version:
        raise ValueError("Cannot combine selected versions with one explicit version")
    candidates = (list(selected_versions) if selected_versions is not None else
                  ([version] if version else [v for v in versions() if has_source(v)]))
    if not version and not history and selected_versions is None:
        candidates = maintained_versions(candidates)
    if "master" in candidates and snapshot is None:
        from .master import master_metadata
        snapshot = master_metadata()
    release_date = release_date or utc_release_date()
    date_suffix(release_date)
    requests: list[TargetRequest] = []
    blocked: list[BlockedTarget] = []
    for name in candidates:
        if name != "master" and configuration is None and not has_source(name):
            raise ValueError(f"FFmpeg {name} is a YAML template without a source checksum")
        release = snapshot["ref"].removeprefix("n") if name == "master" else name
        source_ref = snapshot["commit"] if name == "master" else ""
        source_sha512 = snapshot["sha512"] if name == "master" else ""
        port = "ffmpeg"
        recipe = config(name) if configuration is None else configuration
        feature_version = name if name != "master" else release.split("-", 1)[0]
        graph = resolve_features(recipe, feature_version)
        for target in targets:
            try:
                resolved = compile_target(recipe, feature_version, target, graph=graph)
                if resolved["license"] == "nonfree":
                    raise ValueError("Nonfree artifacts must not be published")
            except (KeyError, ValueError) as error:
                blocked.append({"yaml": name, "triplet": target.triplet,
                                "package": f"{port}[{','.join(target.roots)}]",
                                "errors": [str(error)]})
                continue
            requests.append({
                "yaml": name, "version": release, "source_version": release,
                "source_ref": source_ref, "ref": snapshot["ref"] if name == "master" else "",
                "sha512": source_sha512, "release_date": release_date,
                "port": port, "tester_port": "ffmpeg-tester",
                "triplet": target.triplet, "package": resolved["package"],
                "features": resolved["features"],
                "license": resolved["license"], "linkage": resolved["linkage"],
                "requested_features": sorted(target.roots),
                "expected_variants": 0,
            })
    for item in requests:
        item["expected_variants"] = sum(1 for other in requests
                                         if other["yaml"] == item["yaml"])
    return requests, blocked

"""CI build targets expressed as native vcpkg package specifications.

The declared features are compiled against the current version's feature
graph to form a deterministic *requested* feature closure.  The packager
checks that vcpkg actually produced this closure before publication.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import re
import os
from itertools import product
from functools import lru_cache
from dataclasses import dataclass
from typing import TypedDict, Literal


from .spec import FeatureSet, resolve_features
from .versions import ROOT
from .identity import SourcePin, LINKAGES, PUBLIC_LICENSES, build_key, variant_name, date_suffix, version_name, UPSTREAM_REPOSITORY, resolve_source_pin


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
    source_pin: SourcePin
    release_date: str
    port: str
    tester_port: str


class BuildTarget(TargetRequest):
    id: str
    recipe_hash: str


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


def require_recipe_target(row: Mapping[str, Any]) -> None:
    """Validate the complete native target before identity-based decisions."""
    build_key(row)
    if {"abi_hash", "recipe_abi", "revision"} & row.keys():
        raise ValueError("Legacy ABI or revision fields are not recipe inputs")
    if set(row) != BuildTarget.__required_keys__:
        raise ValueError("Invalid build target fields: missing or unexpected")
    if row["id"] != variant_name(row["version"],0,row["triplet"],row["linkage"],
                                row["license"],recipe_hash=row["recipe_hash"]):
        raise ValueError("Build target variant identity mismatch")
    if row["source_pin"]["repository"] != UPSTREAM_REPOSITORY:
        raise ValueError("Unexpected upstream repository")
    if row["port"] != "ffmpeg" or row["tester_port"] != "ffmpeg-tester":
        raise ValueError("Invalid native target package")
    package, roots = parse_package(row["package"])
    features = row["features"]
    if (package != row["package"]
            or not isinstance(features,list) or not features
            or any(not isinstance(f,str) or not re.fullmatch(r"[a-z0-9+._-]+",f) for f in features)
            or features != sorted(set(features)) or not set(roots) <= set(features)):
        raise ValueError("Inconsistent build target Feature selection")
    license_ = "nonfree" if "license-nonfree" in features else "gpl" if "license-gpl" in features else "lgpl"
    if license_ != row["license"] or license_ not in PUBLIC_LICENSES:
        raise ValueError("Inconsistent build target license")
    if ("static" in features) != (row["linkage"] == "static"):
        raise ValueError("Inconsistent build target linkage")
    date_suffix(row["release_date"])
    name = version_name(row["yaml"])
    if name == "master":
        # Master version is the describe string; its actual source is the
        # pinned full commit checked by build_key.
        if row["version"] == "master":
            raise ValueError("Symbolic Master is not a native target")
    elif name != row["version"]:
        raise ValueError("Inconsistent tagged source version")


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
    mode: Literal["lgpl","gpl","nonfree"] = "nonfree" if "license-nonfree" in selected else ("gpl" if "license-gpl" in selected else "lgpl")
    linkage: Literal["static","shared"] = "static" if "static" in selected else "shared"
    return {"package": target.package, "triplet": target.triplet,
            "features": features,
            "license": mode, "linkage": linkage}


def require_target_recipe(row: BuildTarget) -> None:
    """Check the target against the authoritative checked-out recipe.

    Structural validation alone cannot infer a Feature closure from its
    roots. Historical evidence must not use this check against a newer
    checkout; the native Worker uses its own bound repository commit.
    """
    from .versions import config
    recipe = config(row["yaml"])
    package, roots = parse_package(row["package"])
    version = row["version"].split("-",1)[0] if row["yaml"] == "master" else row["version"]
    expected = compile_target(recipe,version,Target(package,row["triplet"],roots))
    actual: Mapping[str, Any] = row
    if any(actual.get(key) != value for key,value in expected.items()):
        raise ValueError("Build target differs from recipe Feature closure")
    if row["yaml"] != "master" and row["source_pin"] != resolve_source_pin(recipe["source"],row["version"]):
        raise ValueError("Build target differs from declared source pin")


def select_targets(*, arch: str = "", license_: str = "") -> tuple[Target, ...]:
    targets = tuple(t for t in load_targets()
                    if (not arch or t.triplet == arch) and
                    (not license_ or f"all-{license_}" in t.roots))
    if not targets:
        raise ValueError("No matching native targets")
    return targets


def require_complete_targets(rows: Sequence[Mapping[str, Any]], *, version: str,
                             targets: tuple[Target, ...]) -> None:
    expected: set[tuple[object,object]] = {(t.triplet, t.package) for t in targets}
    identities = [(r.get("triplet"), r.get("package")) for r in rows]
    actual: set[tuple[object,object]] = set(identities)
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
        if name == "master":
            if snapshot is None:
                raise ValueError("Master source snapshot missing")
            release = snapshot["ref"].removeprefix("n")
        else:
            release = name
        port = "ffmpeg"
        recipe = config(name) if configuration is None else configuration
        source_pin = resolve_source_pin(recipe["source"],release,snapshot=snapshot if name == "master" else None)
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
                "yaml": name, "version": release, "source_pin": source_pin.copy(),
                "release_date": release_date,
                "port": port, "tester_port": "ffmpeg-tester",
                "triplet": target.triplet, "package": resolved["package"],
                "features": resolved["features"],
                "license": resolved["license"], "linkage": resolved["linkage"],
            })
    return requests, blocked

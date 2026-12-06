"""Native target invocation; vcpkg owns dependency resolution and cache reuse."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
import json
import os
import subprocess
from pathlib import Path
from ffvcpkg import command as vcpkg_command, environment
from .versions import ROOT
from .identity import TESTER_PORT
from .targets import require_recipe_target, feature_license
from .targets import BuildTarget


def load_job(job_env: str) -> BuildTarget:
    raw = os.environ.get(job_env)
    if not raw:
        raise ValueError(f"Missing CI job environment variable: {job_env}")
    job = json.loads(raw)
    require_recipe_target(job)
    return job


def install_target(job: Mapping[str, Any], *, port: Path, paths: list[str], env: dict, run=None) -> None:
    """Compile stable FFmpeg and Tester using the same native command in CI and Repair."""
    args = vcpkg_command(["install", job["package"], TESTER_PORT, f"--triplet={job['triplet']}",
                          f"--overlay-ports={port}", f"--overlay-ports={ROOT / 'ports'}", *paths], env=env)
    if run is not None:
        run(args)
    else:
        subprocess.run(args, cwd=ROOT, env=environment(env), check=True)


def _read_control(package: Path) -> tuple[str, int, set[str], set[str]]:
    file = package / "CONTROL"
    if not file.is_file():
        raise FileNotFoundError(f"Missing vcpkg CONTROL: {file}")
    version = ""
    revision = 0
    features: set[str] = set()
    dependencies: set[str] = set()
    for section in file.read_text(encoding="utf-8").replace("\r\n", "\n").split("\n\n"):
        attributes: dict[str, str] = {}
        for line in section.splitlines():
            if ": " in line and not line.startswith(" "):
                key, value = line.split(": ", 1)
                attributes[key] = value.strip()
        version = version or attributes.get("Version", "")
        revision = int(attributes.get("Port-Version", revision))
        if attributes.get("Feature"):
            features.add(attributes["Feature"])
        if attributes.get("Depends"):
            for item in attributes["Depends"].split(","):
                dependencies.add(item.split("(", 1)[0].strip())
    if not version:
        raise ValueError(f"vcpkg CONTROL has no version: {file}")
    return version, revision, features, dependencies - {""}


def _layout(package: Path) -> str:
    info = package / "BUILD_INFO"
    if not info.is_file():
        raise FileNotFoundError(f"Missing vcpkg BUILD_INFO: {info}")
    for line in info.read_text(encoding="utf-8").splitlines():
        if line.startswith("LibraryLinkage:"):
            value = line.split(":",1)[1].strip()
            if value not in ("static","dynamic"):
                raise ValueError(f"Invalid LibraryLinkage in {info}: {value}")
            return "shared" if value == "dynamic" else "static"
    raise ValueError(f"Missing LibraryLinkage in {info}")


def verify_native_package(package: Path, job: Mapping[str, Any]) -> tuple[set[str],set[str]]:
    """One native CONTROL/BUILD_INFO contract for distribution and repair."""
    version, revision, features, deps = _read_control(package)
    linkage = _layout(package)
    actual_license = feature_license(features)
    if actual_license != job["license"]:
        raise ValueError(f"FFmpeg license mismatch: planned {job['license']}, vcpkg enabled {actual_license}")
    if linkage != job["linkage"]:
        raise ValueError(f"FFmpeg linkage mismatch: planned {job['linkage']}, built {linkage}")
    actual = features - {"core"}
    expected = set(job["features"])
    if actual != expected:
        raise ValueError(f"vcpkg Feature closure differs from Build Plan: missing={sorted(expected-actual)}, extra={sorted(actual-expected)}")
    if revision != 0:
        raise ValueError(f"FFmpeg revision mismatch: planned 0, built {revision}")
    if job["yaml"] != "master" and job["yaml"] != version:
        raise ValueError(f"Unexpected FFmpeg upstream version: {version}")
    return actual,deps

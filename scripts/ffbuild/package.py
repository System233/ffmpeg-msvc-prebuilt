"""Produce immutable CI artifacts from vcpkg's installed package layout.

This module consumes vcpkg package metadata; it does not infer or silently
upgrade the requested FFmpeg license.  Build inputs and source identity come
from the verified plan, and the resulting YAML is written for the data branch.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .symbols import verify_symbols, verify_debug_layout
from .identity import is_lts, variant_name, archive_names, require_recipe_target, planned_metadata, file_sha256
from .compliance import PACKAGE_FORMAT_VERSION, compliance_files, PUBLIC_COPYRIGHT, PUBLIC_SPDX, verify_system_archive_members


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
            return "shared" if line.split(":", 1)[1].strip() == "dynamic" else "static"
    raise ValueError(f"Missing LibraryLinkage in {info}")


def _files(package: Path, linkage: str, *, kind: str = "binary",
           port: str = "ffmpeg") -> dict[str, Path]:
    paths: dict[str, Path] = {}
    if kind not in ("binary", "debug") or (kind == "debug" and linkage != "shared"):
        raise ValueError("Invalid new distribution asset kind")
    if kind == "binary":
        for name in ("ffmpeg.exe", "ffprobe.exe", "ffplay.exe"):
            for folder in (f"tools/{port}", "bin"):
                path = package / folder / name
                if path.is_file():
                    paths[f"bin/{name}"] = path
                    break
        if linkage == "static":
            return {Path(member).name: source for member, source in paths.items()}
        folders = ("bin", "lib", "include", "share/ffmpeg")
    else:
        folders = ("bin", "debug/bin", "debug/lib")
        for name in ("ffmpeg", "ffprobe", "ffplay"):
            source = package / "tools" / port / (name + ".pdb")
            if source.is_file() and source.with_suffix(".exe").is_file():
                paths[f"bin/{name}.pdb"] = source
    excluded = {PUBLIC_COPYRIGHT, PUBLIC_SPDX, "share/ffmpeg/vcpkg.spdx.json",
                "share/ffmpeg/vcpkg_abi_info.txt"}
    for folder in folders:
        for path in sorted((package / folder).rglob("*")):
            if not path.is_file():
                continue
            member = path.relative_to(package).as_posix()
            ext = path.suffix.lower()
            if member in excluded:
                continue
            if kind == "binary" and ext == ".pdb":
                continue
            if kind == "debug":
                if folder == "bin" and ext != ".pdb":
                    continue
                if folder == "debug/bin" and ext not in (".dll", ".pdb", ".exe"):
                    continue
                if folder == "debug/lib" and ext not in (".lib", ".def", ".pc"):
                    continue
            paths[member] = path
    return paths


def _archive(target: Path, paths: dict[str, Path], copyright_file: Path,
             *, evidence: dict[str, bytes] | None = None) -> dict:
    if not paths and not evidence:
        raise ValueError(f"Empty FFmpeg artifact: {target}")
    if not copyright_file.is_file():
        raise FileNotFoundError(f"Copyright text missing: {copyright_file}")
    evidence = evidence or {}
    if set(paths).intersection(evidence) or "LICENSE.txt" in paths or "LICENSE.txt" in evidence:
        raise ValueError("Duplicate or conflicting compliance archive member")
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=6) as archive:
        for member, file in sorted(paths.items()):
            archive.write(file, member)
        archive.write(copyright_file, "LICENSE.txt")
        for member, data in sorted(evidence.items()):
            if member.startswith("/") or ".." in Path(member).parts or "\\" in member:
                raise ValueError(f"Unsafe compliance archive member: {member}")
            archive.writestr(member, data)
    digest = file_sha256(target)
    return {"file": target.name, "size": target.stat().st_size, "digest": "sha256:" + digest}


def package_job(package: Path, job: dict, output: Path,
                *, installed_root: Path | None = None,
                source_tree: Path | None = None) -> Path:
    """Validate an already-built vcpkg package against its planned feature set."""
    port = job.get("port", "ffmpeg")
    if not job.get("release_date"):
        raise ValueError("Native dated Build Plan is required")
    require_recipe_target(job)
    if port != "ffmpeg":
        raise ValueError("Expected the stable ffmpeg package identity")
    from .identity import date_suffix
    date_suffix(job["release_date"])
    if job["yaml"] == "master" and not re.fullmatch(r"[0-9a-f]{40}", job.get("source_ref", "")):
        raise ValueError("Master requires the full pinned upstream commit")
    job = dict(job)
    # Native ABI is observed evidence only; never supplied by a Plan.
    abi_input = package / "share" / port / "vcpkg_abi_info.txt"
    if abi_input.is_file():
        job["abi_hash"] = hashlib.sha256(abi_input.read_bytes()).hexdigest()
    control_version, revision, features, deps = _read_control(package)
    linkage = _layout(package)
    actual_license = ("nonfree" if "license-nonfree" in features
                      else "gpl" if "license-gpl" in features else "lgpl")
    if actual_license != job["license"]:
        raise ValueError(f"FFmpeg license mismatch: planned {job['license']}, vcpkg enabled {actual_license}")
    if linkage != job["linkage"]:
        raise ValueError(f"FFmpeg linkage mismatch: planned {job['linkage']}, built {linkage}")
    actual_features = features - {"core"}  # vcpkg adds its implicit core Feature
    if actual_features != set(job["features"]):
        raise ValueError(f"vcpkg Feature closure differs from Build Plan: missing={sorted(set(job['features']) - actual_features)}, extra={sorted(actual_features - set(job['features']))}")
    if revision != 0:
        raise ValueError(f"FFmpeg revision mismatch: planned 0, built {revision}")
    if job["yaml"] != "master" and job["yaml"] != control_version:
        raise ValueError(f"Unexpected FFmpeg upstream version: {control_version}")
    identifier = variant_name(job["version"], 0, job["triplet"],
                              linkage, actual_license, recipe_hash=job["recipe_hash"])
    if identifier != job["id"]:
        raise ValueError("Build Plan variant identity mismatch")
    if installed_root is None or source_tree is None:
        raise ValueError("Package-format v1 requires --installed-root and --source-tree "
                         "for license and upstream COPYING evidence")
    copyright_file = package / "share" / port / "copyright"
    public, evidence, evidence_summary = compliance_files(
        installed_root, job, ffmpeg_copyright=copyright_file, source_tree=source_tree)
    system_dependency = any(p["scope"] == "system-dependency" for p in evidence_summary["packages"])
    names = archive_names(job)
    payloads = {kind:_files(package,linkage,kind=kind,port=port) for kind in names}
    if linkage == "shared":
        binary, debug = payloads["binary"], payloads["debug"]
        verify_debug_layout(binary, debug)
        verify_symbols(binary, debug, lambda name: binary[name].read_bytes(),
                       lambda name: debug[name].read_bytes())
    for payload in payloads.values():
        verify_system_archive_members(payload,
                                      system_dependency=system_dependency)
    output.mkdir(parents=True, exist_ok=True)
    assets = {kind:_archive(output/name,payloads[kind],copyright_file,evidence=public)
              for kind,name in names.items()}
    # Audit evidence is an internal sibling artifact, never a release asset.
    audit = output / f"{identifier}.audit.zip"
    for name in ("CONTROL", "BUILD_INFO", "share/ffmpeg/vcpkg_abi_info.txt"):
        file = package / name
        if file.is_file():
            evidence["native/" + name] = file.read_bytes()
    provenance = json.loads(evidence["metadata/BUILD_PROVENANCE.json"])
    provenance["assets"] = assets
    evidence["metadata/BUILD_PROVENANCE.json"] = (json.dumps(provenance, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    with zipfile.ZipFile(audit, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for member, data in sorted(evidence.items()):
            archive.writestr(member, data)
    evidence_summary["audit_sha256"] = file_sha256(audit)
    record = dict(planned_metadata(job),
        features=sorted(actual_features),
        lts=job["yaml"]!="master" and is_lts(job["version"]),
        ffmpeg_ref=job.get("ref") or "n"+job.get("source_version",control_version),
        build_date=datetime.now(timezone.utc).isoformat(),
        package_format=PACKAGE_FORMAT_VERSION, compliance=evidence_summary,
        assets=assets, dependencies=sorted(deps))
    if "abi_hash" in job:
        record["abi_hash"]=job["abi_hash"]
    metadata = output / f"{identifier}.var.yaml"
    metadata.write_text(yaml.safe_dump(record, allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
    return metadata

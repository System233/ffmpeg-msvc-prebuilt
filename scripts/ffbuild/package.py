"""Produce immutable CI artifacts from vcpkg's installed package layout.

This module consumes vcpkg package metadata; it does not infer or silently
upgrade the requested FFmpeg license.  Build inputs and source identity come
from the verified plan, and the resulting YAML is written for the data branch.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import hashlib
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .symbols import verify_symbols, verify_debug_layout
from .targets import require_recipe_target
from .native_build import verify_native_package
from .identity import is_lts, archive_names, planned_metadata, file_sha256, audit_name, metadata_name
from .identity import PACKAGE_FORMAT_VERSION, FFMPEG_PORT
from .compliance import compliance_files, PUBLIC_COPYRIGHT, PUBLIC_SPDX, verify_system_archive_members


def _files(package: Path, linkage: str, *, kind: str = "binary") -> dict[str, Path]:
    paths: dict[str, Path] = {}
    if kind not in ("binary", "debug") or (kind == "debug" and linkage != "shared"):
        raise ValueError("Invalid new distribution asset kind")
    folders: tuple[str,...]
    if kind == "binary":
        for name in ("ffmpeg.exe", "ffprobe.exe", "ffplay.exe"):
            for folder in (f"tools/{FFMPEG_PORT}", "bin"):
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
            source = package / "tools" / FFMPEG_PORT / (name + ".pdb")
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


def package_job(package: Path, job: Mapping[str, Any], output: Path,
                *, installed_root: Path | None = None,
                source_tree: Path | None = None) -> Path:
    """Validate an already-built vcpkg package against its planned feature set."""
    require_recipe_target(job)
    actual_features, deps = verify_native_package(package,job)
    linkage = job["linkage"]
    job = dict(job)
    # Native ABI is observed evidence only; never supplied by a Plan.
    abi_input = package / "share" / FFMPEG_PORT / "vcpkg_abi_info.txt"
    if abi_input.is_file():
        job["abi_hash"] = hashlib.sha256(abi_input.read_bytes()).hexdigest()
    if installed_root is None or source_tree is None:
        raise ValueError("Package-format v1 requires --installed-root and --source-tree "
                         "for license and upstream COPYING evidence")
    copyright_file = package / "share" / FFMPEG_PORT / "copyright"
    public, evidence, evidence_summary = compliance_files(
        installed_root, job, ffmpeg_copyright=copyright_file, source_tree=source_tree)
    system_dependency = any(p["scope"] == "system-dependency" for p in evidence_summary["packages"])
    names = archive_names(job)
    payloads = {kind:_files(package,linkage,kind=kind) for kind in names}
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
    audit = output / audit_name(job)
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
        ffmpeg_ref="n"+job["version"],
        build_date=datetime.now(timezone.utc).isoformat(),
        package_format=PACKAGE_FORMAT_VERSION, compliance=evidence_summary,
        assets=assets, dependencies=sorted(deps))
    if "abi_hash" in job:
        record["abi_hash"]=job["abi_hash"]
    metadata = output / metadata_name(job)
    metadata.write_text(yaml.safe_dump(record, allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
    return metadata

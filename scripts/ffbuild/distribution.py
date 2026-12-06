"""Offline native distribution verification and complete release-batch assembly.

No GitHub or publication transaction dependency. Fresh archives retain the
full license and source audit, while reused records retain their original
build dates and verified asset identities.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from collections import Counter
from pathlib import Path

import yaml

from . import catalog
from .identity import (audit_name, validate_dated_record, require_planned_metadata,
                       require_archive_names, file_sha256, distribution_names,
                       METADATA_SUFFIX, metadata_name, public_version,
                       record_release_tag, PACKAGE_FORMAT_VERSION)
from .state import check_reuse
from .targets import BuildTarget
from .store import release_index
from .symbols import verify_symbols, verify_debug_layout
from .license_policy import POLICY_VERSION, scoped_compatibility
from .compliance import (_ffmpeg_license, resolve_port_license, dependency_scopes,
                         declared_root_hosts, manifest_host_edges,
                         verify_system_archive_members, distribution_evidence,
                         PUBLIC_COPYRIGHT, PUBLIC_SPDX)


def _verify_public_members(public: zipfile.ZipFile, record: dict, *, kind: str) -> set[str]:
    if public.filename is None:
        raise ValueError("Missing public archive filename")
    path = Path(public.filename)
    summary = record["compliance"]
    public_names = set(public.namelist())
    if len(public_names) != len(public.namelist()):
        raise ValueError(f"Duplicate ZIP members: {path.name}")
    if len({name.casefold() for name in public_names}) != len(public_names):
        raise ValueError("Case-insensitive ZIP member collision")
    static_members = {"ffmpeg.exe", "ffprobe.exe", "ffplay.exe", "LICENSE.txt", PUBLIC_COPYRIGHT, PUBLIC_SPDX}
    allowed_roots = {"bin", "lib", "include", "share"} | ({"debug"} if kind == "debug" else set())
    for name in public_names:
        parts = name.lower().split("/")
        if record["linkage"] == "static":
            if name not in static_members:
                raise ValueError(f"Unexpected public archive member: {name}")
        elif name != "LICENSE.txt" and parts[0] not in allowed_roots:
            raise ValueError(f"Unexpected public archive member: {name}")
        if (name.startswith("/") or "\\" in name or ":" in name or any(part in ("", ".", "..") for part in parts) or
                parts[0] in ("licenses", "metadata") or
                (parts[0] == "share" and (len(parts) < 3 or parts[1] != "ffmpeg")) or
                parts[-1] in ("control", "build_info", "vcpkg_abi_info.txt", "vcpkg.spdx.json")):
            raise ValueError(f"Unexpected public archive member: {name}")
    for name in public_names - {"LICENSE.txt", PUBLIC_COPYRIGHT, PUBLIC_SPDX}:
        lower = name.lower()
        if kind == "binary" and (lower.endswith(".pdb") or lower.startswith("debug/")):
            raise ValueError(f"Debug payload in Binary: {name}")
        if kind == "debug" and not (
            (lower.startswith("bin/") and lower.endswith(".pdb")) or
            (lower.startswith("debug/bin/") and lower.endswith((".dll", ".pdb", ".exe"))) or
            (lower.startswith("debug/lib/") and lower.endswith((".lib", ".def", ".pc")))
        ):
            raise ValueError(f"Unexpected Debug add-on payload: {name}")
    for name in ("LICENSE.txt", PUBLIC_COPYRIGHT, PUBLIC_SPDX):
        if name not in public_names:
            raise ValueError(f"Missing distribution license file {name}: {path.name}")
    for name, field in ((PUBLIC_SPDX, "spdx_sha256"), (PUBLIC_COPYRIGHT, "copyright_sha256")):
        if hashlib.sha256(public.read(name)).hexdigest() != summary.get(field):
            raise ValueError(f"Compliance metadata hash differs for {name}: {path.name}")
    return public_names


def _verify_compliance_archive(path: Path, record: dict, audit_file: Path, *, producer_commit: str | None = None) -> bool:
    """Revalidate original installed evidence and reproduce public license files."""
    summary = record["compliance"]
    if not audit_file.is_file() or audit_file.is_symlink() or file_sha256(audit_file) != summary.get("audit_sha256"):
        raise ValueError("Missing or invalid internal license audit archive")
    with zipfile.ZipFile(path) as public, zipfile.ZipFile(audit_file) as archive:
        names = set(archive.namelist())
        if len(names) != len(archive.namelist()):
            raise ValueError(f"Duplicate ZIP members: {audit_file.name}")
        public_names = _verify_public_members(public, record, kind="binary")
        provenance = json.loads(archive.read("metadata/BUILD_PROVENANCE.json"))
        if os.environ.get("FFBUILD_PUBLISH") == "true" and (
                provenance.get("ci_commit") != (producer_commit or os.environ.get("GITHUB_SHA")) or
                provenance.get("ci_repository") != os.environ.get("GITHUB_REPOSITORY") or
                not re.fullmatch(r"[0-9a-f]{40}", str(provenance.get("ci_commit", "")))):
            raise ValueError("Fresh artifact source recipes differ from the production build commit")
        if provenance.get("assets") != record["assets"]:
            raise ValueError("Audit evidence does not bind the distribution assets")
        if record.get("abi_hash") and hashlib.sha256(archive.read("native/share/ffmpeg/vcpkg_abi_info.txt")).hexdigest() != record["abi_hash"]:
            raise ValueError("Audit native ABI input differs")
        for field in ("recipe_hash", "abi_hash", "triplet", "features", "variant_id", "package_spec"):
            if field in record and provenance.get(field) != record[field]:
                raise ValueError(f"Archive provenance differs on {field}: {path.name}")
        if record.get("release_date") and provenance.get("release_date") != record["release_date"]:
            raise ValueError(f"Archive provenance differs on release_date: {path.name}")
        if record.get("source_commit") and provenance.get("source", {}).get("upstream_ref") != record["source_commit"]:
            raise ValueError(f"Archive provenance differs on source commit: {path.name}")
        if "source_pin" in record:
            from .identity import source_pin_key
            source = provenance.get("source", {})
            actual = {"repository":source.get("upstream_repository"),
                      "ref":source.get("upstream_ref"), "sha512":source.get("source_sha512")}
            if source_pin_key(record["source_pin"]) != source_pin_key(actual):
                raise ValueError("Archive provenance differs from exact source pin")
        installed = provenance.get("installed_packages", [])
        if len(installed) != summary["package_count"]:
            raise ValueError(f"Installed package evidence count differs: {path.name}")
        declared = [{key: item[key] for key in (
            "name", "triplet", "version", "port_revision", "abi", "scope", "license_expression", "license_source", "compatibility")}
            for item in installed]
        if declared != summary["packages"]:
            raise ValueError(f"Installed package evidence differs: {path.name}")
        if summary.get("license_policy") != POLICY_VERSION or provenance.get("license_policy") != POLICY_VERSION:
            raise ValueError("License policy version differs; repackaging required")
        main_expression, primary = _ffmpeg_license(public.read("LICENSE.txt"), record["license"])
        if main_expression != summary.get("ffmpeg_license") or main_expression != provenance.get("ffmpeg_license"):
            raise ValueError("FFmpeg GNU license differs from compatibility report")
        required = {primary}
        if primary == "COPYING.LGPLv3":
            required.add("COPYING.GPLv3")
        if any(f"LICENSES/ffmpeg/upstream/{name}" not in names for name in required):
            raise ValueError("Missing upstream GNU terms in archive")
        edges = {(p["name"], p["triplet"]): {tuple(edge.split(":", 1)) for edge in p["dependency_keys"]}
                 for p in installed}
        if len(edges) != len(installed):
            raise ValueError("Duplicate installed package identity")
        root_job = {"version": record["version"], "features": record["features"],
                    "yaml": "master" if record.get("channel") == "master" else record["version"]}
        root_hosts = declared_root_hosts(root_job)
        # Archived root flags cannot be used to relabel a target as a tool.
        if root_hosts != set(provenance["declared_root_hosts"]):
            raise ValueError("FFmpeg recipe host flags differ from provenance")
        documents = {(p["name"], p["triplet"]): json.loads(archive.read(
            f"LICENSES/{p['name']}-{p['triplet']}/vcpkg.spdx.json")) for p in installed}
        host_edges = manifest_host_edges(provenance["verified_role_manifests"], documents,
                                         {(p["name"], p["triplet"]): set(p["features"]) for p in installed})
        scopes = dependency_scopes(edges, ("ffmpeg", record["triplet"]), root_hosts, host_edges)
        if set(scopes) != set(edges):
            raise ValueError("Unreachable packages in compliance graph")
        for package in installed:
            base = f"LICENSES/{package['name']}-{package['triplet']}/"
            for filename, field in (("copyright", "copyright_sha256"),
                                    ("vcpkg.spdx.json", "original_spdx_sha256")):
                name = base + filename
                if name not in names or hashlib.sha256(archive.read(name)).hexdigest() != package[field]:
                    raise ValueError(f"Missing or invalid per-Port evidence {name}: {path.name}")
            key = (package["name"], package["triplet"])
            copyright = archive.read(base + "copyright")
            original = documents[key]
            declaration = None
            if key == ("ffmpeg", record["triplet"]):
                expression, source = main_expression, "ffmpeg-copyright"
                if copyright != public.read("LICENSE.txt"):
                    raise ValueError("FFmpeg license evidence differs")
            else:
                expression, source, declaration = resolve_port_license(
                    original, ":".join(key), package["version"], package["port_revision"], copyright)
            scope = "system-dependency" if source == "external-system" else scopes[key]
            if package["scope"] != scope:
                raise ValueError("Dependency scope differs from archived graph")
            if declaration != package.get("license_declaration"):
                raise ValueError("Supplemental license declaration differs")
            if (expression, source) != (package["license_expression"], package["license_source"]):
                raise ValueError("License expression differs from archived original evidence")
            decision = scoped_compatibility(expression, main_expression, ":".join(key),
                name=key[0], version=package["version"], port_revision=package["port_revision"],
                copyright_sha256=hashlib.sha256(copyright).hexdigest(), linkage=record["linkage"],
                build_only=scope == "build-only", system_dependency=scope == "system-dependency")
            if decision != package["compatibility"]:
                raise ValueError("License compatibility result differs")
        system_dependency = any(package["scope"] == "system-dependency" for package in installed)
        verify_system_archive_members(public_names, system_dependency=system_dependency)
        for name, expected in distribution_evidence(archive.read, provenance).items():
            if public.read(name) != expected:
                raise ValueError(f"Public license evidence differs from original audit: {name}")

        return system_dependency



def verify_distribution(record: dict, directory: Path, *, reused: bool = False, producer_commit: str | None = None) -> None:
    # Fresh artifacts always need the full CI evidence. Previously published
    # assets are trusted only by the current-format Data index and exact bytes.
    if int(record.get("package_format", 0)) != PACKAGE_FORMAT_VERSION or (not reused and not record.get("compliance")):
        raise ValueError("Missing required license evidence")
    if record.get("release_date"):
        validate_dated_record(record)
    require_archive_names(record)
    for asset in record["assets"].values():
        path = directory / asset["file"]
        if not path.is_file() or path.is_symlink() or path.stat().st_size != asset["size"] or "sha256:" + file_sha256(path) != asset["digest"]:
            raise ValueError(f"Distribution asset digest or size mismatch: {asset['file']}")
    if reused:
        return
    system_dependency = _verify_compliance_archive(directory / record["assets"]["binary"]["file"],
                                                  record, directory / audit_name(record), producer_commit=producer_commit)
    if record["linkage"] == "shared":
        with zipfile.ZipFile(directory / record["assets"]["binary"]["file"]) as binary, \
                zipfile.ZipFile(directory / record["assets"]["debug"]["file"]) as debug:
            debug_names = _verify_public_members(debug, record, kind="debug")
            verify_system_archive_members(debug_names, system_dependency=system_dependency)
            shared = {n.casefold() for n in binary.namelist()}.intersection(n.casefold() for n in debug.namelist())
            evidence = {"LICENSE.txt", PUBLIC_COPYRIGHT, PUBLIC_SPDX}
            if shared != {n.casefold() for n in evidence} or any(binary.read(n) != debug.read(n) for n in evidence):
                raise ValueError("Binary/Debug overlap or inconsistent compliance files")
            verify_debug_layout(binary.namelist(), debug.namelist())
            verify_symbols(binary.namelist(), debug.namelist(), binary.read, debug.read)


def _promoted_commit(job: dict, promotion: dict, record: dict, directory: Path) -> str:
    """Bind every original byte and the producer commit before archive validation."""
    from .acceptance import target_identity
    from .identity import commit_sha
    evidence = promotion["worker"]["record"]
    if (evidence["target"] != target_identity(job) or evidence["variant"] != job["id"]):
        raise ValueError("Promoted worker identity differs from plan")
    source_date = promotion["worker"]["release_date"]
    if source_date != record["release_date"] or source_date > job["release_date"]:
        raise ValueError("Promoted artifact date differs from publication request")
    files = distribution_names(record)
    if (set(evidence["files"]) != files or any(
            Path(name).name != name or not (directory/name).is_file()
            or (directory/name).is_symlink() or file_sha256(directory/name) != evidence["files"][name]
            for name in files)):
        raise ValueError("Promoted worker payload differs from evidence")
    return commit_sha(evidence["repository_commit"])


def prepare_batch(artifacts_dir: Path, plan: dict | None = None) -> tuple[dict[str,list[dict]],list[tuple[dict,dict]]]:
    """Verify immutable local evidence and assemble complete dated batches."""
    artifacts_dir = artifacts_dir.resolve()
    promoted = {}
    reuse: list[dict] = []
    jobs: list[BuildTarget] = []
    if plan is not None:
        from .planner import validate_version_plan, resolve_plan
        jobs, reuse = resolve_plan(plan)
        if "request" in plan:
            request = plan["request"]
            if not isinstance(request,dict):
                raise ValueError("Invalid distribution Plan request")
            validate_version_plan(plan,request.get("yaml"),request.get("plan_attempt"))
        else:
            from .targets import require_recipe_target
            for row in plan["required"]:
                require_recipe_target(row)
        promoted = {entry["job"]["id"]: entry for entry in reuse if "worker" in entry}
    records = {}
    for metadata in sorted(artifacts_dir.glob("*"+METADATA_SUFFIX)):
        if not metadata.is_file() or metadata.is_symlink():
            raise ValueError("Unsafe distribution metadata file")
        record = yaml.safe_load(metadata.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or not record.get("variant_id"):
            raise ValueError(f"Invalid FFmpeg variant: {metadata}")
        if record.get("license") == "nonfree":
            raise ValueError("Nonfree FFmpeg artifacts must never be redistributed")
        if not record.get("release_date") or not record.get("recipe_hash") or not record.get("source_pin"):
            raise ValueError("Native dated release metadata requires recipe and source pin")
        if metadata.name != metadata_name(record):
            raise ValueError("Distribution metadata filename differs from its variant")
        if record.get("abi_hash"):
            abi = record["abi_hash"]
            if (not isinstance(abi, str) or len(abi) != 64
                    or any(c not in "0123456789abcdef" for c in abi)):
                raise ValueError(f"Invalid native vcpkg ABI: {metadata}")
        if record["variant_id"] in records:
            raise ValueError(f"Duplicate FFmpeg variant: {record['variant_id']}")
        if record.get("release_date") and record.get("publication_date"):
            raise ValueError("Fresh artifact cannot claim a reuse publication date")
        promotion = promoted.get(record["variant_id"])
        if promotion is None:
            verify_distribution(record, artifacts_dir)
        else:
            producer = _promoted_commit(promotion["job"], promotion, record, artifacts_dir)
            verify_distribution(record, artifacts_dir, producer_commit=producer)
        records[record["variant_id"]] = record

    reused = []
    if plan is not None:
        planned = [*jobs, *(entry["job"] for entry in promoted.values())]
        missing = {job["id"] for job in planned} - records.keys()
        if missing:
            raise RuntimeError(f"Missing planned variants: {sorted(missing)}" if records
                               else "Missing all planned build artifacts")
        for job in planned:
            promotion = promoted.get(job["id"])
            source_date = promotion["worker"]["release_date"] if promotion else job["release_date"]
            record = records[job["id"]]
            require_planned_metadata(record,job,release_date=source_date)
            if promotion:
                # Original archive date/bytes are immutable.
                record["publication_date"] = job["release_date"]

        if set(records) - {job["id"] for job in planned}:
            raise ValueError("Unplanned build artifacts")
        for entry in reuse:
            if "worker" in entry:
                continue
            job, source = entry["job"], entry["record"]
            check_reuse(job, source)
            # Original archive name/date and SHA remain unchanged.
            target = dict(release_index(source), publication_date=job["release_date"])
            reused.append((source, target))

    groups: dict[str, list[dict]] = {}
    for record in [*records.values(), *(target for _, target in reused)]:
        record.pop("publication_tag", None)
        tag = record_release_tag(record)
        groups.setdefault(tag, []).append(record)
    counts = Counter((public_version(row),row["release_date"]) for row in plan["required"]) if plan is not None else {}
    for tag, group in groups.items():
        if plan is not None:
            first = group[0]
            count = counts[(public_version(first),first.get("publication_date",first["release_date"]))]
            if count != len(group):
                raise ValueError(f"Incomplete dated release matrix: {tag}")
            for record in group:
                record["expected_variants"] = count
        # The exact catalog contract is checked during offline preflight too.
        catalog.release_from_records(group,require_complete=plan is not None)

    if plan is None and not groups:
        raise ValueError("No packaged variants to validate")
    return groups, reused

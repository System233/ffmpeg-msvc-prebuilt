"""Release identity contract shared by the local data index and artifact writer."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import re
import hashlib
from pathlib import Path
from .native_platform import PE_MACHINE
from datetime import date, datetime, timezone
from typing import TypedDict


FFMPEG_PORT = "ffmpeg"
TESTER_PORT = "ffmpeg-tester"

UPSTREAM_REPOSITORY = "ffmpeg/ffmpeg"
UPSTREAM_URL = "https://github.com/" + UPSTREAM_REPOSITORY
LINKAGES = ("static","shared")
PUBLIC_LICENSES = ("lgpl","gpl")
LICENSES = (*PUBLIC_LICENSES,"nonfree")
RELEASE_VERSION = re.compile(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?")
SHA256 = re.compile(r"[0-9a-f]{64}")


def file_sha256(path: Path, limit: int | None = None) -> str:
    if limit is not None and (not path.is_file() or path.is_symlink() or path.stat().st_size > limit):
        raise ValueError("Missing, unsafe or oversized candidate file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


class SourcePin(TypedDict):
    repository: str
    ref: str
    sha512: str


def source_pin_key(pin: Mapping[str, Any] | None) -> tuple[str, str, str] | None:
    """Missing historical pins never match a fully pinned modern target."""
    if pin is None:
        return None
    if (not isinstance(pin, dict) or set(pin) != {"repository", "ref", "sha512"}
            or not isinstance(pin["repository"], str) or not pin["repository"]
            or not isinstance(pin["ref"], str) or not pin["ref"]
            or not isinstance(pin["sha512"], str)
            or not re.fullmatch(r"[0-9a-f]{128}", pin["sha512"])
            or pin["sha512"] == "0"*128):
        raise ValueError("Invalid upstream source pin")
    return pin["repository"], pin["ref"], pin["sha512"]


def normalize_version(version: str) -> str:
    value = version.removeprefix("n").split("+", 1)[0]
    if not re.fullmatch(r"\d+\.[A-Za-z0-9.+-]+", value):
        raise ValueError(f"Invalid upstream/release version: {version!r}")
    return value


def version_dir(version: str, revision: int = 0) -> str:
    if revision < 0:
        raise ValueError("Negative vcpkg port revision")
    normalized = normalize_version(version)
    return normalized if revision == 0 else f"{normalized}-r{revision}"


def family_dir(version: str) -> str:
    return f"{int(normalize_version(version).split('.', 1)[0])}.x"


def variant_name(version: str, revision: int, triplet: str,
                 linkage: str, license_: str, *, abi_hash: str | None = None,
                 recipe_hash: str | None = None) -> str:
    if linkage not in LINKAGES or license_ not in LICENSES:
        raise ValueError("Invalid variant linkage or license")
    if triplet not in PE_MACHINE:
        raise ValueError(f"Unknown triplet: {triplet}")
    suffix = ""
    if abi_hash is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", abi_hash):
            raise ValueError("Invalid native ABI")
        suffix = "-a" + abi_hash[:12]
    if recipe_hash is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", recipe_hash) or abi_hash is not None:
            raise ValueError("Invalid recipe identity")
        suffix = "-r" + recipe_hash[:12]
    name = "master" if version == "master" and revision == 0 else version_dir(version, revision)
    return f"ffmpeg-{name}_{triplet}-{linkage}-{license_}{suffix}"


def release_tag(version: str, revision: int = 0) -> str:
    return "ffmpeg-" + version_dir(version, revision)


# Explicit release-family classification; not an inference from major/minor parity.
# Upstream LTS discussion: https://ffmpeg.org/pipermail/ffmpeg-devel/2023-January/306025.html
# 4.4 and 9.1 are included by project catalog policy; this does not assert
# an upstream commitment to a specific maintenance window.
LTS_FAMILIES = frozenset({"4.4", "5.1", "7.1", "9.1"})


def is_lts(version: str) -> bool:
    """Classify a tagged release family, never a development snapshot."""
    if not re.fullmatch(r"n?\d+\.\d+(?:\.\d+)?", version):
        return False
    family = ".".join(version.removeprefix("n").split(".")[:2])
    return family in LTS_FAMILIES


def utc_release_date() -> str:
    return datetime.now(timezone.utc).date().isoformat()


_TAG = re.compile(r"ffmpeg-(master|\d+\.\d+(?:\.\d+)?)-(\d{6})(?:R(?:[2-9]|[1-9][0-9]))?")


def parse_tag(tag: str) -> tuple[str, str]:
    match = _TAG.fullmatch(tag)
    if not match:
        raise ValueError("Expected ffmpeg-<version>-YYMMDD publication tag")
    suffix = match[2]
    day = date.fromisoformat(f"20{suffix[:2]}-{suffix[2:4]}-{suffix[4:]}")
    return version_name(match[1]), day.isoformat()


def date_suffix(value: str) -> str:
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value or not 2000 <= parsed.year <= 2099:
        raise ValueError("Release date must be an ISO date in 2000-2099")
    return parsed.strftime("%y%m%d")


def public_version(record: Mapping[str, Any]) -> str:
    return "master" if record.get("yaml") == "master" or record.get("channel") == "master" else normalize_version(str(record["version"]))


ASSET_KINDS = ("binary", "develop", "debug")
PACKAGE_FORMAT_VERSION = 1


def expected_asset_kinds(linkage: str, package_format: int) -> set[str]:
    if type(package_format) is not int or package_format != PACKAGE_FORMAT_VERSION:
        raise ValueError("Unsupported native package format")
    if linkage == "static":
        return {"binary"}
    if linkage != "shared":
        raise ValueError("Invalid asset linkage")
    return {"binary", "debug"}


def archive_name(record: Mapping[str, Any], *, kind: str = "binary") -> str:
    version = public_version(record)
    # Reuse canonical validation of target dimensions, never its hash suffix.
    stem = variant_name(version, 0, record["triplet"], record["linkage"], record["license"])
    if kind not in ASSET_KINDS or (kind != "binary" and record["linkage"] != "shared"):
        raise ValueError("Invalid archive asset kind for linkage")
    suffix = "" if kind == "binary" else "-" + kind
    return f"{stem}{suffix}-{date_suffix(record['release_date'])}.zip"


def archive_names(record: Mapping[str, Any]) -> dict[str, str]:
    """Canonical public asset set for the current package format."""
    return {kind: archive_name(record,kind=kind)
            for kind in sorted(expected_asset_kinds(record["linkage"],PACKAGE_FORMAT_VERSION))}


def require_archive_names(record: Mapping[str, Any]) -> None:
    expected = archive_names(record)
    assets = record.get("assets")
    if (not isinstance(assets,dict) or set(assets) != set(expected)
            or any(not isinstance(assets[k],dict) or assets[k].get("file") != name
                   for k,name in expected.items())):
        raise ValueError("Distribution assets differ from canonical archive names")


def record_release_tag(record: Mapping[str, Any]) -> str:
    if record.get("release_date"):
        canonical = f"ffmpeg-{public_version(record)}-{date_suffix(record.get('publication_date', record['release_date']))}"
        actual = record.get("publication_tag", canonical)
        if not re.fullmatch(re.escape(canonical) + r"(?:R(?:[2-9]|[1-9][0-9]))?", actual):
            raise ValueError("Release tag differs from its version/date")
        return actual
    return release_tag(str(record["version"]), int(record.get("revision", 0)))


def dated_variant_path(record: Mapping[str, Any]) -> str:
    tag = record_release_tag(record)
    # Keep the existing family/version/variants layout for historical readers.
    return (f"{family_dir(str(record['version']))}/{tag.removeprefix('ffmpeg-')}/variants/"
            f"{record['triplet']}-{record['linkage']}-{record['license']}.yaml")


METADATA_SUFFIX = ".var.yaml"
AUDIT_SUFFIX = ".audit.zip"


def distribution_identifier(record: Mapping[str, Any]) -> str:
    identifier = record.get("variant_id",record.get("id"))
    if not isinstance(identifier,str) or not re.fullmatch(r"ffmpeg-[A-Za-z0-9._+-]+", identifier):
        raise ValueError("Invalid distribution variant identity")
    if "variant_id" in record and "id" in record and record["variant_id"] != record["id"]:
        raise ValueError("Conflicting distribution variant identity")
    return identifier


def audit_name(record: Mapping[str, Any]) -> str:
    return distribution_identifier(record) + AUDIT_SUFFIX


def metadata_name(record: Mapping[str, Any]) -> str:
    return distribution_identifier(record) + METADATA_SUFFIX


def distribution_names(record: Mapping[str, Any]) -> set[str]:
    return {metadata_name(record),audit_name(record),*archive_names(record).values()}


def release_order(day: str, tag: str) -> tuple[str, int, str]:
    """Chronological batch order, including numeric same-day revisions."""
    date_suffix(day)
    match = re.search(r"(?:R|-r)([1-9][0-9]*)$", tag)
    return day, int(match[1]) if match else 1, tag


def build_key(row: Mapping[str, Any]) -> tuple:
    """The modern project build identity, independent of native ABI."""
    if not isinstance(row,dict):
        raise ValueError("Build identity must be a JSON object")
    value = row.get("recipe_hash")
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("Full recipe identity required")
    pin = source_pin_key(row.get("source_pin"))
    if pin is None:
        raise ValueError("Exact upstream source pin required")
    if any(not isinstance(row.get(k),str) or not row[k]
           for k in ("version","triplet","linkage","license")):
        raise ValueError("Missing build target dimensions")
    variant_name(row["version"],0,row["triplet"],row["linkage"],row["license"],
                 recipe_hash=value)
    if public_version(row) == "master":
        commit = commit_sha(pin[1])
        if commit == "0"*40 or pin[1] != commit or (
                "source_commit" in row and row["source_commit"] != commit):
            raise ValueError("Master source pin differs from commit")
    return row["version"], row["triplet"], row["linkage"], row["license"], value, pin


def planned_metadata(job: Mapping[str, Any], *, release_date: str | None = None) -> dict:
    """Single projection from build target to immutable distribution metadata.

    An accepted worker can be promoted later, but its original build date
    remains part of this contract. Publication date is deliberately excluded.
    """
    result = {k:job[k] for k in ("version","triplet","linkage","license","features",
                                "recipe_hash","source_pin")}
    result.update(variant_id=job["id"], package_spec=job["package"], port=FFMPEG_PORT,
                  arch=job["triplet"].split("-")[0],
                  channel="master" if job["yaml"]=="master" else "release",
                  release_date=release_date if release_date is not None else job["release_date"])
    if job["yaml"]=="master":
        result["source_commit"]=job["source_pin"]["ref"]
    return result


def require_planned_metadata(record: Mapping[str, Any], job: Mapping[str, Any], *, release_date: str | None = None) -> None:
    expected = planned_metadata(job,release_date=release_date)
    if not isinstance(record,dict):
        raise ValueError("Distribution metadata differs from planned target")
    for key,value in expected.items():
        if record.get(key) != value:
            raise ValueError("Distribution metadata differs from planned target on "+key)


def resolve_source_pin(source: dict, version: str, *, snapshot: dict | None = None) -> SourcePin:
    """Resolve the declared upstream source or one explicit Master snapshot."""
    checksum = snapshot["sha512"] if snapshot is not None else source.get("sha512")
    if not isinstance(checksum,str):
        raise ValueError("Missing upstream source checksum")
    return {"repository":source.get("repo",UPSTREAM_REPOSITORY),
            "ref":snapshot["commit"] if snapshot is not None else
                  source.get("ref","n${VERSION}").replace("${VERSION}",version),
            "sha512":checksum}


def validate_dated_record(record: Mapping[str, Any]) -> None:
    if not record.get("release_date"):
        raise ValueError("Native dated release metadata is required")
    build_key(record)
    if "revision" in record or record.get("channel") not in ("master", "release"):
        raise ValueError("Invalid dated release identity")
    if record.get("license") not in PUBLIC_LICENSES or record.get("port") != FFMPEG_PORT:
        raise ValueError("Invalid native package or license")
    expected = variant_name(record["version"], 0, record["triplet"],
                            record["linkage"], record["license"], recipe_hash=record["recipe_hash"])
    if expected != record.get("variant_id"):
        raise ValueError("Dated record disagrees with native variant identity")
    if record.get("arch") != record["triplet"].split("-")[0]:
        raise ValueError("Dated record disagrees with architecture")
    date_suffix(record["release_date"])
    if record.get("publication_date"):
        date_suffix(record["publication_date"])
        if record["publication_date"] < record["release_date"]:
            raise ValueError("Publication date predates archive date")
    if record["channel"] == "master":
        if not re.fullmatch(r"[0-9a-f]{40}", record.get("source_commit", "")):
            raise ValueError("Master requires the full pinned upstream commit")
    elif not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", record["version"]):
        raise ValueError("Tagged release requires a numeric upstream version")


_VERSION = re.compile(r"(?:[0-9]+(?:\.[0-9]+){1,2}|master)\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z", re.I)


def version_name(value: str) -> str:
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ValueError(f"Invalid FFmpeg YAML target: {value!r}")
    return value


def commit_sha(value: object) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("Missing or invalid Git commit SHA")
    return value.lower()

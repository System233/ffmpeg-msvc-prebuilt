"""Filter build recipes against the published catalog."""

from __future__ import annotations

import json
from typing import TypedDict, NotRequired, TYPE_CHECKING
from pathlib import Path

from .identity import utc_release_date, date_suffix, public_version, build_key, version_name
from .state import PublishedState
from .targets import BuildTarget, BlockedTarget, require_recipe_target

if TYPE_CHECKING:
    from .acceptance import WorkerEvidence



def plan_builds(scan: dict, *, state: PublishedState | None = None,
                force: bool = False, validation: bool = False) -> BuildPlan:
    """Select only current source-pinned recipe identities."""
    if scan.get("schema") != 3 or not isinstance(scan.get("jobs"), list):
        raise ValueError("Expected build identity records (schema 3)")
    state = state if state is not None else PublishedState()
    jobs = []
    counts: dict[str, int] = {}
    reused = []
    requested: dict[str, list[dict]] = {}
    dates = {row.get("release_date") for row in scan["jobs"] if row.get("release_date")}
    if len(dates) > 1:
        raise ValueError("One release plan must use one UTC date")
    release_date = next(iter(dates), utc_release_date())
    date_suffix(release_date)
    for record in scan["jobs"]:
        if not all(record.get(key) for key in
                   ("id", "port", "package", "triplet", "version", "recipe_hash")):
            raise ValueError("Plan record is missing its build identity")
        if record.get("yaml") == "master" and (record.get("source_pin", {}).get("ref") == "0" * 40 or record.get("source_pin", {}).get("sha512") == "0" * 128):
            raise ValueError("Recipe-only Master cannot be used as a build plan; use the Master build workflow")
        require_recipe_target(record)
        group = public_version(record)
        requested.setdefault(group, []).append(record)
        existing = None if force else state.find_build(record)
        if force or not existing:
            jobs.append(record)
            counts[record["version"]] = counts.get(record["version"], 0) + 1
        else:
            reused.append({"job": record, "record": existing})
    changed_groups = {public_version(job) for job in jobs}
    def matrix_identity(rows):
        if any(not row.get("recipe_hash") or not row.get("source_pin") for row in rows):
            return None
        return {build_key(row) for row in rows}
    if not force:
        for group, wanted in requested.items():
            if group in changed_groups:
                continue
            latest = state.latest_release(wanted[0])
            if not latest or matrix_identity(wanted) != matrix_identity(latest.get("variants", [])):
                changed_groups.add(group)
    selected_reuse = [row for row in reused if validation or public_version(row["job"]) in changed_groups]
    descriptions = sorted({record["version"] for record in scan["jobs"]})
    required = [row for group, wanted in requested.items() if validation or group in changed_groups for row in wanted]
    result = {"schema": 3, "jobs": jobs, "required": required,
            "publication_required": bool(changed_groups),
            "reuse": selected_reuse,
            "blocked": scan.get("blocked", []),
            "versions": [{"version": version, "pending_variants": counts.get(version, 0)}
                         for version in descriptions]}
    require_coverage(result)
    return result


def require_coverage(plan: dict) -> None:
    """The scheduled and reused rows must partition the exact required matrix."""
    if not isinstance(plan,dict) or any(
            not isinstance(plan.get(k),list) for k in ("required","jobs","reuse")):
        raise ValueError("Missing complete acceptance matrix")
    required = plan["required"]
    reused = plan["reuse"]
    for entry in reused:
        if (not isinstance(entry,dict) or set(entry) not in
                ({"job","record"},{"job","worker"})
                or not isinstance(entry.get("worker",entry.get("record")),dict)):
            raise ValueError("Invalid acceptance reuse entry")
    actual = [*plan["jobs"], *(entry["job"] for entry in reused)]
    def index(rows):
        by_id = {}
        for row in rows:
            if not isinstance(row,dict) or not isinstance(row.get("id"),str) or not row["id"]:
                raise ValueError("Missing required or accepted variant identity")
            if row["id"] in by_id:
                raise ValueError("Duplicate required or accepted variant")
            by_id[row["id"]] = row
        return by_id
    if index(required) != index(actual):
        raise ValueError("Incomplete or inconsistent acceptance matrix")


def planned_row(plan: dict, identifier: str) -> dict:
    require_coverage(plan)
    rows = [r for r in plan["jobs"] if r["id"] == identifier]
    if len(rows) != 1:
        raise ValueError("Missing or ambiguous planned worker")
    return rows[0]


class PlanRequest(TypedDict):
    yaml: str
    date: str
    repository_commit: str
    plan_attempt: int
    production: bool
    ref: str
    commit: str
    sha512: str
    pr_head: NotRequired[str]
    pr_base: NotRequired[str]
    vcpkg_tag: NotRequired[str]


class PublishedReuse(TypedDict):
    job: BuildTarget
    record: dict


class WorkerReuse(TypedDict):
    job: BuildTarget
    worker: WorkerEvidence


class VersionCount(TypedDict):
    version: str
    pending_variants: int


class BuildPlan(TypedDict):
    schema: int
    jobs: list[BuildTarget]
    required: list[BuildTarget]
    reuse: list[PublishedReuse | WorkerReuse]
    blocked: list[BlockedTarget]
    publication_required: bool
    versions: list[VersionCount]


class VersionPlan(BuildPlan):
    request: PlanRequest


def plan_file(directory: Path, version: str) -> Path:
    return directory / "versions" / version_name(version) / "ffbuild-plan.json"


def plan_files(directory: Path) -> list[Path]:
    """Enumerate only the version plan namespace."""
    return sorted((directory / "versions").glob("*/ffbuild-plan.json"))


def require_request_targets(request: dict, rows: list[dict]) -> None:
    version = version_name(request["yaml"])
    date_suffix(request["date"])
    if any(row["yaml"] != version or row["release_date"] != request["date"] for row in rows):
        raise ValueError("Plan target differs from requested version or date")
    if version == "master" and rows:
        from .master import snapshot
        from .identity import resolve_source_pin
        pin = snapshot({k:request[k] for k in ("ref","commit","sha512")})
        describe = pin["ref"].removeprefix("n")
        expected = resolve_source_pin({},describe,snapshot=pin)
        if any(row["version"] != describe or row["source_pin"] != expected for row in rows):
            raise ValueError("Plan target differs from requested Master source")
    if rows and any(row["source_pin"] != rows[0]["source_pin"] for row in rows):
        raise ValueError("Plan targets use different upstream source pins")


def read_version_plan(directory: Path, version: str, generation: int) -> VersionPlan:
    """Validate the common wire contract before caller-specific authority checks."""
    file = plan_file(directory, version)
    if (not file.is_file() or file.is_symlink() or file.parent.is_symlink()
            or (directory / "versions").is_symlink()
            or not file.resolve().is_relative_to(directory.resolve())
            or file.stat().st_size > 8_000_000):
        raise ValueError("Missing, unsafe or oversized build Plan")
    plan = json.loads(file.read_text(encoding="utf-8-sig"))
    if (not isinstance(plan, dict) or plan.get("schema") != 3
            or plan.get("blocked")):
        raise ValueError("Missing complete version Plan")
    request = plan.get("request")
    if (not isinstance(request, dict) or request.get("yaml") != version
            or type(request.get("plan_attempt")) is not int
            or request["plan_attempt"] != generation):
        raise ValueError("Plan differs from its version or generation")
    require_coverage(plan)
    if "release_date" in plan:
        raise ValueError("Redundant Plan date")
    for row in plan["required"]:
        require_recipe_target(row)
    require_request_targets(request,plan["required"])
    return plan


def write_github_output(result: dict, path: Path, *, matrix: list[dict] | None = None) -> None:
    """Validate flat work units and emit the requested CI matrix projection."""
    tasks = result["jobs"]
    # GitHub Actions' own 256-job limit is a platform constraint, not a
    # declaration of the current FFmpeg matrix size.
    if len(tasks) > 256 or len({job.get("yaml") for job in tasks}) > 1:
        raise ValueError("CI matrix must contain one FFmpeg version and at most 256 jobs")
    identities = [(job.get("triplet"), job.get("package")) for job in tasks]
    if any(not all(identity) for identity in identities) or len(identities) != len(set(identities)):
        raise ValueError("Missing or duplicate CI target identity")
    job_ids = [job.get("id") for job in tasks if job.get("id") is not None]
    if len(job_ids) != len(set(job_ids)):
        raise ValueError("Duplicate CI job identity")
    from .github import write_outputs
    write_outputs({"matrix":tasks if matrix is None else matrix,
                   "publication_required":bool(result.get("publication_required",bool(tasks)))},path)

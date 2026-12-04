"""Filter build recipes against the published catalog."""

from __future__ import annotations

import json
from typing import Any

from .identity import utc_release_date, date_suffix, public_version, source_pin_key
from .state import PublishedState



def plan_builds(scan: dict, *, state: PublishedState | None = None,
                force: bool = False, validation: bool = False) -> dict[str, Any]:
    """Select recipe identities; legacy ABI rows are supported for old plans."""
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
                   ("id", "port", "package", "triplet", "version", "recipe_hash" if "recipe_hash" in record else "abi_hash")):
            raise ValueError("Plan record is missing its build identity")
        if record.get("yaml") == "master" and (record.get("source_ref") == "0" * 40 or record.get("sha512") == "0" * 128):
            raise ValueError("Recipe-only Master cannot be used as a build plan; use the Master build workflow")
        record = dict(record, release_date=release_date)
        record.pop("revision", None)
        group = public_version(record)
        requested.setdefault(group, []).append(record)
        channel = "master" if record.get("yaml") == "master" else "release"
        field = "recipe_hash" if "recipe_hash" in record else "abi_hash"
        lookup = state.find_recipe if field == "recipe_hash" else state.find_abi
        options = {"channel": channel, "source_commit": record.get("source_ref") or None}
        if field == "recipe_hash":
            options["validation_hash"] = record.get("validation_hash")
            options["source_pin"] = record.get("source_pin")
        existing = None if force else lookup(record["version"], record["triplet"], record[field], **options)
        if force or not existing:
            jobs.append(record)
            counts[record["version"]] = counts.get(record["version"], 0) + 1
        else:
            reused.append({"job": record, "record": existing})
    changed_groups = {public_version(job) for job in jobs}
    def matrix_identity(rows):
        return {(row["version"], row["triplet"], row["linkage"], row["license"], ("recipe_hash", row["recipe_hash"]) if "recipe_hash" in row else ("abi_hash", row.get("abi_hash")), row.get("recipe_abi"), row.get("validation_hash"), source_pin_key(row.get("source_pin")))
                for row in rows}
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
            "release_date": release_date, "publication_required": bool(changed_groups),
            "reuse": selected_reuse,
            "blocked": scan.get("blocked", []),
            "versions": [{"version": version, "pending_variants": counts.get(version, 0)}
                         for version in descriptions]}
    require_coverage(result)
    return result


def require_coverage(plan: dict) -> None:
    """The scheduled and reused rows must partition the exact required matrix."""
    if "required" not in plan:  # historical plans, never cross-run evidence
        return
    required = plan["required"]
    actual = [*plan["jobs"], *(entry["job"] for entry in plan["reuse"])]
    def index(rows):
        by_id = {}
        for row in rows:
            if row["id"] in by_id:
                raise ValueError("Duplicate required or accepted variant")
            by_id[row["id"]] = row
        return by_id
    if index(required) != index(actual):
        raise ValueError("Incomplete or inconsistent acceptance matrix")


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
    with path.open("a", encoding="utf-8") as output:
        output.write(f"matrix={json.dumps(tasks if matrix is None else matrix, separators=(',', ':'))}\n")
        output.write("publication_required=" + ("true" if result.get("publication_required", bool(tasks)) else "false") + "\n")

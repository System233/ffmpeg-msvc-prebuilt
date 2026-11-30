"""Select native ABI work units and emit a bounded single-version CI matrix.

Planning consumes only verified native vcpkg ABI scans.
"""

from __future__ import annotations

import json
from typing import Any

from .identity import utc_release_date, date_suffix, public_version
from .state import PublishedState



def plan_native(scan: dict, *, state: PublishedState | None = None,
                force: bool = False) -> dict[str, Any]:
    """Filter native vcpkg ABI results by publication state, without hashing.

    The ABI scanner has already resolved the vcpkg graph, including the exact
    Features and dependency ABI. Neither the Python Feature graph nor Git
    change heuristics decide build identity here.
    """
    if scan.get("schema") != 3 or not isinstance(scan.get("jobs"), list):
        raise ValueError("Expected a verified native vcpkg ABI scan (schema 3)")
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
                   ("id", "port", "package", "abi_hash", "triplet", "version")):
            raise ValueError("Native vcpkg scan record is missing its build identity")
        if record.get("yaml") == "master" and (record.get("source_ref") == "0" * 40 or record.get("sha512") == "0" * 128):
            raise ValueError("Recipe-only Master ABI cannot be used as a build plan; use the Master build workflow")
        record = dict(record, release_date=release_date)
        record.pop("revision", None)
        group = public_version(record)
        requested.setdefault(group, []).append(record)
        channel = "master" if record.get("yaml") == "master" else "release"
        existing = None if force else state.find_abi(record["version"], record["triplet"], record["abi_hash"],
                                  channel=channel, source_commit=record.get("source_ref") or None)
        if force or not existing:
            jobs.append(record)
            counts[record["version"]] = counts.get(record["version"], 0) + 1
        else:
            reused.append({"job": record, "record": existing})
    changed_groups = {public_version(job) for job in jobs}
    def matrix_identity(rows):
        return {(row["version"], row["triplet"], row["linkage"], row["license"], row.get("abi_hash"), row.get("recipe_abi"))
                for row in rows}
    if not force:
        for group, wanted in requested.items():
            if group in changed_groups:
                continue
            latest = state.latest_release(wanted[0])
            if not latest or matrix_identity(wanted) != matrix_identity(latest.get("variants", [])):
                changed_groups.add(group)
    selected_reuse = [row for row in reused if public_version(row["job"]) in changed_groups]
    descriptions = sorted({record["version"] for record in scan["jobs"]})
    return {"schema": 3, "jobs": jobs,
            "release_date": release_date, "publication_required": bool(changed_groups),
            "reuse": selected_reuse,
            "blocked": scan.get("blocked", []),
            "versions": [{"version": version, "pending_variants": counts.get(version, 0)}
                         for version in descriptions]}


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

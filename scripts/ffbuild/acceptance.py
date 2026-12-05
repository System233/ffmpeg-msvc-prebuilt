"""Compact evidence of a completed native worker, separate from its ZIP payload."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import TypedDict

from .identity import require_recipe_target, commit_sha, file_sha256
from .planner import planned_row
from .recipe import digest
from .targets import BuildTarget


class ArtifactBinding(TypedDict):
    id: int
    digest: str


class WorkerAcceptance(TypedDict):
    schema: int
    run_id: int
    attempt: int
    plan_attempt: int
    repository_commit: str
    plan_sha256: str
    target: str
    variant: str
    artifact: ArtifactBinding
    files: dict[str, str]
    reports: dict[str, dict]


class WorkerEvidence(TypedDict):
    plan_artifact: ArtifactBinding
    record: WorkerAcceptance
    release_date: str
    job_id: int


def artifact_identity(artifact: dict) -> ArtifactBinding:
    value = artifact.get("digest", "")
    if not isinstance(value, str):
        raise ValueError("Missing distribution artifact digest")
    value = value.removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("Missing distribution artifact digest")
    raw = artifact.get("id")
    if type(raw) is not int and (not isinstance(raw,str) or not raw.isascii() or not raw.isdecimal()):
        raise ValueError("Invalid distribution artifact identifier")
    identifier = int(raw)
    if identifier <= 0:
        raise ValueError("Invalid distribution artifact identifier")
    return {"id": identifier, "digest": value}


def target_identity(row: BuildTarget) -> str:
    """Full recipe, source and target identity, independent of run/date."""
    fields = ("yaml", "version", "port", "tester_port", "package", "triplet",
              "features", "requested_features", "license", "linkage",
              "recipe_hash", "source_ref", "ref", "sha512",
              "source_pin")
    require_recipe_target(row)
    if row["yaml"] == "master" and row["source_pin"]["sha512"] != row.get("sha512"):
        raise ValueError("Master source checksum differs from exact source pin")
    return digest({field: row.get(field) for field in fields})


def payload_hashes(folder: Path) -> dict:
    result = {}
    for path in folder.iterdir():
        if (not path.is_file() or path.is_symlink() or
                not path.name.endswith((".zip", ".var.yaml"))):
            raise ValueError("Unexpected distribution file")
        result[path.name] = file_sha256(path)
    if not result:
        raise ValueError("Empty distribution")
    return result


def expected_payload_names(row: dict) -> set[str]:
    from .identity import archive_names
    return {row["id"]+".var.yaml",row["id"]+".audit.zip",*archive_names(row).values()}


def read_report(path: Path, suite: str, row: dict) -> dict:
    from .sdk_validation import assert_report
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 128 * 1024:
        raise ValueError("Missing or oversized SDK validation report: " + suite)
    record = json.loads(path.read_text(encoding="utf-8"))
    assert_report(record, suite, row)
    return record


SDK_REPORT_FILES = {
    "verify-sdk": "public-sdk-tests.json",
    "verify-installed-sdk": "installed-sdk-tests.json",
}


def required_reports(row: BuildTarget) -> tuple[str, ...]:
    """Published targets require public SDK evidence; static also needs installed SDK."""
    if row["linkage"] == "shared":
        return ("verify-sdk",)
    if row["linkage"] == "static":
        return tuple(SDK_REPORT_FILES)
    raise ValueError("Invalid SDK linkage")


def worker_binding(plan_file: Path, row: BuildTarget, *,
                   run_id: int, attempt: int, plan_attempt: int,
                   repository_commit: str, artifact: dict) -> dict:
    """One canonical record binding for both producers and verifiers."""
    if (any(type(v) is not int for v in (run_id,attempt,plan_attempt))
            or not 1 <= plan_attempt <= attempt or run_id <= 0):
        raise ValueError("Invalid worker run or plan generation")
    return {"schema": 1, "run_id": run_id, "attempt": attempt,
            "plan_attempt": plan_attempt, "repository_commit": commit_sha(repository_commit),
            "plan_sha256": file_sha256(plan_file), "target": target_identity(row),
            "variant": row["id"], "artifact": artifact_identity(artifact)}


def record_worker(plan_file: Path, row: dict, folder: Path, *,
                  run_id: int, attempt: int, repository_commit: str,
                  plan_attempt: int, artifact: dict, reports: dict[str, Path]) -> WorkerAcceptance:
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    planned = planned_row(plan, row["id"])
    request = plan["request"]
    if (request["repository_commit"] != commit_sha(repository_commit) or
            request["plan_attempt"] != plan_attempt or not 1 <= plan_attempt <= attempt or run_id <= 0):
        raise ValueError("Worker does not belong to this plan generation")
    if planned != row:
        raise ValueError("Worker target differs from immutable plan")
    if set(reports) != set(required_reports(row)):
        raise ValueError("Missing required SDK acceptance reports")
    files = payload_hashes(folder)
    if set(files) != expected_payload_names(row):
        raise ValueError("Incomplete or unexpected distribution assets")
    binding = worker_binding(plan_file,planned,run_id=run_id,attempt=attempt,
                             plan_attempt=plan_attempt,repository_commit=repository_commit,
                             artifact=artifact)
    return {**binding, "files": files,
            "reports": {suite: read_report(path, suite, planned) for suite,path in reports.items()}}


def verify_record(record: dict, *, row: dict, plan_file: Path,
                  run_id: int, attempt: int, plan_attempt: int,
                  repository_commit: str, artifact: dict) -> None:
    expected = worker_binding(plan_file,row,run_id=run_id,attempt=attempt,
                              plan_attempt=plan_attempt,repository_commit=repository_commit,
                              artifact=artifact)
    if (not isinstance(record,dict) or set(record) != {*expected,"files","reports"}
            or any(type(record[k]) is not type(v) or record[k] != v for k,v in expected.items())
            or type(record["artifact"].get("id")) is not int):
        raise ValueError("Worker evidence differs from trusted plan or artifact")
    results = record.get("reports")
    if not isinstance(results, dict) or set(results) != set(required_reports(row)):
        raise ValueError("Worker evidence lacks required acceptance reports")
    from .sdk_validation import assert_report
    for suite, result in results.items():
        assert_report(result, suite, row)
    files = record.get("files")
    if (not isinstance(files,dict) or set(files) != expected_payload_names(row) or
            any(Path(k).name != k or not k.endswith((".zip",".var.yaml")) or
                not isinstance(v,str) or not re.fullmatch(r"[0-9a-f]{64}",v) for k,v in files.items())):
        raise ValueError("Worker evidence lacks distribution integrity")


def verify_payload(record: dict, folder: Path) -> None:
    if payload_hashes(folder) != record["files"]:
        raise ValueError("Distribution payload differs from completed worker evidence")


def main() -> None:
    from .native_build import load_job
    row = load_job("FFBUILD_JOB")
    from .planner import plan_file
    plan = plan_file(Path("build-plan"), row["yaml"])
    reports = {suite:Path(SDK_REPORT_FILES[suite]) for suite in required_reports(row)}
    record = record_worker(plan,row,Path("Release"),
        run_id=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
        repository_commit=os.environ["GITHUB_SHA"], plan_attempt=int(os.environ["PLAN_ATTEMPT"]),
        artifact={"id": os.environ["DISTRIBUTION_ID"], "digest": os.environ["DISTRIBUTION_DIGEST"]},
        reports=reports)
    Path("worker-acceptance.json").write_text(json.dumps(record, sort_keys=True, indent=2)+"\n",encoding="utf-8")


if __name__ == "__main__":
    main()

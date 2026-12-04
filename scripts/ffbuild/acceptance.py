"""Compact evidence of a completed native worker, separate from its ZIP payload."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from .planner import require_coverage
from .recipe import digest
from .autoheal.models import commit_sha, version_name


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def artifact_identity(artifact: dict) -> dict:
    value = artifact.get("digest", "")
    if not isinstance(value, str):
        raise ValueError("Missing distribution artifact digest")
    value = value.removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("Missing distribution artifact digest")
    identifier = int(artifact["id"])
    if identifier <= 0:
        raise ValueError("Invalid distribution artifact identifier")
    return {"id": identifier, "digest": value}


def target_identity(row: dict) -> str:
    """Full recipe, acceptance, source and target identity, independent of run/date."""
    fields = ("yaml", "version", "port", "tester_port", "package", "triplet",
              "features", "requested_features", "license", "linkage",
              "recipe_hash", "validation_hash", "source_ref", "ref", "sha512",
              "source_pin")
    for field in ("recipe_hash", "validation_hash"):
        if not re.fullmatch(r"[0-9a-f]{64}", row.get(field, "")):
            raise ValueError("Missing full worker identity: " + field)
    pin = row.get("source_pin")
    if (not isinstance(pin, dict) or not pin.get("repository") or not pin.get("ref") or
            not re.fullmatch(r"[0-9a-f]{128}", pin.get("sha512") or "") or
            pin["sha512"] == "0"*128):
        raise ValueError("Missing upstream source pin")
    if row.get("yaml") == "master" and (
            not re.fullmatch(r"[0-9a-f]{40}", row.get("source_ref", ""))
            or not re.fullmatch(r"[0-9a-f]{128}", row.get("sha512", ""))
            or pin["ref"] != row["source_ref"] or pin["sha512"] != row["sha512"]):
        raise ValueError("Missing pinned Master source")
    return digest({field: row.get(field) for field in fields})


def planned_row(plan: dict, identifier: str) -> dict:
    require_coverage(plan)
    if "required" not in plan:
        raise ValueError("Legacy plan cannot produce reusable evidence")
    rows = [r for r in plan["jobs"] if r["id"] == identifier]
    if len(rows) != 1:
        raise ValueError("Missing or ambiguous planned worker")
    return rows[0]


def payload_hashes(folder: Path) -> dict:
    result = {}
    for path in folder.iterdir():
        if (not path.is_file() or path.is_symlink() or
                not path.name.endswith((".zip", ".var.yaml"))):
            raise ValueError("Unexpected distribution file")
        result[path.name] = sha256(path)
    if not result:
        raise ValueError("Empty distribution")
    return result


def report_hash(path: Path, suite: str) -> str:
    record = json.loads(path.read_text(encoding="utf-8"))
    if (record.get("schema") != 1 or record.get("suite") != suite or
            record.get("passed") is not True or not record.get("results")):
        raise ValueError("Incomplete SDK validation: " + suite)
    return sha256(path)


def record_worker(plan_file: Path, row: dict, folder: Path, *,
                  run_id: int, attempt: int, repository_commit: str,
                  plan_attempt: int, artifact: dict, reports: dict[str, Path]) -> dict:
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    planned = planned_row(plan, row["id"])
    request = plan["request"]
    if (request["repository_commit"] != commit_sha(repository_commit) or
            request["plan_attempt"] != plan_attempt or not 1 <= plan_attempt <= attempt or run_id <= 0):
        raise ValueError("Worker does not belong to this plan generation")
    if planned != {k:v for k,v in row.items() if k != "seed_key"}:
        raise ValueError("Worker target differs from immutable plan")
    expected = {"verify-sdk"}
    if row["linkage"] == "static":
        expected.add("verify-installed-sdk")
    if set(reports) != expected:
        raise ValueError("Missing required SDK acceptance reports")
    files = payload_hashes(folder)
    if not {row["id"] + ".var.yaml", row["id"] + ".audit.zip"} <= files.keys():
        raise ValueError("Distribution metadata or audit evidence missing")
    return {"schema": 1, "run_id": run_id, "attempt": attempt,
            "plan_attempt": plan_attempt, "repository_commit": repository_commit,
            "plan_sha256": sha256(plan_file), "target": target_identity(planned),
            "variant": row["id"], "artifact": artifact_identity(artifact),
            "files": files,
            "reports": {suite: report_hash(path, suite) for suite,path in reports.items()}}


def verify_record(record: dict, *, row: dict, plan_file: Path,
                  run_id: int, attempt: int, plan_attempt: int,
                  repository_commit: str, artifact: dict) -> None:
    expected = {"schema": 1, "run_id": run_id, "attempt": attempt,
                "plan_attempt": plan_attempt, "repository_commit": repository_commit,
                "plan_sha256": sha256(plan_file), "target": target_identity(row),
                "variant": row["id"], "artifact": artifact_identity(artifact)}
    if any(record.get(k) != v for k,v in expected.items()):
        raise ValueError("Worker evidence differs from trusted plan or artifact")
    reports = {"verify-sdk"}
    if row["linkage"] == "static":
        reports.add("verify-installed-sdk")
    hashes = record.get("reports")
    if (not isinstance(hashes, dict) or set(hashes) != reports or
            any(not isinstance(v,str) or not re.fullmatch(r"[0-9a-f]{64}",v) for v in hashes.values())):
        raise ValueError("Worker evidence lacks required acceptance reports")
    files = record.get("files")
    if (not isinstance(files,dict) or not {row["id"]+".var.yaml",row["id"]+".audit.zip"} <= files.keys() or
            any(Path(k).name != k or not k.endswith((".zip",".var.yaml")) or
                not isinstance(v,str) or not re.fullmatch(r"[0-9a-f]{64}",v) for k,v in files.items())):
        raise ValueError("Worker evidence lacks distribution integrity")


def verify_payload(record: dict, folder: Path) -> None:
    if payload_hashes(folder) != record["files"]:
        raise ValueError("Distribution payload differs from completed worker evidence")


def main() -> None:
    row = json.loads(os.environ["FFBUILD_JOB"])
    plan = Path("build-plan/versions") / version_name(row["yaml"]) / "ffbuild-plan.json"
    reports = {"verify-sdk": Path("public-sdk-tests.json")}
    if row["linkage"] == "static":
        reports["verify-installed-sdk"] = Path("installed-sdk-tests.json")
    record = record_worker(plan,row,Path("Release"),
        run_id=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
        repository_commit=os.environ["GITHUB_SHA"], plan_attempt=int(os.environ["PLAN_ATTEMPT"]),
        artifact={"id": os.environ["DISTRIBUTION_ID"], "digest": os.environ["DISTRIBUTION_DIGEST"]},
        reports=reports)
    Path("worker-acceptance.json").write_text(json.dumps(record, sort_keys=True, indent=2)+"\n",encoding="utf-8")


if __name__ == "__main__":
    main()

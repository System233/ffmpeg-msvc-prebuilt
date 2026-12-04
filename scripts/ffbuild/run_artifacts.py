"""Recover only artifacts produced by successful jobs of one immutable plan."""
from __future__ import annotations

import argparse
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from .autoheal import github
from .autoheal.models import commit_sha


def attempts(run_id: int, current: int, first: int = 1):
    if not 1 <= first <= current <= 100:
        raise ValueError("Invalid run attempt range")
    repo = github.repository()
    for number in range(first, current + 1):
        base = f"repos/{repo}/actions/runs/{run_id}/attempts/{number}"
        info = github.api(base)
        jobs = github.collection(base + "/jobs", "jobs")
        if int(info.get("run_attempt", number)) != number:
            raise ValueError("Attempt identity differs")
        yield number, info, [j for j in jobs if int(j.get("run_attempt", number)) == number]


def plan_generations(history: list, artifacts: list[dict]) -> dict[int, dict | None]:
    """Every root Plan execution is a boundary, even a failed or expired one."""
    result = {}
    for number, _, jobs in history:
        producers = [j for j in jobs if j.get("name", "").split(" / ")[-1] == "plan"
                     and j.get("conclusion") != "skipped"]
        if not producers:
            continue
        if len(producers) != 1:
            raise ValueError("Ambiguous root Plan producer")
        producer = producers[0]
        matches = [a for a in artifacts if a.get("name") == f"ffbuild-plans-a{number}"
                   and not a.get("expired")]
        result[number] = (matches[0] if producer.get("conclusion") == "success"
                          and producer.get("started_at") and len(matches) == 1
                          and matches[0].get("created_at", "") >= producer["started_at"] else None)
    return result



def plan_artifact(run_id: int, current: int, artifacts: list[dict],
                  *, expected: int | None = None) -> tuple[int, dict, list] | None:
    """Select the current root Plan for acceptance/publication, never a predecessor."""
    history = list(attempts(run_id, current))
    generations = plan_generations(history, artifacts)
    if not generations:
        return None
    number = max(generations)
    artifact = generations[number]
    if artifact is None or (expected is not None and expected != number):
        return None
    return number, artifact, history


def plan_file(directory: Path, version: str) -> Path:
    from .autoheal.models import version_name
    return directory / "versions" / version_name(version) / "ffbuild-plan.json"


def effective_workers(history: list, first: int, rows: list[dict]) -> dict:
    """Latest execution of each exact matrix job, within the selected plan."""
    result = {}
    ids = {r["id"] for r in rows}
    for number, _, jobs in history:
        if number < first:
            continue
        seen = set()
        for job in jobs:
            name = job.get("name", "").split(" / ")[-1]
            if not name.startswith("ffbuild-") or name[8:] not in ids:
                continue
            variant = name[8:]
            if variant in seen:
                raise ValueError("Ambiguous matrix worker job")
            seen.add(variant)
            result[variant] = (number, job)
    return result


def select_artifacts(rows: list[dict], history: list, first: int,
                     artifacts: list[dict]) -> dict[str, str]:
    selected = {}
    workers = effective_workers(history, first, rows)
    if len(workers) != len(rows):
        raise ValueError("Incomplete matrix worker history")
    for row in rows:
        variant = row["id"]
        number, job = workers[variant]
        if job.get("conclusion") != "success":
            raise ValueError(f"Latest worker is not successful: {variant}")
        name = f"{variant}-a{number}"
        matches = [a for a in artifacts if a.get("name") == name and not a.get("expired")]
        if len(matches) != 1 or str(matches[0].get("created_at", "")) < str(job.get("started_at", "")):
            raise ValueError(f"Missing successful worker artifact: {name}")
        selected[variant] = name
    return selected


def require_worker_success(row: dict, job: dict) -> None:
    """The producer must have executed every required acceptance step."""
    required = {
        "Prepare architecture-specific MSVC host",
        "Build and test via native vcpkg",
        "Verify and package installed vcpkg result",
        "Validate extracted public SDK and CLI",
        "Upload distribution and internal audit evidence",
        "Record completed worker acceptance",
        "Upload compact acceptance record",
    }
    if row["linkage"] == "static":
        required.add("Validate independent installed SDK consumers")
    if (job.get("conclusion") != "success" or type(job.get("id")) is not int or job["id"] <= 0
            or job.get("name", "").split(" / ")[-1] != "ffbuild-"+row["id"]):
        raise ValueError("Worker did not complete successfully")
    for name in required:
        steps = [step for step in job.get("steps", []) if step.get("name") == name]
        if len(steps) != 1 or steps[0].get("conclusion") != "success":
            raise ValueError("Missing successful acceptance step: " + name)


def worker_evidence(run_id: int, row: dict, *, plan_file_path: Path,
                    plan_attempt: int, attempt: int, repository_commit: str,
                    job: dict, distribution: dict, artifacts: list[dict]) -> dict:
    """Read only the compact record from the exact successful worker attempt."""
    from .acceptance import verify_record
    name = f"acceptance-a{attempt}-{row['id']}"
    matches = [a for a in artifacts if a.get("name") == name and not a.get("expired")]
    if (job.get("conclusion") != "success" or len(matches) != 1 or
            not job.get("started_at") or
            matches[0].get("created_at", "") < job["started_at"]):
        raise ValueError("Missing successful worker acceptance record")
    require_worker_success(row, job)
    if (distribution.get("name") != f"{row['id']}-a{attempt}" or distribution.get("expired")
            or distribution.get("created_at", "") < job["started_at"]):
        raise ValueError("Distribution is not from the exact successful worker")
    with TemporaryDirectory(prefix="ffbuild-acceptance-") as tmp:
        folder = Path(tmp)
        github.download_artifact(run_id, name, folder)
        file = folder / "worker-acceptance.json"
        if (not file.is_file() or file.is_symlink() or file.stat().st_size > 262144 or
                list(folder.iterdir()) != [file]):
            raise ValueError("Invalid worker acceptance record")
        record = json.loads(file.read_text(encoding="utf-8"))
        verify_record(record, row=row, plan_file=plan_file_path, run_id=run_id,
                      attempt=attempt, plan_attempt=plan_attempt,
                      repository_commit=repository_commit, artifact=distribution)
        return record


def collect_release(plan_attempt: int, dest: Path, plan_path: Path, version: str) -> None:
    run_id = int(os.environ["GITHUB_RUN_ID"])
    current = int(os.environ["GITHUB_RUN_ATTEMPT"])
    sha = commit_sha(os.environ["GITHUB_SHA"])
    repo = github.repository()
    listing = github.collection(f"repos/{repo}/actions/runs/{run_id}/artifacts", "artifacts")
    selected = plan_artifact(run_id, current, listing, expected=plan_attempt)
    if selected is None:
        raise ValueError("No successful plan for this build generation")
    number, artifact, history = selected
    with TemporaryDirectory(prefix="ffbuild-plan-") as tmp:
        path = Path(tmp)
        github.download_artifact(run_id, artifact["name"], path)
        file = plan_file(path, version)
        if not file.is_file() or file.stat().st_size > 8_000_000:
            raise ValueError("Missing or oversized plan")
        plan = json.loads(file.read_text(encoding="utf-8-sig"))
        request = plan.get("request") or {}
        if (plan.get("schema") != 3 or "required" not in plan or plan.get("blocked")
                or request.get("plan_attempt") != number
                or request.get("yaml") != version or request.get("repository_commit") != sha or request.get("production") is not True):
            raise ValueError("Plan differs from this production source and attempt")
        from .planner import require_coverage
        require_coverage(plan)
        rows = plan["jobs"]
        if any(row.get("yaml") != version for row in rows):
            raise ValueError("Plan contains a different version")
        names = select_artifacts(rows, history, number, listing)
        workers = effective_workers(history, number, rows)
        by_id = {row["id"]: row for row in rows}
        records = {}
        for variant, name in names.items():
            row = by_id[variant]
            attempt, job = workers[variant]
            distribution, = [a for a in listing if a.get("name") == name and not a.get("expired")]
            records[variant] = worker_evidence(
                run_id, row, plan_file_path=file, plan_attempt=number, attempt=attempt,
                repository_commit=sha, job=job, distribution=distribution, artifacts=listing)
        if dest.exists() and any(dest.iterdir()):
            raise ValueError("Artifact destination must be empty")
        dest.mkdir(parents=True, exist_ok=True)
        for variant, name in names.items():
            with TemporaryDirectory(prefix="ffbuild-worker-") as scratch:
                folder = Path(scratch)
                github.download_artifact(run_id, name, folder)
                if variant in records:
                    from .acceptance import verify_payload
                    verify_payload(records[variant], folder)
                if not (folder / (variant + ".var.yaml")).is_file():
                    raise ValueError("Worker artifact differs from planned identity")
                for src in folder.iterdir():
                    if not src.is_file() or src.is_symlink() or not (src.name.endswith(".zip") or src.name.endswith(".var.yaml")):
                        raise ValueError("Unexpected worker artifact layout")
                    target = dest / src.name
                    if target.exists():
                        raise ValueError("Overlapping worker assets")
                    shutil.move(str(src), str(target))
        from .worker_reuse import recover
        recover(plan.get("reuse", []), dest)
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--yaml", required=True)
    parser.add_argument("--plan-attempt", required=True, type=int)
    parser.add_argument("--artifacts", type=Path, default=Path("artifacts"))
    parser.add_argument("--plan", type=Path, default=Path("ffbuild-plan.json"))
    args = parser.parse_args()
    collect_release(args.plan_attempt, args.artifacts, args.plan, args.yaml)


if __name__ == "__main__":
    main()

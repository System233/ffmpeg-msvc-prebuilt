"""Recover only artifacts produced by successful jobs of one immutable plan."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from functools import lru_cache
from typing import TYPE_CHECKING
from pathlib import Path
from tempfile import TemporaryDirectory

from . import github
from .identity import commit_sha
from .planner import plan_file, read_version_plan

if TYPE_CHECKING:
    from .acceptance import WorkerAcceptance
    from .targets import BuildTarget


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


def plan_artifact_name(generation: int) -> str:
    return f"ffbuild-plans-a{generation}"


def distribution_name(variant: str, attempt: int) -> str:
    return f"{variant}-a{attempt}"


def worker_variant(job: dict) -> str | None:
    name = job.get("name", "").split(" / ")[-1]
    return name.removeprefix("ffbuild-") if name.startswith("ffbuild-") else None


def produced_artifact(artifacts: list[dict], name: str, job: dict) -> dict | None:
    """Only a unique, unexpired artifact created after this job started."""
    matches = [a for a in artifacts if a.get("name") == name and not a.get("expired")]
    started = job.get("started_at")
    if (len(matches) == 1 and isinstance(started, str) and started
            and matches[0].get("created_at", "") >= started):
        return matches[0]
    return None


def plan_producer(jobs: list[dict]) -> dict | None:
    matches = [j for j in jobs if j.get("name","").split(" / ")[-1] == "plan"
               and j.get("conclusion") != "skipped"]
    if len(matches) > 1:
        raise ValueError("Ambiguous root Plan producer")
    return matches[0] if matches else None


def plan_generations(history: list, artifacts: list[dict]) -> dict[int, dict | None]:
    """Every root Plan execution is a boundary, even a failed or expired one."""
    result = {}
    for number, _, jobs in history:
        producer = plan_producer(jobs)
        if producer is None:
            continue
        result[number] = (produced_artifact(artifacts, plan_artifact_name(number), producer)
                          if producer.get("conclusion") == "success" else None)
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


def effective_workers(history: list, variants: set[str], generations) -> dict:
    """Latest actual execution per target, with the governing Plan generation.

    A new root Plan (including a failed one) starts a new generation. A
    skipped matrix entry is not an execution and cannot replace real evidence.
    """
    result = {}
    generation = None
    for number, _, jobs in history:
        if number in generations:
            generation = number
        seen = set()
        for job in jobs:
            variant = worker_variant(job)
            if variant not in variants:
                continue
            if variant in seen:
                raise ValueError("Ambiguous matrix worker job")
            seen.add(variant)
            if generation is not None and job.get("conclusion") != "skipped":
                result[variant] = (generation, number, job)
    return result


def current_workers(history: list, generation: int, rows: list[dict]) -> dict:
    generations = {generation}
    for number,_,jobs in history:
        if number > generation and plan_producer(jobs) is not None:
            raise ValueError("Selected Plan generation has been superseded")
    return {v:(attempt,job) for v,(_,attempt,job) in
            effective_workers(history,{r["id"] for r in rows},generations).items()}


# These are stable execution obligations, not human-readable step titles.
WORKER_STEPS = ("prepare-host", "native-build", "worker-package",
                "distribution", "record-acceptance", "upload-acceptance")


def step_names(workflow: str, job: str, keys: tuple[str, ...], *, commit: str | None = None) -> dict[str, str]:
    """Translate stable step IDs to the REST API's actual step names."""
    import yaml
    from .versions import ROOT
    if commit is None:
        document = (ROOT / workflow).read_text(encoding="utf-8")
    else:
        # Callers have already authenticated the producer commit (trusted
        # main history or a scoped PR merge). Never execute historical code.
        producer = commit_sha(commit)
        result = subprocess.run(["git","show",f"{producer}:{workflow}"],cwd=ROOT,
                                capture_output=True,check=False)
        if result.returncode:
            raise ValueError("Producer workflow definition unavailable")
        document = result.stdout.decode("utf-8")
    steps = yaml.safe_load(document)["jobs"][job]["steps"]
    result = {}
    for key in keys:
        matches = [step for step in steps if step.get("id") == key]
        if len(matches) != 1 or not isinstance(matches[0].get("name"), str):
            raise ValueError("Missing or ambiguous step ID: " + key)
        result[key] = matches[0]["name"]
    if len(set(result.values())) != len(result):
        raise ValueError("Ambiguous step names")
    return result


@lru_cache(maxsize=32)
def worker_step_names(commit: str | None = None) -> dict[str, str]:
    from .acceptance import SDK_REPORT_FILES
    return step_names(".github/workflows/build-version.yml", "build",
                      (*WORKER_STEPS, *SDK_REPORT_FILES), commit=commit)


PR_GATE = "all-checks-passed"


def has_matrix_acceptance(jobs: list[dict], *, commit: str) -> bool:
    name = step_names(github.VALIDATE_WORKFLOW, PR_GATE, ("verify-matrix",), commit=commit)["verify-matrix"]
    final = [job for job in jobs if job.get("name") == PR_GATE]
    if len(final) != 1 or final[0].get("conclusion") != "success":
        return False
    steps = [step for step in final[0].get("steps", []) if step.get("name") == name]
    return len(steps) == 1 and steps[0].get("conclusion") == "success"


def require_worker_success(row: BuildTarget, job: dict, *, commit: str | None = None) -> None:
    """The producer must have executed every required acceptance step."""
    names = worker_step_names(commit)
    from .acceptance import required_reports
    required = (*WORKER_STEPS, *required_reports(row))
    if (job.get("conclusion") != "success" or type(job.get("id")) is not int or job["id"] <= 0
            or worker_variant(job) != row["id"]):
        raise ValueError("Worker did not complete successfully")
    for key in required:
        name = names[key]
        steps = [step for step in job.get("steps", []) if step.get("name") == name]
        if len(steps) != 1 or steps[0].get("conclusion") != "success":
            raise ValueError("Missing successful acceptance step: " + name)


def worker_evidence(run_id: int, row: BuildTarget, *, plan_file_path: Path,
                    plan_attempt: int, attempt: int, repository_commit: str,
                    job: dict, artifacts: list[dict]) -> WorkerAcceptance:
    """Read only the compact record from the exact successful worker attempt."""
    from .acceptance import verify_record
    name = f"acceptance-a{attempt}-{row['id']}"
    if job.get("conclusion") != "success":
        raise ValueError("Latest worker is not successful: " + row["id"])
    if produced_artifact(artifacts, name, job) is None:
        raise ValueError("Missing successful worker acceptance record")
    distribution = produced_artifact(artifacts, distribution_name(row["id"], attempt), job)
    if distribution is None:
        raise ValueError("Distribution is not from the exact successful worker")
    require_worker_success(row, job, commit=repository_commit)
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


def verify_workers(rows: list[dict], history: list, generation: int,
                   artifacts: list[dict], *, run_id: int, plan_file_path: Path,
                   repository_commit: str) -> dict[str, WorkerAcceptance]:
    """Verify the complete scheduled matrix, without opening distribution ZIPs."""
    workers = current_workers(history, generation, rows)
    if len(workers) != len(rows):
        raise ValueError("Incomplete matrix worker history")
    result = {}
    for row in rows:
        variant = row["id"]
        attempt, job = workers[variant]
        if job.get("conclusion") != "success":
            raise ValueError("Latest worker is not successful: " + variant)
        result[variant] = worker_evidence(
            run_id,row,plan_file_path=plan_file_path,plan_attempt=generation,
            attempt=attempt,repository_commit=repository_commit,job=job,artifacts=artifacts)
    return result


def download_verified_payload(record: WorkerAcceptance, dest: Path) -> None:
    """Use the same download and exact-payload verification for fresh and reused workers."""
    from .acceptance import verify_payload
    name = distribution_name(record["variant"],record["attempt"])
    with TemporaryDirectory(prefix="ffbuild-worker-") as tmp:
        folder = Path(tmp)
        github.download_artifact(record["run_id"],name,folder)
        verify_payload(record,folder)
        files = list(folder.iterdir())
        if any((dest / src.name).exists() or (dest / src.name).is_symlink() for src in files):
            raise ValueError("Overlapping worker assets")
        for src in files:
            shutil.move(str(src), str(dest / src.name))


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
        plan = read_version_plan(path, version, number)
        request = plan["request"]
        if request.get("repository_commit") != sha or request.get("production") is not True:
            raise ValueError("Plan differs from this production source and attempt")
        records = verify_workers(plan["jobs"],history,number,listing,run_id=run_id,
                                 plan_file_path=file,repository_commit=sha)
        if dest.exists() and any(dest.iterdir()):
            raise ValueError("Artifact destination must be empty")
        dest.mkdir(parents=True, exist_ok=True)
        for record in records.values():
            download_verified_payload(record,dest)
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

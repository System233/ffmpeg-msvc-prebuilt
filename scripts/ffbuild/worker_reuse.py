"""Reuse completed workers from trusted production and scoped PR runs."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import os
import argparse
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from .acceptance import artifact_identity, target_identity, WorkerEvidence
from . import github
from .identity import commit_sha
from .planner import PLAN_FILENAME, BuildPlan, require_coverage, plan_file, read_version_plan, resolve_plan
from . import run_artifacts
from .run_artifacts import worker_evidence


def trusted_main_run(run: dict, *, allow_active: bool = False) -> bool:
    repo = github.repository().lower()
    if ((run.get("status") != "completed" and not allow_active) or run.get("head_branch") != "main" or
            not github.production_workflow(run) or
            (run.get("repository") or {}).get("full_name", "").lower() != repo or
            (run.get("head_repository") or {}).get("full_name", "").lower() != repo):
        return False
    head = commit_sha(run["head_sha"])
    return subprocess.run(["git", "merge-base", "--is-ancestor", head, "origin/main"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0



def trusted_pr_run(run: dict, *, pr_number: int | None = None,
                   allow_active: bool = False) -> tuple[dict, dict[str,bool]] | None:
    """Bind a PR run to a same-repository bot proposal.

    Open PR evidence is reusable only within the same PR; promotion to main
    requires that the PR was merged. Historical heads are checked against
    their actual merge checkout below, not the current branch tip.
    """
    from .github import automatic_pr
    repo = github.repository().lower()
    if (run.get("path") != github.VALIDATE_WORKFLOW
            or run.get("event") != "pull_request"
            or (not allow_active and run.get("status") != "completed")
            or (run.get("repository") or {}).get("full_name", "").lower() != repo
            or (run.get("head_repository") or {}).get("full_name", "").lower() != repo):
        return None
    pr = github.pr_for_run(run)
    if not pr:
        return None
    selected = automatic_pr(pr, repo)
    if (not selected or run.get("head_branch") != pr["head"]["ref"]
            or (pr.get("state") != "open" and pr.get("merged") is not True)
            or (pr.get("merged") is not True and pr.get("number") != pr_number)):
        return None
    if pr.get("merged") is True:
        merged = commit_sha(pr["merge_commit_sha"])
        if not ancestor(merged, "origin/main"):
            return None
    return pr, selected


def ancestor(base: str, head: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", base, head],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def pr_plan_commit(run: dict, authority: tuple[dict, dict[str,bool]], request: Mapping[str, Any]) -> str:
    """Verify the actual GitHub merge tree and scope before trusting any record."""
    from .autoheal.scope import verify_pr_merge
    pr, authorized = authority
    head = commit_sha(run["head_sha"])
    base = commit_sha(request["pr_base"])
    merge = commit_sha(request["repository_commit"])
    if (request.get("production") is not False or request.get("yaml") not in authorized
            or commit_sha(request["pr_head"]) != head):
        raise ValueError("PR plan differs from authorized source")
    refs = run.get("pull_requests", [])
    if len(refs) != 1 or refs[0].get("number") != pr["number"]:
        raise ValueError("PR run is not uniquely associated with its proposal")
    # No candidate is checked out or executed. The scope gate protects all
    # executable CI code, dependencies and non-authorized recipes.
    subprocess.run(["git", "fetch", "--no-tags", "origin", base, head, merge],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if not ancestor(base, "origin/main"):
        raise ValueError("PR base is not trusted main history")
    verify_pr_merge(Path.cwd(),base,head,merge,authorized)
    return merge



def load_run(run: dict, wanted: Mapping[str, Mapping[str, Any]], *, pr_number: int | None = None,
             before_attempt: int | None = None) -> dict:
    """Find exact native successes, including generations before a regenerated Plan.

    For the running workflow, only attempts strictly before the current attempt
    are eligible. Other workflow runs must be completed.
    """
    if not wanted:
        return {}
    run_id = int(run["id"])
    current = int(run["run_attempt"])
    if before_attempt is not None:
        if before_attempt != current or before_attempt <= 1:
            return {}
        if run.get("status") not in ("requested", "queued", "waiting", "pending", "in_progress", "completed"):
            return {}
        current = before_attempt - 1
    options = {"allow_active": True} if before_attempt is not None else {}
    main = trusted_main_run(run, **options)
    authority = None if main else trusted_pr_run(run, pr_number=pr_number, **options)
    if not main and not authority:
        return {}
    repo = github.repository()
    listing = github.collection(f"repos/{repo}/actions/runs/{run_id}/artifacts", "artifacts")
    variants = {row["id"] for row in wanted.values()}
    if not any(a.get("name", "").startswith("acceptance-a") and not a.get("expired")
               and any(a["name"].endswith("-"+v) for v in variants) for a in listing):
        return {}
    history = list(run_artifacts.attempts(run_id,current))
    generations = run_artifacts.plan_generations(history, listing)
    executions = run_artifacts.effective_workers(history, variants, generations)
    result = {}
    for generation, artifact in reversed(list(generations.items())):
        if artifact is None:
            continue
        workers = {variant:(attempt,job) for variant,(source,attempt,job) in executions.items()
                   if source == generation and job.get("conclusion") == "success"}
        if not workers:
            continue
        binding = artifact_identity(artifact)
        with TemporaryDirectory(prefix="ffbuild-reuse-plan-") as temp:
            directory = Path(temp)
            github.download_artifact(run_id,artifact["name"],directory)
            for version in sorted({row["yaml"] for row in wanted.values() if row["id"] in workers}):
                path = plan_file(directory,version)
                try:
                    plan = read_version_plan(directory, version, generation)
                except (ValueError, KeyError, TypeError, OSError):
                    continue
                request = plan["request"]
                if main:
                    if request.get("production") is not True or request.get("repository_commit") != run["head_sha"]:
                        continue
                    source_commit = commit_sha(run["head_sha"])
                else:
                    if authority is None or version not in authority[1]:
                        continue
                    source_commit = pr_plan_commit(run, authority, request)
                for row in resolve_plan(plan)[0]:
                    if row.get("yaml") != version or "source_pin" not in row or row["id"] not in workers:
                        continue
                    identity = target_identity(row)
                    if identity not in wanted or row["id"] != wanted[identity]["id"]:
                        continue
                    if row["release_date"] > wanted[identity]["release_date"]:
                        continue
                    attempt, job = workers[row["id"]]
                    try:
                        record = worker_evidence(run_id,row,plan_file_path=path,
                            plan_attempt=generation,attempt=attempt,repository_commit=source_commit,
                            job=job,artifacts=listing)
                    except (ValueError, OSError, RuntimeError, KeyError):
                        continue
                    result[identity] = {"plan_artifact":binding,"record":record,
                                        "release_date":row["release_date"], "job_id":job.get("id")}
    return result


def discover(rows: Sequence[Mapping[str, Any]], *, current_run: int, pr_number: int | None = None,
             current_attempt: int = 1, same_run_only: bool = False) -> dict[str, WorkerEvidence]:
    wanted = {target_identity(row):row for row in rows}
    if not wanted:
        return {}
    repo = github.repository()
    result = {}
    options = {"pr_number":pr_number} if pr_number is not None else {}
    def search(run, **extra):
        try:
            hits = load_run(run,dict(wanted),**options,**extra)
        except (ValueError, KeyError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f"Warning: previous worker evidence unavailable: {exc}",flush=True)
            return
        result.update(hits)
        for identity in hits:
            wanted.pop(identity,None)
    if current_attempt > 1:
        try:
            run = github.api(f"repos/{repo}/actions/runs/{current_run}")
            if int(run["id"]) != current_run or int(run["run_attempt"]) != current_attempt:
                raise ValueError("Current run attempt differs from planner")
            search(run,before_attempt=current_attempt)
        except (ValueError, KeyError, RuntimeError, OSError) as exc:
            print(f"Warning: previous attempt discovery unavailable: {exc}",flush=True)
    if not wanted or same_run_only:
        return result
    since = (datetime.now(timezone.utc)-timedelta(days=7)).date().isoformat()
    # Scope the bounded listing to relevant workflows. Unrelated Pages,
    # retention and repair runs must not consume the evidence-search budget.
    runs = []
    for workflow in (*github.PRODUCTION_WORKFLOWS,github.VALIDATE_WORKFLOW):
        try:
            runs.extend(github.workflow_runs(workflow,status="completed",created=">="+since,
                              **({"branch":"main"} if workflow in github.PRODUCTION_WORKFLOWS else {})))
        except (ValueError, KeyError, RuntimeError, OSError) as exc:
            print(f"Warning: prior worker discovery unavailable: {exc}",flush=True)
    for run in sorted(runs,key=lambda r:(r.get("created_at",""),int(r["id"])),reverse=True):
        if run.get("id") != current_run:
            search(run)
        if not wanted:
            break
    return result


def apply_reuse(plan: BuildPlan, evidence: dict) -> None:
    """Keep required coverage unchanged and remove only exact accepted workers."""
    pending = []
    for row in resolve_plan(plan)[0]:
        identity = target_identity(row)
        source = evidence.get(identity)
        if (source and source["record"]["target"] == identity and
                source["record"]["variant"] == row["id"] and
                source["release_date"] <= row["release_date"]):
            plan["reuse"].append({"id":row["id"],"worker":source})
        else:
            pending.append(row["id"])
    plan["jobs"] = pending
    require_coverage(plan)


def verify_reuse(entries: list[dict], *, pr_number: int | None = None) -> None:
    """Recheck compact remote evidence, without downloading distribution ZIPs."""
    groups: dict[int,list[dict]] = {}
    for entry in entries:
        if "worker" in entry:
            groups.setdefault(entry["worker"]["record"]["run_id"], []).append(entry)
    for run_id, group in groups.items():
        run = github.api(f"repos/{github.repository()}/actions/runs/{int(run_id)}")
        wanted = {target_identity(entry["job"]):entry["job"] for entry in group}
        options = {"pr_number":pr_number} if pr_number is not None else {}
        if str(run_id) == os.environ.get("GITHUB_RUN_ID") and run.get("status") != "completed":
            current = int(os.environ["GITHUB_RUN_ATTEMPT"])
            if current != int(run["run_attempt"]) or any(
                    entry["worker"]["record"]["attempt"] >= current for entry in group):
                raise ValueError("Same-run reuse must come from a previous attempt")
            options["before_attempt"] = current
        actual = load_run(run, wanted, **options)
        for entry in group:
            if actual.get(target_identity(entry["job"])) != entry["worker"]:
                raise ValueError("Reusable worker changed, expired or lost authorization; replan")


def recover(entries: list[dict], dest: Path) -> None:
    """Recheck remote evidence before downloading/promoting any large payload."""
    verify_reuse(entries)
    for entry in entries:
        if "worker" in entry:
            run_artifacts.download_verified_payload(entry["worker"]["record"],dest)


def collect_release(plan_attempt: int, dest: Path, plan_path: Path, version: str) -> None:
    run_id = int(os.environ["GITHUB_RUN_ID"])
    current = int(os.environ["GITHUB_RUN_ATTEMPT"])
    sha = commit_sha(os.environ["GITHUB_SHA"])
    repo = github.repository()
    listing = github.collection(f"repos/{repo}/actions/runs/{run_id}/artifacts", "artifacts")
    selected = run_artifacts.plan_artifact(run_id, current, listing, expected=plan_attempt)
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
        jobs, reused = resolve_plan(plan)
        records = run_artifacts.verify_workers(jobs,history,number,listing,run_id=run_id,
                                 plan_file_path=file,repository_commit=sha)
        if dest.exists() and any(dest.iterdir()):
            raise ValueError("Artifact destination must be empty")
        dest.mkdir(parents=True, exist_ok=True)
        for record in records.values():
            run_artifacts.download_verified_payload(record,dest)
        recover(reused, dest)
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--yaml", required=True)
    parser.add_argument("--plan-attempt", required=True, type=int)
    parser.add_argument("--artifacts", type=Path, default=Path("artifacts"))
    parser.add_argument("--plan", type=Path, default=Path(PLAN_FILENAME))
    args = parser.parse_args()
    collect_release(args.plan_attempt, args.artifacts, args.plan, args.yaml)


if __name__ == "__main__":
    main()

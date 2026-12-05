"""Collect current repair incidents without creating a task ledger or invoking an Agent."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import github
from ..identity import commit_sha, version_name, file_sha256
from .policy import classify
from .scope import verify_pr_merge
from ..acceptance import target_identity
from ..planner import plan_file, plan_files, read_version_plan
from ..release_trigger import automatic_pr, snapshot
from ..run_artifacts import current_workers, plan_artifact, worker_evidence
from ..targets import load_targets, require_complete_targets
from ..worker_reuse import trusted_main_run, verify_reuse
from ..github import PRODUCTION_WORKFLOWS, VALIDATE_WORKFLOW, production_workflow

LOOKBACK_DAYS = 7
LOG_LIMIT = 128 * 1024 * 1024


def production_request(run: dict, plan: dict | None) -> dict | None:
    """Bind a main-branch production run to its exact plan and source pin."""
    from ..identity import date_suffix
    from ..release_trigger import snapshot
    if run.get("head_branch") != "main" or not production_workflow(run) or not plan:
        return None
    request = plan.get("request")
    if not isinstance(request, dict) or request.get("production") is not True:
        return None
    try:
        version = version_name(request["yaml"])
        if run["path"] == github.MASTER_WORKFLOW and version != "master":
            return None
        if commit_sha(request["repository_commit"]) != commit_sha(run["head_sha"]):
            return None
        date_suffix(request["date"])
        rows = [*plan["jobs"], *(r["job"] for r in plan.get("reuse", []))]
        if not rows or any(r["yaml"] != version or r["release_date"] != request["date"] for r in rows):
            return None
        if version == "master":
            pin = snapshot({k: request[k] for k in ("ref", "commit", "sha512")})
            if any((r.get("ref"), r.get("source_ref"), r.get("sha512")) !=
                   (pin["ref"], pin["commit"], pin["sha512"]) for r in rows):
                return None
        return request
    except (ValueError, KeyError, TypeError):
        return None


def retry_plan_bound_to_run(request: dict, run: dict, generation: int) -> bool:
    """PR CI checks a merge commit; API run head identifies the PR branch."""
    if request.get("plan_attempt") != generation:
        return False
    try:
        commit_sha(request["repository_commit"])
        if run.get("event") == "pull_request":
            commit_sha(request["pr_base"])
            return commit_sha(request["pr_head"]) == commit_sha(run["head_sha"])
        return commit_sha(request["repository_commit"]) == commit_sha(run["head_sha"])
    except (ValueError, KeyError, TypeError):
        return False


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def discover() -> tuple[list[dict], dict[str, list[dict]], list[tuple[dict, dict]]]:
    """Read recent production runs and the latest CI of every authorized open PR."""
    repo = github.repository()
    opened = {}
    proposals = []
    prs = github.collection(f"repos/{repo}/pulls?state=open&base=main", "pulls")
    for pr in prs:
        try:
            selected = automatic_pr(pr, repo)
        except ValueError:
            continue
        if not selected or pr.get("state") != "open":
            continue
        for target in selected:
            opened.setdefault(target, []).append(pr)
        head = commit_sha(pr["head"]["sha"])
        candidates = github.workflow_runs(VALIDATE_WORKFLOW, event="pull_request", head_sha=head)
        matching = [r for r in candidates if r.get("head_sha") == head
                    and any(p.get("number") == pr["number"] for p in r.get("pull_requests", []))]
        if matching and matching[0].get("status") == "completed":
            proposals.append((matching[0], pr))
    # Do not choose one arbitrarily if multiple open proposals own a version.
    proposals = [(run,pr) for run,pr in proposals
                 if all(len(opened[v]) == 1 for v in automatic_pr(pr,repo))]
    since = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).date().isoformat()
    runs = []
    for workflow in PRODUCTION_WORKFLOWS:
        runs.extend(github.workflow_runs(workflow, branch="main", created=">=" + since))
    # Run order is creation order, not completion time. Older long-running
    # jobs may finish after a newer run has already resolved the incident.
    return sorted(runs, key=lambda r: (r.get("created_at", ""), int(r["id"])), reverse=True), opened, proposals


def pr_authorized(run: dict, pr: dict, main: str) -> dict[str,bool] | None:
    repo = github.repository()
    if (run.get("path") != VALIDATE_WORKFLOW or run.get("event") != "pull_request"
            or run.get("status") != "completed"
            or (run.get("repository") or {}).get("full_name", "").lower() != repo.lower()
            or (run.get("head_repository") or {}).get("full_name", "").lower() != repo.lower()
            or pr.get("state") != "open" or pr.get("head", {}).get("sha") != run.get("head_sha")
            or not any(p.get("number") == pr["number"] for p in run.get("pull_requests", []))
            or pr.get("base", {}).get("sha") != main):
        return None
    return automatic_pr(pr, repo)


def authorize_pr_plan(run: dict, pr: dict, plan: dict, main: str, authorized: dict[str,bool]) -> bool:
    request = plan.get("request") or {}
    if (request.get("pr_base") != main or request.get("production") is not False
            or request.get("pr_head") != pr["head"]["sha"] or request.get("yaml") not in authorized):
        return False
    head = commit_sha(pr["head"]["sha"])
    merge = commit_sha(request["repository_commit"])
    _git("fetch","--no-tags","origin",head,merge)
    verify_pr_merge(Path.cwd(),main,head,merge,authorized)
    return True


def read_plans(run: dict, *, directory: Path | None = None) -> tuple[int, dict, list, dict[str, dict], list[dict], list[dict]] | None:
    """Read one root Plan artifact and one attempt history for the entire run."""
    run_id, attempt = int(run["id"]), int(run["run_attempt"])
    repo = github.repository()
    listing = github.collection(f"repos/{repo}/actions/runs/{run_id}/artifacts", "artifacts")
    selected = plan_artifact(run_id, attempt, listing)
    if not selected:
        return None
    generation, artifact, history = selected
    if directory is not None:
        directory.mkdir(parents=True, exist_ok=False)
    with (TemporaryDirectory(prefix="ffbuild-collect-plan-") if directory is None else nullcontext(directory)) as tmp:
        folder = Path(tmp)
        github.download_artifact(run_id, artifact["name"], folder)
        plans = {}
        diagnostics = []
        for file in plan_files(folder):
            try:
                version = version_name(file.parent.name)
                plan = read_version_plan(folder, version, generation)
                request = plan["request"]
                if not retry_plan_bound_to_run(request, run, generation):
                    raise ValueError("Plan is not bound to the current run")
                require_complete_targets(plan["required"], version=version, targets=load_targets())
                for row in plan["required"]:
                    target_identity(row)
                plans[version] = plan
            except (ValueError, KeyError, TypeError, OSError) as exc:
                diagnostics.append({"run_id":run_id, "version":file.parent.name, "reason":str(exc)})
    return generation, artifact, history, plans, listing, diagnostics


def current_targets(version: str, request: dict, scratch: Path) -> dict:
    """Compile the current target matrix without planning or querying state."""
    from ..recipe import VersionRecipe
    from ..versions import has_source, versions
    if version != "master" and (version not in versions() or not has_source(version)):
        return {}
    pin = snapshot({k: request[k] for k in ("ref", "commit", "sha512")}) if version == "master" else None
    rows, _ = VersionRecipe(version, scratch).materialize(
        targets=load_targets(), date=request["date"], snapshot=pin)
    return {target_identity(row): row for row in rows}


def _artifact_logs(run_id: int, name: str, dest: Path) -> list[Path]:
    with TemporaryDirectory(prefix="ffbuild-collect-logs-") as tmp:
        source = Path(tmp)
        github.download_artifact(run_id, name, source)
        candidates = [p for p in source.rglob("*") if p.is_file()
                      and not p.is_symlink() and p.resolve().is_relative_to(source.resolve())
                      and p.suffix.lower() in (".log", ".err", ".txt", ".json")]
        if sum(p.stat().st_size for p in candidates) > LOG_LIMIT:
            raise ValueError("Diagnostic artifact exceeds log budget")
        files = []
        for file in sorted(candidates):
            target = dest / name / file.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, target)
            files.append(target)
        return files


def _job_log(job_id: int, dest: Path) -> Path:
    # GitHub returns the complete job log. It is evidence only.
    if type(job_id) is not int or job_id <= 0:
        raise ValueError("Invalid job identity")
    dest.mkdir(parents=True, exist_ok=True)
    file = dest/"job.log"
    try:
        with file.open("wb") as stream:
            subprocess.run(["gh", "api", f"repos/{github.repository()}/actions/jobs/{job_id}/logs"],
                           stdout=stream, stderr=subprocess.PIPE, timeout=120, check=True)
        if file.stat().st_size > LOG_LIMIT or file.stat().st_size == 0:
            raise ValueError("Unavailable or oversized job log")
        return file
    except (OSError, ValueError, subprocess.SubprocessError):
        file.unlink(missing_ok=True)
        raise


def capture(run_id: int, attempt: int, row: dict, job: dict, artifacts: list[dict],
            root: Path, *, commit: str | None = None) -> dict:
    dest = root/"logs"/str(run_id)/str(attempt)/str(job["id"])
    files = []
    warnings = []
    names = [f"build-logs-a{attempt}-{row['yaml']}-{row['id']}",
             f"sdk-consumer-a{attempt}-{row['id']}"]
    for name in names:
        matches = [a for a in artifacts if a.get("name") == name and not a.get("expired")
                   and job.get("started_at") and a.get("created_at", "") >= job["started_at"]]
        if len(matches) != 1:
            continue
        try:
            files.extend(_artifact_logs(run_id, name, dest))
        except (OSError, RuntimeError, ValueError) as exc:
            warnings.append(f"{name}: {exc}")
    # A worker may fail before buildtrees exist; preserve GitHub's job log too.
    try:
        files.append(_job_log(job["id"], dest))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        warnings.append("Original job log unavailable: " + type(exc).__name__)
    # Classification is diagnostic, not a claim of a common root cause.
    # Read all retained text within the per-artifact budget.
    log = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files)
    phase, reason, eligible = classify(job, log, commit=commit)
    return {"phase": phase, "classification": reason, "repairable": eligible,
            "logs": [{"path": p.relative_to(root).as_posix(), "sha256": file_sha256(p)}
                     for p in files], "warnings": warnings,
            "diagnostic": "\n".join(log.splitlines()[-20:])[-2000:]}


def observations(run: dict, pr: dict | None, main: str, opened: dict,
                 state, scratch: Path, *, diagnostics: list | None = None,
                 blocked_versions: set | None = None, recipe_cache: dict | None = None):
    """Yield exact per-target results; a missing Worker is not a success."""
    if diagnostics is None:
        diagnostics = []
    if blocked_versions is None:
        blocked_versions = set()
    if recipe_cache is None:
        recipe_cache = {}
    if pr is None:
        if not trusted_main_run(run):
            return
        selected = None
    else:
        selected = pr_authorized(run, pr, main)
        if not selected:
            return
    directory = scratch/"collected-plans"/str(run["id"])
    loaded = read_plans(run, directory=directory)
    if loaded is None:
        return
    generation, artifact, history, plans, listing, problems = loaded
    diagnostics.extend(problems)
    for version, plan in plans.items():
        request = plan["request"]
        try:
            if pr is None:
                if version in opened or version in blocked_versions or not production_request(run, plan):
                    continue
                if run.get("path") == github.ALL_WORKFLOW:
                    from ..release_trigger import maintained_stable_versions
                    if version != "master" and version not in maintained_stable_versions():
                        continue
                key = (version, request.get("ref"), request.get("commit"), request.get("sha512"))
                if key not in recipe_cache:
                    recipe_cache[key] = current_targets(version, request, scratch)
                current = recipe_cache[key]
                if set(current) != {target_identity(row) for row in plan["required"]}:
                    continue
            else:
                if version not in selected or not authorize_pr_plan(run, pr, plan, main, selected):
                    continue
            workers = current_workers(history, generation, plan["jobs"])
            reused = {e["job"]["id"]: e for e in plan["reuse"]}
            reusable_workers = [e for e in plan["reuse"] if "worker" in e]
            reuse_verified = True
            try:
                verify_reuse(reusable_workers, pr_number=pr["number"] if pr else None)
            except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                reuse_verified = False
                diagnostics.append({"run_id":run["id"], "version":version, "reason":str(exc)})
            for row in plan["required"]:
                identity = target_identity(row)
                published = state.find_build(row)
                worker = workers.get(row["id"])
                evidence = {"generation":generation, "plan_artifact":{k:artifact[k] for k in ("name","id","digest") if k in artifact},
                            "plan":plan, "row":row, "artifacts":listing}
                if published:
                    yield version, identity, dict(evidence, outcome="published", record=published)
                elif row["id"] in reused:
                    entry = reused[row["id"]]
                    if "worker" in entry and reuse_verified:
                        yield version, identity, dict(evidence, outcome="reused", record=entry)
                    else:
                        yield version, identity, dict(evidence, outcome="pending")
                elif worker and worker[1].get("conclusion") in ("success", "failure", "timed_out"):
                    attempt, job = worker
                    if job["conclusion"] == "success":
                        try:
                            record = worker_evidence(int(run["id"]), row,
                                plan_file_path=plan_file(directory,version),
                                plan_attempt=generation, attempt=attempt, repository_commit=request["repository_commit"],
                                job=job, artifacts=listing)
                        except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                            diagnostics.append({"run_id":run["id"], "version":version, "reason":str(exc)})
                            yield version, identity, dict(evidence, outcome="pending")
                            continue
                        yield version, identity, dict(evidence, outcome="success", attempt=attempt, job=job, record=record)
                    else:
                        yield version, identity, dict(evidence, outcome=job["conclusion"], attempt=attempt, job=job)
                elif version == "master":
                    # Even a canceled/unexecuted Plan can supersede an older
                    # Master source pin. It is not positive acceptance evidence.
                    yield version, identity, dict(evidence, outcome="pending")
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            diagnostics.append({"run_id":run["id"], "version":version, "reason":str(exc)})


def active_scope(runs: list[dict], main: str, diagnostics: list) -> tuple[bool, set[str]]:
    """Defer only active versions when the current production Plan is known."""
    blocked = set()
    unknown = False
    for run in runs:
        if (run.get("status") == "completed" or run.get("head_branch") != "main"
                or run.get("head_sha") != main
                or not production_workflow(run)):
            continue
        try:
            loaded = read_plans(run)
            if loaded is None or loaded[5]:
                unknown = True
                continue
            blocked.update(v for v,p in loaded[3].items() if production_request(run,p))
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            diagnostics.append({"run_id":run["id"], "reason":str(exc)})
            unknown = True
    return unknown, blocked


def collect(destination: Path, *, state=None) -> dict:
    """One bounded, deterministic read-only snapshot for a future batch Repair."""
    from ..state import PublishedState
    from ..recipe_plan import write
    main = commit_sha(github.api(f"repos/{github.repository()}/git/ref/heads/main")["object"]["sha"])
    if _git("rev-parse", "HEAD") != main or _git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Collect requires the exact clean current main checkout")
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("Collect destination must be empty")
    destination.mkdir(parents=True, exist_ok=True)
    state = state or PublishedState()
    runs, opened, proposals = discover()
    seen = set()
    newest_master_pin = None
    incidents = {}
    diagnostics = []
    main_deferred, blocked_versions = active_scope(runs, main, diagnostics)
    sources = ([] if main_deferred else [(run, None) for run in runs if run.get("status") == "completed"]) + proposals
    accepted = {}
    recipe_cache = {}
    plan_digests = {}
    with TemporaryDirectory(prefix="ffbuild-collect-recipes-") as tmp:
        scratch = Path(tmp)
        for run, pr in sources:
            try:
                batch = list(observations(run, pr, main, opened, state, scratch,
                             diagnostics=diagnostics, blocked_versions=blocked_versions,
                             recipe_cache=recipe_cache))
            except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                diagnostics.append({"run_id":run["id"], "reason":str(exc)})
                continue
            for version, identity, observation in batch:
                key = (pr["number"] if pr else None, identity)
                if version == "master" and pr is None:
                    request = observation["plan"]["request"]
                    pin = tuple(request[k] for k in ("ref","commit","sha512"))
                    if newest_master_pin is None:
                        newest_master_pin = pin
                    elif newest_master_pin != pin:
                        continue
                if observation["outcome"] == "pending":
                    continue
                if key in seen:
                    continue
                seen.add(key)
                target = (pr["number"] if pr else 0, version)
                row = observation["row"]
                source = {"run_id":int(run["id"]), "run_attempt":int(run["run_attempt"]),
                          "plan_attempt":observation["generation"], "head_sha":run["head_sha"],
                          "request":observation["plan"]["request"],
                          "plan_artifact":observation.get("plan_artifact")}
                path = destination/"plans"/str(run["id"])/str(observation["generation"])/(version+".json")
                if path not in plan_digests:
                    write(path, observation["plan"])
                    plan_digests[path] = file_sha256(path)
                source["plan"] = path.relative_to(destination).as_posix()
                source["plan_sha256"] = plan_digests[path]
                if observation["outcome"] in ("success", "reused", "published"):
                    accepted.setdefault(target, []).append({"row":row, "source":source,
                        "outcome":observation["outcome"], "job":observation.get("job"),
                        "worker_attempt":observation.get("attempt"), "record":observation.get("record")})
                    continue
                job, attempt = observation["job"], observation["attempt"]
                try:
                    entry = capture(int(run["id"]), attempt, row, job, observation["artifacts"], destination,
                                    commit=source["request"]["repository_commit"])
                except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    entry = {"phase":"unknown", "classification":"insufficient_evidence",
                             "repairable":False, "logs":[], "warnings":[str(exc)], "diagnostic":""}
                source["worker_attempt"] = attempt
                context = incidents.setdefault(target, {"yaml":version, "pr":pr,
                    "jobs":[], "repairable":False})
                context["jobs"].append(dict(entry, source=source, job_id=job["id"], row=row,
                    plan=source["plan"], conclusion=job["conclusion"], job=job))
                context["repairable"] |= entry["repairable"]
    for target, context in incidents.items():
        context["successful"] = accepted.get(target, [])
    # Do not carry plans from unrelated successful-only versions into the
    # repair artifact. Keep full source Plans only for retained contexts.
    required_paths = {entry["source"]["plan"] for context in incidents.values()
                      for entry in [*context["jobs"], *context["successful"]]}
    for path in (destination/"plans").rglob("*.json"):
        if path.relative_to(destination).as_posix() not in required_paths:
            path.unlink()
    # A long collection must not authorize a stale main/PR snapshot.
    if commit_sha(github.api(f"repos/{github.repository()}/git/ref/heads/main")["object"]["sha"]) != main:
        raise ValueError("Main moved during Collect; repeat against the current checkout")
    for context in incidents.values():
        pr = context["pr"]
        if pr is None:
            continue
        latest = github.api(f"repos/{github.repository()}/pulls/{pr['number']}")
        if (latest.get("state") != "open" or latest.get("head", {}).get("sha") != pr["head"]["sha"]
                or latest.get("base", {}).get("sha") != main
                or automatic_pr(latest, github.repository()) != automatic_pr(pr, github.repository())):
            context["repairable"] = False
            context["decision"] = "PR changed during Collect"

    result = {"schema":1, "main":main, "main_deferred":main_deferred,
              "deferred_versions":sorted(blocked_versions),
              "incidents":list(incidents.values()), "diagnostics":diagnostics}
    write(destination/"collect.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = collect(args.output)
    print(f"Collected {len(result['incidents'])} version contexts; "
          f"{sum(i['repairable'] for i in result['incidents'])} eligible for diagnosis.")


if __name__ == "__main__":
    main()

"""Correlate GitHub workflow evidence with native FFmpeg build identities."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import github
from .models import commit_sha, version_name
from .policy import classify, patch_failure_key

BUILD_WORKFLOWS = {"Build All", "Build Release", "Build Master", "Validate",
                   "Build All FFmpeg Versions", "Build FFmpeg Release", "Build FFmpeg Master"}

# Diagnostic projection of the matched native plan row, not a new trust input.
# Never copy arbitrary fields or synthesize absent stable source pins.
DIAGNOSTIC_PLAN_FIELDS = (
    "yaml", "id", "version", "source_version", "ref", "source_ref", "sha512",
    "release_date", "port", "tester_port", "triplet", "package", "features",
    "requested_features", "license", "linkage", "abi_hash", "expected_variants",
    "native_graph_sha256", "recipe_hash",
)



def _artifact_names(artifacts: list[dict]) -> set[str]:
    return {item["name"] for item in artifacts if isinstance(item.get("name"), str)
            and not item.get("expired")}


def _matching_job(job: dict, planned: list[dict]) -> dict | None:
    """Match a deliberately explicit matrix job name; never guess by triplet."""
    name = str(job.get("name", "")).split(" / ")[-1]
    matches = [row for row in planned if name == "ffbuild-" + row["id"]]
    if len(matches) > 1:
        raise ValueError("Ambiguous FFmpeg matrix job identity")
    return matches[0] if matches else None


def _sample_log(run_id: int, artifact: str) -> str:
    with tempfile.TemporaryDirectory(prefix="autoheal-log-") as temporary:
        directory = Path(temporary)
        github.download_artifact(run_id, artifact, directory)
        fragments = []
        remaining = 200_000
        # Read only bounded build evidence; never execute anything in an artifact.
        candidates = sorted((p for p in directory.rglob("*") if p.is_file()),
                            key=lambda p: (
                                not any(part.lower() in ("ffmpeg", "ffmpeg-tester")
                                        for part in p.relative_to(directory).parts[:-1]),
                                p.suffix.lower() != ".err", p.as_posix()))
        for path in candidates:
            if path.suffix.lower() not in (".log", ".err", ".txt"):
                continue
            if not path.resolve().is_relative_to(directory.resolve()):
                continue
            with path.open("rb") as inp:
                size = path.stat().st_size
                inp.seek(max(0, size - min(remaining, 50000)))
                data = inp.read(min(remaining, 50000))
            remaining -= len(data)
            fragments.append(data.decode("utf-8", errors="replace"))
            if remaining <= 0:
                break
        return "\n".join(fragments)


def _sample_sdk(run_id: int, artifact: str) -> str:
    """Read the exact consumer acceptance report, not unrelated compiler logs."""
    with tempfile.TemporaryDirectory(prefix="autoheal-sdk-") as temporary:
        directory = Path(temporary)
        github.download_artifact(run_id, artifact, directory)
        reports = []
        for name in ("installed-sdk-tests.json", "public-sdk-tests.json"):
            file = directory / name
            if not file.is_file() or file.is_symlink() or file.stat().st_size > 2_000_000:
                continue
            try:
                report = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError):
                continue
            if (isinstance(report, dict) and report.get("schema") == 1
                    and report.get("passed") is False and isinstance(report.get("error"), str)):
                reports.append(name + ": " + report["error"][-8000:])
        return "\n".join(reports)


def _signature(phase: str, classification: str, log: str, step: str) -> str:
    # Match a failed source patch by its identity, not volatile Hunk offsets.
    patch_key = patch_failure_key(log) if classification == "source_patch" else None
    if patch_key:
        return hashlib.sha256(f"{phase}\0{classification}\0{patch_key}".encode()).hexdigest()
    # Stable across equivalent variants, paths and numerical job identifiers.
    lines = [s.strip()[:250] for s in log.splitlines()
             if re.search(r"\berror\b|\bfatal\b|unresolved|undefined|failed", s, re.I)]
    diagnostic = "\n".join(lines[:12]) or step
    diagnostic = re.sub(r"\b[0-9a-f]{16,}\b", "<hex>", diagnostic, flags=re.I)
    diagnostic = re.sub(r"(?<![A-Za-z])\d{5,}(?![A-Za-z])", "<id>", diagnostic)
    return hashlib.sha256(f"{phase}\0{classification}\0{diagnostic}".encode()).hexdigest()


def _plan_from_artifact(run_id: int, attempt: int,
                        artifacts: list[dict], attempt_started: str, *, version: str | None = None) -> dict | None:
    plan_name = f"ffbuild-plan-{version_name(version)}-a{attempt}" if version else f"ffbuild-plan-a{attempt}"
    names = {plan_name}
    if version:
        names.add(f"ffbuild-plans-a{attempt}")
    plans = [a for a in artifacts if a.get("name") in names and not a.get("expired")]
    # Old attempt's plan can accidentally be mistaken for a current attempt's.
    plans = [p for p in plans if str(p.get("created_at", "")) >= attempt_started]
    if len(plans) != 1:
        return None
    with tempfile.TemporaryDirectory(prefix="autoheal-plan-") as temporary:
        directory = Path(temporary)
        from ..run_artifacts import plan_file
        artifact_name = plans[0]["name"]
        github.download_artifact(run_id, artifact_name, directory)
        file = plan_file(directory, artifact_name, version)
        if artifact_name.startswith("ffbuild-plans-") and not file.is_file():
            return None
        if not file.is_file() or file.stat().st_size > 8_000_000:
            raise ValueError("Missing or oversized ffbuild-plan.json")
        data = json.loads(file.read_text(encoding="utf-8"))
        if data.get("schema") != 3 or not isinstance(data.get("jobs"), list):
            raise ValueError("Unsupported build plan")
        for row in data["jobs"]:
            if not isinstance(row, dict):
                raise ValueError("Invalid planned FFmpeg build")
            version_name(row.get("yaml"))
            if not all(row.get(k) for k in ("id", "triplet", "package", "port")) or not (row.get("recipe_hash") or row.get("abi_hash")):
                raise ValueError("Incomplete planned recipe identity")
        if version and ((data.get("request") or {}).get("yaml") != version or
                        any(row["yaml"] != version for row in data["jobs"])):
            raise ValueError("Plan differs from requested version")
        return data


def analyze(run: dict, attempt: int, jobs: list[dict], artifacts: list[dict],
            plan: dict | None, *, logs: dict[str, str] | None = None,
            sdk_logs: dict[str, str] | None = None) -> dict:
    """Pure analysis of already-fetched evidence; logs keyed by artifact name."""
    if run.get("name") not in BUILD_WORKFLOWS:
        raise ValueError("Not an allowlisted FFmpeg build workflow")
    commit_sha(run.get("head_sha"))
    available = _artifact_names(artifacts)
    planned = plan["jobs"] if plan is not None else []
    by_yaml: dict[str, list[dict]] = defaultdict(list)
    diagnostics: list[dict] = []
    log_overrides = logs or {}
    for job in jobs:
        if job.get("conclusion") not in ("failure", "timed_out"):
            continue
        plan_row = _matching_job(job, planned)
        if plan_row is None:
            phase, reason, _ = classify(job, "")
            diagnostics.append({"job_id": job.get("id"), "job_name": job.get("name"),
                                "phase": phase if phase != "unknown" else "shared_or_unknown",
                                "classification": reason, "repairable": False,
                                "failed_steps": [s.get("name") for s in job.get("steps", [])
                                                 if s.get("conclusion") == "failure"]})
            continue
        artifact = f"build-logs-a{attempt}-{plan_row['yaml']}-{plan_row['id']}"
        log_text = log_overrides.get(artifact, "")
        phase, reason, repairable = classify(job, log_text)
        sdk_artifact = f"sdk-consumer-a{attempt}-{plan_row['id']}"
        if phase == "sdk" and sdk_artifact in available:
            log_text = (sdk_logs or {}).get(sdk_artifact, "") or log_text
        if job.get("conclusion") == "timed_out":
            phase, reason, repairable = "environment", "timeout", False
        failed_steps = [step.get("name", "") for step in job.get("steps", [])
                        if step.get("conclusion") in ("failure", "timed_out")]
        entry = {
            "job_id": job["id"], "variant_id": plan_row["id"],
            "triplet": plan_row["triplet"],
            **{key: plan_row[key] for key in ("recipe_hash", "abi_hash") if key in plan_row},
            "build_plan": {key: plan_row[key] for key in DIAGNOSTIC_PLAN_FIELDS if key in plan_row},
            "artifact": artifact if artifact in available else "",
            "failed_steps": failed_steps, "phase": phase,
            "classification": reason, "repairable": repairable and artifact in available,
            "signature": _signature(phase, reason, log_text, "; ".join(failed_steps)),
            "diagnostic": "\n".join(log_text.splitlines()[-20:])[-2000:],
        }
        if phase == "sdk":
            entry["sdk_artifact"] = sdk_artifact if sdk_artifact in available else ""
        by_yaml[plan_row["yaml"]].append(entry)
    groups = []
    for yaml_name, units in sorted(by_yaml.items()):
        # An independent runner/cache failure must not veto a real source
        # failure in another variant. Retain all failures for the reviewer;
        # only the diagnosed source failures determine repair eligibility.
        candidates = [unit for unit in units if unit["repairable"]]
        observed = candidates or units
        phases = {unit["phase"] for unit in observed}
        reasons = {unit["classification"] for unit in observed}
        signatures = {unit["signature"] for unit in observed}
        signature = hashlib.sha256(
            (yaml_name + "\0" + "\0".join(sorted(signatures))).encode()).hexdigest()
        groups.append({
            "yaml": yaml_name,
            "phase": next(iter(phases)) if len(phases) == 1 else "mixed",
            "classification": ("multiple_build_diagnostics" if candidates and len(signatures) > 1 else
                               next(iter(reasons)) if len(reasons) == 1 else "mixed"),
            "repairable": bool(candidates),
            "signature": signature,
            "jobs": units,
        })
    return {
        "schema": 1,
        "source": {"run_id": int(run["id"]), "run_attempt": attempt,
                   "head_sha": run["head_sha"], "event": run.get("event", ""),
                   "run_name": run["name"], "run_conclusion": run.get("conclusion"),
                   "head_branch": run.get("head_branch", ""),
                   "url": run.get("html_url", "")},
        "groups": groups, "diagnostics": diagnostics,
        "plan_available": plan is not None,
        "planned_variants": len(planned),
    }


def production_request(run: dict, plan: dict | None) -> dict | None:
    """Bind a main-branch production run to its exact plan and source pin."""
    from ..identity import date_suffix
    from ..release_trigger import snapshot
    event = run.get("event")
    if (run.get("head_branch") != "main" or
            (run.get("name"), event) not in {
                ("Build Release", "workflow_dispatch"),
                ("Build Master", "workflow_dispatch"),
                ("Build Master", "schedule"),
                ("Build All", "push"),
                ("Build All", "workflow_dispatch"),
                ("Build FFmpeg Release", "workflow_dispatch"),
                ("Build FFmpeg Master", "schedule"),
                ("Build All FFmpeg Versions", "push")} or not plan):
        return None
    request = plan.get("request")
    if not isinstance(request, dict) or request.get("production") is not True:
        return None
    try:
        version = version_name(request["yaml"])
        if (run.get("name") in ("Build Master", "Build FFmpeg Master") or
                (run.get("name") == "Build All FFmpeg Versions" and event == "push")) and version != "master":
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


def triage_run(run_id: int, attempt: int | None = None, *,
               version: str | None = None, plan_attempt: int | None = None) -> dict:
    # A reusable workflow runs inside the caller's run. Only the exact
    # current main production call may consume a still-active run.
    if version is not None:
        version = version_name(version)
    direct = plan_attempt is not None
    if direct and (not version or attempt is None
                   or not 1 <= plan_attempt <= attempt
                   or os.environ.get("GITHUB_RUN_ID") != str(run_id)
                   or os.environ.get("GITHUB_RUN_ATTEMPT") != str(attempt)
                   or os.environ.get("GITHUB_REF") != "refs/heads/main"
                   or os.environ.get("GITHUB_WORKFLOW") not in ("Build All", "Build Release", "Build Master")):
        raise ValueError("Invalid version-local Auto-Heal caller")
    run, attempt, jobs, artifacts = (github.run_data(run_id, attempt, allow_active=True)
                                     if direct else github.run_data(run_id, attempt))
    repo = github.repository()
    pr = github.pr_for_run(run) if run.get("event") == "pull_request" else None
    if not version and pr:
        from ..release_trigger import automatic_pr
        try:
            target = automatic_pr(pr, repo)
            if target:
                version = target[0]
        except ValueError:
            pass  # existing PR authorization below reports the failure
    modern = run.get("name") in ("Build All", "Build Release", "Build Master", "Validate")
    if modern and run.get("event") != "pull_request" and not version:
        raise ValueError("An explicit build version is required")
    artifact_version = version if modern else None
    if direct and (not modern or run.get("head_branch") != "main" or
                   run.get("head_sha") != os.environ.get("GITHUB_SHA")):
        raise ValueError("Direct repair source differs from current production run")
    current = github.api(f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}")
    started = current.get("run_started_at")
    if not isinstance(started, str) or not started:
        raise ValueError("Cannot establish run attempt artifact provenance")
    attempt_history = None
    plan = None
    if modern and artifact_version:
        from ..run_artifacts import plan_artifact, effective_workers
        selected = plan_artifact(run_id, attempt, artifacts, expected=plan_attempt, version=version)
        if selected:
            generation, producer_artifact, attempt_history = selected
            plan = _plan_from_artifact(run_id, generation, artifacts, producer_artifact["created_at"], version=version)
            if not plan or not retry_plan_bound_to_run(plan.get("request") or {}, run, generation):
                raise ValueError("Version plan differs from caller source")
            if producer_artifact["name"].startswith("ffbuild-plans-"):
                # All version plans share one producer. Exact matrix IDs
                # select this version's jobs without another version scan.
                jobs = [job for n, _, history_jobs in attempt_history if n == attempt
                        for job in history_jobs if _matching_job(job, plan["jobs"])]
                version_history = attempt_history
            else:
                producer = next(j for n, _, history_jobs in attempt_history if n == generation
                                for j in history_jobs if j.get("name", "").split(" / ")[-1] == f"plan-{version}")
                prefix = producer["name"].removesuffix(f"plan-{version}")
                if run.get("name") == "Build All" and not prefix:
                    raise ValueError("Missing version-local reusable workflow prefix")
                jobs = [job for n, _, history_jobs in attempt_history if n == attempt
                        for job in history_jobs if job.get("name", "").startswith(prefix)]
                version_history = [(n, info, [job for job in history_jobs
                                               if job.get("name", "").startswith(prefix)])
                                   for n, info, history_jobs in attempt_history]
            if direct:
                effective = effective_workers(version_history, generation, plan["jobs"])
                if len(effective) != len(plan["jobs"]) or any(
                        job.get("status") != "completed" for _, job in effective.values()):
                    raise ValueError("Version build workers have not completed")
        elif direct:
            raise ValueError("No successful plan for this version and generation")
        else:
            jobs = []  # no sibling evidence when the requested plan is absent
    elif not modern:
        # Legacy completed runs used one unprefixed plan per run.
        plan = _plan_from_artifact(run_id, attempt, artifacts, started)
        if plan is None and attempt > 1 and run.get("event") in ("workflow_dispatch", "schedule", "push", "pull_request"):
            from ..run_artifacts import plan_artifact
            selected = plan_artifact(run_id, attempt, artifacts)
            if selected and selected[0] < attempt:
                generation, _, attempt_history = selected
                start = next(info["run_started_at"] for n, info, _ in attempt_history if n == generation)
                prior = _plan_from_artifact(run_id, generation, artifacts, start)
                request = (prior or {}).get("request") or {}
                if retry_plan_bound_to_run(request, run, generation):
                    plan = prior
        if version and plan is not None:
            if any(row.get("yaml") != version for row in plan["jobs"]):
                raise ValueError("Cross-version plan rejected")
            jobs = [job for job in jobs if _matching_job(job, plan["jobs"]) is not None]
    samples: dict[str, str] = {}
    sdk_samples: dict[str, str] = {}
    if plan is not None:
        available = _artifact_names(artifacts)
        for job in jobs:
            if job.get("conclusion") not in ("failure", "timed_out"):
                continue
            matched = _matching_job(job, plan["jobs"])
            if not matched:
                continue
            artifact = f"build-logs-a{attempt}-{matched['yaml']}-{matched['id']}"
            if classify(job, "")[0] == "sdk":
                sdk_artifact = f"sdk-consumer-a{attempt}-{matched['id']}"
                if sdk_artifact in available and sdk_artifact not in sdk_samples:
                    try:
                        sdk_samples[sdk_artifact] = _sample_sdk(run_id, sdk_artifact)
                    except (OSError, RuntimeError) as exc:
                        print(f"Warning: consumer diagnostic unavailable: {sdk_artifact}: {exc}", flush=True)
            if artifact in available and artifact not in samples:
                try:
                    samples[artifact] = _sample_log(run_id, artifact)
                except (OSError, RuntimeError) as exc:
                    print(f"Warning: build diagnostic unavailable: {artifact}: {exc}", flush=True)
    result = analyze(run, attempt, jobs, artifacts, plan, logs=samples, sdk_logs=sdk_samples)
    result["pr"] = ({"number": pr["number"], "head": pr["head"]["ref"],
                     "head_sha": pr["head"]["sha"], "author": pr["user"]["login"]}
                    if pr else None)
    from ..release_trigger import automatic_pr
    selected = None
    if pr:
        try:
            selected = automatic_pr(pr, repo)
        except ValueError as exc:
            result["invalid_version_pr"] = str(exc)
    request = production_request(run, plan) if not pr else None
    trusted = bool(selected) if pr else bool(request)
    if request:
        result["source"]["request"] = request
        for group in result["groups"]:
            if group["yaml"] != request["yaml"]:
                group["repairable"] = False
    if pr and pr["head"]["sha"].lower() != run["head_sha"].lower():
        trusted = False
        result["stale_pr_head"] = True
    if pr and trusted:
        # PR history is not a repair authorization protocol. Only count actual
        # repair commits for the retry budget; ordinary main merges are neutral.
        from .pr_state import repair_count
        rounds = repair_count(pr) if run.get("conclusion") == "failure" and result["groups"] else 0
        for group in result["groups"]:
            if group["yaml"] != selected[0] or rounds >= 2:
                group["repairable"] = False
                group["decision"] = "not bot target or repair round limit reached"
            else:
                group["branch"] = pr["head"]["ref"]
        result["repair_rounds"] = rounds
    if not pr and run.get("event") == "pull_request":
        trusted = False
    if not pr and not request:
        trusted = False
    # Keep the successful PR's build provenance too; the merge gate must
    # compare the exact tested tree with the current merge candidate.
    if pr and trusted and plan is not None and isinstance(plan.get("request"), dict):
        result["source"]["request"] = plan["request"]
    # Successful PRs may merge only after the complete target matrix ran.
    from ..release_trigger import complete_pr_build
    verification_jobs = jobs
    if pr and selected and trusted and plan is not None and attempt > 1:
        generation = (plan.get("request") or {}).get("plan_attempt")
        if type(generation) is int and 1 <= generation < attempt:
            from ..run_artifacts import attempts, effective_workers
            if attempt_history is None:
                attempt_history = list(attempts(run_id, attempt, generation))
            verification_jobs = [job for _, job in effective_workers(attempt_history, generation, plan["jobs"]).values()]
    result["verified_version_ci"] = bool(pr and selected and trusted and
        plan is not None and complete_pr_build(selected[0], plan["jobs"], verification_jobs) and
        run.get("conclusion") == "success" and attempt == int(run["run_attempt"]))
    result["automatic_version_pr"] = bool(pr and selected)
    if modern and not pr and run.get("event") != "pull_request":
        failed_worker = bool(plan) and any(job.get("conclusion") == "failure" and _matching_job(job, plan["jobs"])
                            for job in jobs)
        trusted = trusted and failed_worker
        result["source"]["build_conclusion"] = "failure" if failed_worker else "unknown"
    elif run.get("conclusion") != "failure":
        trusted = False
    if attempt != int(run["run_attempt"]):
        trusted = False  # never repair stale attempts
    result["trusted_repair_source"] = trusted
    if not trusted:
        for group in result["groups"]:
            group["repairable"] = False
    if trusted and not pr:
        from .pr_state import open_repairs, repair_branch
        for group in result["groups"]:
            if not group["repairable"]:
                continue
            if open_repairs(group["yaml"]):
                group["repairable"] = False
                group["decision"] = "version already has an open automatic PR"
            else:
                group["branch"] = repair_branch(group["yaml"], run_id, attempt)
    eligible = [group for group in result["groups"] if group["repairable"]]
    if len(eligible) > 1:
        raise ValueError("Expected one repair target per authorized source run")
    result["repair_target"] = eligible[0]["yaml"] if eligible else ""
    return result


def write_json(destination: Path, value: dict) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")

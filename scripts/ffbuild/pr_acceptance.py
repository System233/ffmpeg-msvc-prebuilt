"""Verify a complete automatic PR matrix without downloading distribution ZIPs."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .acceptance import target_identity
from .autoheal import github
from .autoheal.models import commit_sha, version_name
from .planner import require_coverage
from .publication import _check_reuse
from .run_artifacts import effective_workers, plan_artifact, plan_file, select_artifacts, worker_evidence
from .state import PublishedState
from .targets import load_targets, require_complete_targets
from .worker_reuse import trusted_pr_run, pr_plan_commit, verify_reuse


def verify_matrix(plan: dict, path: Path, *, version: str, run_id: int,
                  generation: int, commit: str, pr_number: int,
                  history: list, artifacts: list[dict], state: PublishedState) -> None:
    if plan.get("schema") != 3 or plan.get("blocked") or "required" not in plan:
        raise ValueError("Missing complete PR acceptance matrix")
    require_coverage(plan)
    require_complete_targets(plan["required"], version=version, targets=load_targets())
    identities = {target_identity(row) for row in plan["required"]}
    if len(identities) != len(plan["required"]):
        raise ValueError("Duplicate PR acceptance identity")
    names = select_artifacts(plan["jobs"], history, generation, artifacts)
    workers = effective_workers(history, generation, plan["jobs"])
    for row in plan["jobs"]:
        attempt, job = workers[row["id"]]
        distribution, = [a for a in artifacts if a.get("name") == names[row["id"]] and not a.get("expired")]
        worker_evidence(run_id, row, plan_file_path=path, plan_attempt=generation,
                        attempt=attempt, repository_commit=commit, job=job,
                        distribution=distribution, artifacts=artifacts)
    for entry in plan["reuse"]:
        row = entry["job"]
        if "worker" in entry:
            if set(entry) != {"job", "worker"}:
                raise ValueError("Ambiguous reusable worker record")
            continue
        if set(entry) != {"job", "record"}:
            raise ValueError("Unknown acceptance evidence")
        record = entry["record"]
        _check_reuse(row, record)
        current = state.find_recipe(row["version"], row["triplet"], row["recipe_hash"],
                                    channel="master" if version == "master" else "release",
                                    source_commit=row.get("source_ref") or None,
                                    validation_hash=row["validation_hash"], source_pin=row.get("source_pin"))
        if current != record:
            raise ValueError("Published acceptance changed since planning; replan")
    verify_reuse(plan["reuse"], pr_number=pr_number)


def verify(*, environ=None, state=None) -> None:
    env = os.environ if environ is None else environ
    run_id, attempt = int(env["GITHUB_RUN_ID"]), int(env["GITHUB_RUN_ATTEMPT"])
    payload = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pr_number = int(payload["pull_request"]["number"])
    run, actual, _, artifacts = github.run_data(run_id, attempt, allow_active=True)
    if actual != int(run["run_attempt"]):
        raise ValueError("PR acceptance attempt is stale")
    authority = trusted_pr_run(run, pr_number=pr_number, allow_active=True)
    if not authority:
        raise ValueError("Unauthorized PR acceptance source")
    pr, authorized = authority
    if pr["state"] != "open" or pr["head"]["sha"] != run["head_sha"]:
        raise ValueError("PR moved or closed before acceptance")
    selected = plan_artifact(run_id, attempt, artifacts)
    if not selected:
        raise ValueError("No successful PR plan")
    generation, artifact, history = selected
    with TemporaryDirectory(prefix="ffbuild-pr-acceptance-") as temp:
        folder = Path(temp)
        github.download_artifact(run_id, artifact["name"], folder)
        versions = {p.parent.name for p in (folder/"versions").glob("*/ffbuild-plan.json")}
        if versions != set(authorized):
            raise ValueError("PR Plan does not cover the exact authorized version set")
        catalog = state or PublishedState(directory=Path("data"))
        for version in sorted(authorized):
            path = plan_file(folder, version)
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 8_000_000:
                raise ValueError("Missing or oversized PR Plan")
            plan = json.loads(path.read_text(encoding="utf-8"))
            request = plan["request"]
            if request.get("yaml") != version:
                raise ValueError("PR Plan version differs from its authorized target")
            commit = pr_plan_commit(run, authority, request)
            if (commit != commit_sha(env["GITHUB_SHA"])
                    or request["pr_base"] != pr["base"]["sha"]
                    or request["plan_attempt"] != generation):
                raise ValueError("PR Plan differs from current merge checkout")
            verify_matrix(plan,path,version=version,run_id=run_id,generation=generation,
                          commit=commit,pr_number=pr_number,history=history,
                          artifacts=artifacts,state=catalog)
    print("Verified the complete independent acceptance matrix for: "+", ".join(sorted(authorized)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    verify()


if __name__ == "__main__":
    main()

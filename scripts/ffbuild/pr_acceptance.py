"""Verify a complete automatic PR matrix without downloading distribution ZIPs."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .acceptance import target_identity
from . import github
from .identity import commit_sha
from .planner import require_coverage, plan_file, plan_files, read_version_plan, scheduled_rows, reuse_rows
from .run_artifacts import plan_artifact, verify_workers
from .state import PublishedState, check_reuse
from .targets import load_targets, require_complete_targets
from .worker_reuse import trusted_pr_run, pr_plan_commit, verify_reuse


def derive_required(version: str, plan: Mapping[str, Any], *, pr: dict, source: Path, output: Path) -> list[dict]:
    """Regenerate expected identities from inert PR blobs using trusted base code."""
    from .recipe import VersionRecipe
    from .release_trigger import master_pr_pin
    request = plan["request"]
    pin = master_pr_pin(pr) if version == "master" else None
    if pin and any(request.get(k) != pin[k] for k in pin):
        raise ValueError("PR Plan differs from independently approved Master pin")
    recipe = VersionRecipe(version, output, source_root=source)
    rows, _ = recipe.materialize(targets=load_targets(), date=request["date"], snapshot=pin)
    return rows


def verify_matrix(plan: Mapping[str, Any], path: Path, *, version: str, run_id: int,
                  generation: int, commit: str, pr_number: int,
                  history: list, artifacts: list[dict], state: PublishedState, expected_rows: list[dict]) -> None:
    if plan.get("schema") != 3 or plan.get("blocked") or "required" not in plan:
        raise ValueError("Missing complete PR acceptance matrix")
    require_coverage(plan)
    require_complete_targets(plan["required"], version=version, targets=load_targets())
    if {r["id"]:r for r in plan["required"]} != {r["id"]:r for r in expected_rows}:
        raise ValueError("PR Plan differs from independently derived target recipes")
    identities = {target_identity(row) for row in plan["required"]}
    if len(identities) != len(plan["required"]):
        raise ValueError("Duplicate PR acceptance identity")
    verify_workers(scheduled_rows(plan),history,generation,artifacts,run_id=run_id,
                   plan_file_path=path,repository_commit=commit)
    for entry in reuse_rows(plan):
        row = entry["job"]
        if "worker" in entry:
            continue
        record = entry["record"]
        check_reuse(row, record)
        current = state.find_build(row)
        if current != record:
            raise ValueError("Published acceptance changed since planning; replan")
    verify_reuse(reuse_rows(plan), pr_number=pr_number)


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
        scratch = Path(temp)
        folder = scratch / "artifact"
        source = scratch / "source"
        github.download_artifact(run_id, artifact["name"], folder)
        versions = {p.parent.name for p in plan_files(folder)}
        if versions != set(authorized):
            raise ValueError("PR Plan does not cover the exact authorized version set")
        catalog = state or PublishedState(directory=Path("data"))
        # Separate the verifier's scratch tree from the downloaded artifact.
        for version in sorted(authorized):
            path = plan_file(folder, version)
            plan = read_version_plan(folder, version, generation)
            request = plan["request"]
            commit = pr_plan_commit(run, authority, request)
            if (commit != commit_sha(env["GITHUB_SHA"])
                    or request["pr_base"] != pr["base"]["sha"]
                    or request["plan_attempt"] != generation):
                raise ValueError("PR Plan differs from current merge checkout")
            from .autoheal.scope import _tree
            # The verifier uses only declaration/patch data, never candidate scripts.
            if not source.exists():
                _tree(Path.cwd(),commit,source)
            expected = derive_required(version,plan,pr=pr,source=source,
                                       output=scratch/"derived"/version)
            verify_matrix(plan,path,version=version,run_id=run_id,generation=generation,
                          commit=commit,pr_number=pr_number,history=history,
                          artifacts=artifacts,state=catalog,expected_rows=expected)
    print("Verified the complete independent acceptance matrix for: "+", ".join(sorted(authorized)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    verify()


if __name__ == "__main__":
    main()

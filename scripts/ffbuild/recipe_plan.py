"""One portable plan for every build entry point. No native ABI or toolchain probes."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, cast

from .identity import utc_release_date
from .catalog import write_json
from . import github
from .recipe import VersionRecipe, overlay_identity
from .targets import ci_setting, select_targets
from .versions import ROOT
from .port import ffmpeg_port_name
from .state import PublishedState
from .planner import PlanRequest, VersionPlan, plan_builds, plan_file, scheduled_rows
from .deps import global_dependency_plan

PLAN_DIR = Path("build-plan")


def make_version_plan(name: str, *, request: dict, targets, state, force: bool,
                      destination: Path, overlays: str, automatic: bool = False,
                      master_resolver=None, promotion_resolver=None) -> tuple[VersionPlan, Path]:
    """Generate each selected version once and decide whether it has work."""
    from .master import master_metadata
    from .master import snapshot
    master_resolver = master_resolver or master_metadata
    pin = {key: request.get(key, "") for key in ("ref", "commit", "sha512")}
    date = request["date"]
    recipe = VersionRecipe(name, destination, overlays=overlays)
    if name == "master":
        if automatic and not force:
            normalized_rows, _ = recipe.materialize(targets=targets, date=date)
            if state.master_recipes_match({
                    (r["triplet"], r["linkage"], r["license"]): r["recipe_hash"] for r in normalized_rows}):
                return {"schema": 3, "jobs": [], "required": [], "reuse": [], "blocked": [],
                        "publication_required": False, "request": cast(PlanRequest,dict(request, **pin))}, recipe.port
        if not all(pin.values()) and automatic and promotion_resolver is not None:
            promoted = promotion_resolver(request["repository_commit"])
            if promoted is not None:
                pin = snapshot(promoted)
        pin = snapshot(pin) if all(pin.values()) else snapshot(master_resolver())
    rows, port = recipe.materialize(targets=targets, date=date,
                                    snapshot=pin if name == "master" else None)
    result = plan_builds({"schema": 3, "jobs": rows, "blocked": []}, state=state, force=force,
                         validation=bool(request.get("pr_head")))
    return {**result,"request":cast(PlanRequest,dict(request, **pin))}, port


def workflow_plan(environ=None, payload=None, *, destination: Path = PLAN_DIR) -> dict:
    """Shared Ubuntu planning for maintenance, explicit release, and bot PR."""
    from .github import automatic_pr
    from .release_trigger import build_gate, maintained_targets, prior_source_pins, version_parallel
    env = dict(os.environ if environ is None else environ)
    if payload is None:
        payload = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    caller = github.workflow_path(env)
    pr_validation = caller == github.VALIDATE_WORKFLOW and env.get("GITHUB_EVENT_NAME") == "pull_request"
    all_versions = caller == github.ALL_WORKFLOW
    production_caller = github.production_context(env,caller=caller)
    production = production_caller and env.get("VALIDATION_ONLY")!="true"
    automatic = github.automatic_commit(env,caller=caller)
    if pr_validation:
        if any(env.get(k) for k in ("TARGET_ARCH","TARGET_LICENSE")):
            raise ValueError("PR acceptance cannot filter native targets")
        authorized = automatic_pr(payload["pull_request"],env["GITHUB_REPOSITORY"])
        if not authorized:
            raise ValueError("Unauthorized PR build scope")
        selected = sorted(authorized)
    elif all_versions:
        if any(env.get(k) for k in ("TARGET_VERSION","TARGET_ARCH","TARGET_LICENSE")) or any(
                env.get(k)=="true" for k in ("REQUESTED_FORCE","SKIP_RELEASE")):
            raise ValueError("Maintenance requires the complete configured matrix")
        validation = env.get("VALIDATION_ONLY")=="true"
        skip = env.get("SKIP_PUBLISH")=="true"
        if (production_caller and (validation or skip)) or (not production_caller and not (validation and skip)):
            raise ValueError("Maintenance publication mode differs from caller")
        version_parallel(payload,env,0)
        selected = maintained_targets(payload,env)
    else:
        if caller not in (github.RELEASE_WORKFLOW,github.MASTER_WORKFLOW) or not env.get("TARGET_VERSION"):
            raise ValueError("Explicit native build requires an authorized version")
        selected = [env["TARGET_VERSION"]]
    state = PublishedState(directory=Path("data"))
    overlays = overlay_identity()
    targets = select_targets(arch=env.get("TARGET_ARCH", ""), license_=env.get("TARGET_LICENSE", ""))
    force = env.get("REQUESTED_FORCE") == "true" or (
        env.get("VALIDATION_ONLY") == "true" and not pr_validation)
    result = []
    pending: list[tuple[str,VersionPlan]] = []
    ports = {}
    attempt = int(env["GITHUB_RUN_ATTEMPT"])
    prior = prior_source_pins(env) if all_versions and production and selected else {}
    promotion_resolver = None
    if production and env.get("GITHUB_ACTIONS") == "true":
        from .autoheal.promotion import merged_pin
        promotion_resolver = lambda commit: merged_pin(commit,root=ROOT,state=state)
    for name in selected:
        if all_versions:
            gate = prior.get(name) or {"version": name, "date": utc_release_date(),
                                      "production": str(production).lower(), "ref": "", "commit": "", "sha512": ""}
        else:
            gate = build_gate(payload, dict(env, TARGET_VERSION=name))
        if not gate["version"]:
            continue
        request = dict(yaml=name, date=gate["date"], repository_commit=env["GITHUB_SHA"],
                       pr_head=env.get("PR_HEAD", ""), pr_base=env.get("PR_BASE", ""),
                       production=gate["production"] == "true", plan_attempt=attempt,
                       vcpkg_tag=ci_setting("VCPKG_TAG"), **{k: gate[k] for k in ("ref", "commit", "sha512")})
        plan, port = make_version_plan(name, request=request, targets=targets, state=state, force=force,
                                       destination=destination, overlays=overlays,
                                       automatic=bool(automatic),promotion_resolver=promotion_resolver)
        ports[name] = port
        if not pr_validation and not plan["jobs"] and not plan["publication_required"]:
            print(f"{name}: published recipe unchanged", flush=True)
            continue
        pending.append((name, plan))
    if (production or pr_validation) and (not force or attempt > 1) and env.get("GITHUB_ACTIONS") == "true" and pending:
        from .worker_reuse import discover, apply_reuse
        options: dict[str,Any] = {"current_run":int(env["GITHUB_RUN_ID"])}
        if attempt > 1:
            options["current_attempt"] = attempt
        if force:
            options["same_run_only"] = True
        if pr_validation:
            options["pr_number"] = int(payload["pull_request"]["number"])
        evidence = discover([row for _, plan in pending for row in scheduled_rows(plan)], **options)
        for _, plan in pending:
            apply_reuse(plan, evidence)
    dependencies: dict[str,Any] = {"seeds": [], "download_key": "", "download_prefix": ""}
    triplets = {row["triplet"] for _, plan in pending for row in scheduled_rows(plan)}
    if triplets:
        dependencies = global_dependency_plan(ports, destination/"dependencies", overlays=overlays)
        write_json(destination / "dependencies" / "seed.json", dependencies)
        dependencies["seeds"] = [s for s in dependencies["seeds"] if s["triplet"] in triplets]
    for name, plan in pending:
        write_json(plan_file(destination, name), plan)
        jobs = [{"id":identifier} for identifier in plan["jobs"]]
        result.append({"version": name, "jobs": jobs, "has_jobs": bool(jobs), "publication_required": plan["publication_required"],
                       "production": plan["request"]["production"], "date": plan["request"]["date"]})
    # No unused generated history is uploaded. Dependency Port is self-contained.
    for sub in ("normalized",):
        path = destination / sub
        if path.exists():
            shutil.rmtree(path)
    for name, port in ports.items():
        path = destination / "ports" / ffmpeg_port_name(name)
        if path.exists() and not any(n == name and p["jobs"] for n,p in pending):
            shutil.rmtree(path)
    parallel = version_parallel(payload,env,len(result)) if all_versions else max(1,len(result))
    return {"matrix": result, "seeds": dependencies["seeds"], "download_key": dependencies["download_key"],
            "download_prefix": dependencies["download_prefix"], "parallel": int(parallel),
            "attempt": str(attempt)}


def main() -> None:
    result = workflow_plan()
    github.write_outputs(result)
    print(f"Planned {len(result['matrix'])} versions, {sum(len(v['jobs']) for v in result['matrix'])} builds.", flush=True)


if __name__ == "__main__":
    main()

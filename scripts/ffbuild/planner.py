"""Construct and validate build plans against the published catalog."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import json
import os
import shutil
from typing import TypedDict, TYPE_CHECKING, cast
from pathlib import Path

from .identity import date_suffix, public_version, build_key, version_name, commit_sha, utc_release_date
from .state import PublishedState
from .targets import BuildTarget, require_recipe_target, ci_setting, select_targets
from .catalog import write_json
from . import github
from .recipe import VersionRecipe
from .generation import generated_tree
from .versions import ROOT
from .deps import SEED_FILENAME, global_dependency_plan

PLAN_SCHEMA = 3
PLAN_DIR = Path("build-plan")
PLAN_FILENAME = "ffbuild-plan.json"

if TYPE_CHECKING:
    from .acceptance import WorkerEvidence



def plan_builds(scan: dict, *, state: PublishedState | None = None,
                force: bool = False, validation: bool = False) -> BuildPlan:
    """Select only current source-pinned recipe identities."""
    if set(scan) != {"schema","jobs"} or scan["schema"] != PLAN_SCHEMA or not isinstance(scan["jobs"],list):
        raise ValueError("Expected build identity records")
    target_table({"required":scan["jobs"]})
    state = state if state is not None else PublishedState()
    jobs = []
    reused = []
    requested: dict[str, list[BuildTarget]] = {}
    for record in scan["jobs"]:
        if record.get("yaml") == "master" and (record.get("source_pin", {}).get("ref") == "0" * 40 or record.get("source_pin", {}).get("sha512") == "0" * 128):
            raise ValueError("Recipe-only Master cannot be used as a build plan; use the Master build workflow")
        require_recipe_target(record)
        group = public_version(record)
        requested.setdefault(group, []).append(record)
        existing = None if force else state.find_build(record)
        if force or not existing:
            jobs.append(record)
        else:
            reused.append((record, existing))
    if len({row["release_date"] for row in scan["jobs"]}) > 1:
        raise ValueError("One release plan must use one UTC date")
    changed_groups = {public_version(job) for job in jobs}
    def matrix_identity(rows):
        if any(not row.get("recipe_hash") or not row.get("source_pin") for row in rows):
            return None
        return {build_key(row) for row in rows}
    if not force:
        for group, wanted in requested.items():
            if group in changed_groups:
                continue
            latest = state.latest_release(wanted[0])
            if not latest or matrix_identity(wanted) != matrix_identity(latest.get("variants", [])):
                changed_groups.add(group)
    selected_reuse: list[PublishedReuse | WorkerReuse] = [{"id":row["id"],"record":existing} for row,existing in reused
                      if validation or public_version(row) in changed_groups]
    required = [row for group, wanted in requested.items() if validation or group in changed_groups for row in wanted]
    result: BuildPlan = {"schema": PLAN_SCHEMA, "jobs": [row["id"] for row in jobs], "required": required,
            "publication_required": bool(changed_groups),
            "reuse": selected_reuse}
    require_coverage(result)
    return result


def target_table(plan: Mapping[str, Any]) -> dict[str, BuildTarget]:
    """Index the single authoritative target collection."""
    if not isinstance(plan,dict) or not isinstance(plan.get("required"),list):
        raise ValueError("Missing complete acceptance matrix")
    table: dict[str,BuildTarget] = {}
    for row in plan["required"]:
        if not isinstance(row,dict) or not isinstance(row.get("id"),str) or not row["id"]:
            raise ValueError("Missing required variant identity")
        if row["id"] in table:
            raise ValueError("Duplicate required variant")
        table[row["id"]] = cast(BuildTarget,row)
    return table


def require_coverage(plan: Mapping[str, Any]) -> dict[str, BuildTarget]:
    """Scheduled IDs and reused IDs partition the exact target collection."""
    table = target_table(plan)
    if any(not isinstance(plan.get(k),list) for k in ("jobs","reuse")):
        raise ValueError("Missing complete acceptance matrix")
    ids = list(plan["jobs"])
    for entry in plan["reuse"]:
        if (not isinstance(entry,dict) or set(entry) not in
                ({"id","record"},{"id","worker"})
                or not isinstance(entry.get("worker",entry.get("record")),dict)):
            raise ValueError("Invalid acceptance reuse entry")
        ids.append(entry["id"])
    if any(not isinstance(i,str) or not i for i in ids):
        raise ValueError("Invalid acceptance target reference")
    if len(ids) != len(set(ids)) or set(ids) != set(table):
        raise ValueError("Incomplete or inconsistent acceptance matrix")
    return table


def resolve_plan(plan: Mapping[str, Any]) -> tuple[list[BuildTarget], list[dict]]:
    """Resolve scheduled targets and reuse evidence from a single index."""
    table = require_coverage(plan)
    return ([table[identifier] for identifier in plan["jobs"]],
            [{"job":table[entry["id"]],**{k:v for k,v in entry.items() if k!="id"}}
             for entry in plan["reuse"]])


def planned_row(plan: Mapping[str, Any], identifier: str) -> BuildTarget:
    table = require_coverage(plan)
    if identifier not in plan["jobs"]:
        raise ValueError("Missing or ambiguous planned worker")
    return table[identifier]


class _PlanRequest(TypedDict):
    yaml: str
    date: str
    repository_commit: str
    plan_attempt: int
    production: bool
    ref: str
    commit: str
    sha512: str
    vcpkg_tag: str


class PlanRequest(_PlanRequest, total=False):
    pr_head: str
    pr_base: str


class PublishedReuse(TypedDict):
    id: str
    record: dict


class WorkerReuse(TypedDict):
    id: str
    worker: WorkerEvidence


class BuildPlan(TypedDict):
    schema: int
    jobs: list[str]
    required: list[BuildTarget]
    reuse: list[PublishedReuse | WorkerReuse]
    publication_required: bool


class VersionPlan(BuildPlan):
    request: PlanRequest


def plan_file(directory: Path, version: str) -> Path:
    return directory / "versions" / version_name(version) / PLAN_FILENAME


def plan_files(directory: Path) -> list[Path]:
    """Enumerate only the version plan namespace."""
    return sorted((directory / "versions").glob("*/" + PLAN_FILENAME))


def require_request_targets(request: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> None:
    version = version_name(request["yaml"])
    date_suffix(request["date"])
    if any(row["yaml"] != version or row["release_date"] != request["date"] for row in rows):
        raise ValueError("Plan target differs from requested version or date")
    if version == "master" and rows:
        from .master import snapshot
        from .identity import resolve_source_pin
        pin = snapshot({k:request[k] for k in ("ref","commit","sha512")})
        describe = pin["ref"].removeprefix("n")
        expected = resolve_source_pin({},describe,snapshot=pin)
        if any(row["version"] != describe or row["source_pin"] != expected for row in rows):
            raise ValueError("Plan target differs from requested Master source")
    if rows and any(row["source_pin"] != rows[0]["source_pin"] for row in rows):
        raise ValueError("Plan targets use different upstream source pins")


def read_version_plan(directory: Path, version: str, generation: int) -> VersionPlan:
    """Validate the common wire contract before caller-specific authority checks."""
    file = plan_file(directory, version)
    if (not file.is_file() or file.is_symlink() or file.parent.is_symlink()
            or (directory / "versions").is_symlink()
            or not file.resolve().is_relative_to(directory.resolve())
            or file.stat().st_size > 8_000_000):
        raise ValueError("Missing, unsafe or oversized build Plan")
    return validate_version_plan(json.loads(file.read_text(encoding="utf-8-sig")),version,generation)


def validate_version_plan(plan: object, version: object, generation: object) -> VersionPlan:
    """Validate the wire contract independently of its storage location."""
    if not isinstance(version,str):
        raise ValueError("Invalid Plan version")
    version_name(version)
    if type(generation) is not int or generation < 1:
        raise ValueError("Invalid Plan generation")
    if not isinstance(plan,dict) or plan.get("schema") != PLAN_SCHEMA:
        raise ValueError("Missing complete version Plan")
    if "release_date" in plan:
        raise ValueError("Redundant Plan date")
    if (set(plan) != VersionPlan.__required_keys__
            or type(plan["publication_required"]) is not bool):
        raise ValueError("Invalid version Plan fields")
    request = plan["request"]
    if (not isinstance(request,dict) or request.get("yaml") != version
            or type(request.get("plan_attempt")) is not int
            or request["plan_attempt"] != generation or generation < 1):
        raise ValueError("Plan differs from its version or generation")
    if (not PlanRequest.__required_keys__ <= request.keys()
            or request.keys() - (PlanRequest.__required_keys__ | PlanRequest.__optional_keys__)
            or type(request["production"]) is not bool):
        raise ValueError("Invalid Plan request fields")
    commit_sha(request["repository_commit"])
    if not request["vcpkg_tag"]:
        raise ValueError("Missing planned vcpkg version")
    for field in ("ref","commit","sha512","pr_head","pr_base","vcpkg_tag"):
        if field in request and not isinstance(request[field],str):
            raise ValueError("Invalid Plan request field: " + field)
    for field in ("pr_head","pr_base"):
        if request.get(field):
            commit_sha(request[field])
    if version != "master" and any(request[k] for k in ("ref","commit","sha512")):
        raise ValueError("Unexpected source snapshot for tagged release")
    require_coverage(plan)
    for row in plan["required"]:
        require_recipe_target(row)
    require_request_targets(request,plan["required"])
    return cast(VersionPlan,plan)


def make_version_plan(name: str, *, request: dict, targets, state, force: bool,
                      destination: Path, automatic: bool = False,
                      master_resolver=None, promotion_resolver=None) -> tuple[VersionPlan, Path]:
    """Generate each selected version once and decide whether it has work."""
    from .master import master_metadata, snapshot
    request = {"vcpkg_tag":ci_setting("VCPKG_TAG"),**request}
    master_resolver = master_resolver or master_metadata
    pin = {key: request.get(key, "") for key in ("ref", "commit", "sha512")}
    date = request["date"]
    recipe = VersionRecipe(name, destination / 'ports')
    if name == "master":
        if automatic and not force:
            normalized_rows, port = recipe.materialize(targets=targets, date=date)
            if state.master_recipes_match({
                    (r["triplet"], r["linkage"], r["license"]): r["recipe_hash"] for r in normalized_rows}):
                return {"schema": PLAN_SCHEMA, "jobs": [], "required": [], "reuse": [],
                        "publication_required": False, "request": cast(PlanRequest,dict(request, **pin))}, port
        if not all(pin.values()) and automatic and promotion_resolver is not None:
            promoted = promotion_resolver(request["repository_commit"])
            if promoted is not None:
                pin = snapshot(promoted)
        pin = snapshot(pin) if all(pin.values()) else snapshot(master_resolver())
    rows, port = recipe.materialize(targets=targets, date=date,
                                    snapshot=pin if name == "master" else None)
    result = plan_builds({"schema": PLAN_SCHEMA, "jobs": rows}, state=state, force=force,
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
        if any(env.get(k) for k in ("TARGET_VERSION","TARGET_ARCH","TARGET_LICENSE")) or env.get("REQUESTED_FORCE")=="true":
            raise ValueError("Maintenance requires the complete configured matrix")
        validation = env.get("VALIDATION_ONLY")=="true"
        if validation == production_caller:
            raise ValueError("Maintenance publication mode differs from caller")
        version_parallel(payload,env,0)
        selected = maintained_targets(payload,env)
    else:
        if caller not in (github.RELEASE_WORKFLOW,github.MASTER_WORKFLOW) or not env.get("TARGET_VERSION"):
            raise ValueError("Explicit native build requires an authorized version")
        selected = [env["TARGET_VERSION"]]
    with generated_tree(destination, ("versions","ports","dependencies")) as destination:
        state = PublishedState(directory=Path("data"))
        targets = select_targets(arch=env.get("TARGET_ARCH", ""), license_=env.get("TARGET_LICENSE", ""))
        force = env.get("REQUESTED_FORCE") == "true" or (
            env.get("VALIDATION_ONLY") == "true" and not pr_validation)
        result = []
        pending: dict[str,VersionPlan] = {}
        ports = {}
        attempt = int(env["GITHUB_RUN_ATTEMPT"])
        prior = prior_source_pins(env) if all_versions and production and selected else {}
        promotion_resolver = None
        if production and env.get("GITHUB_ACTIONS") == "true":
            from .autoheal.promotion import merged_pin
            promotion_resolver = lambda commit: merged_pin(commit,root=ROOT,state=state)
        date = utc_release_date()
        for name in selected:
            if all_versions:
                gate = prior.get(name) or {"version": name, "date": date,
                                          "production": str(production).lower(), "ref": "", "commit": "", "sha512": ""}
            else:
                gate = build_gate(payload, dict(env, TARGET_VERSION=name))
            if not gate["version"]:
                continue
            request = dict(yaml=name, date=gate["date"], repository_commit=env["GITHUB_SHA"],
                           pr_head=env.get("PR_HEAD", ""), pr_base=env.get("PR_BASE", ""),
                           production=gate["production"] == "true", plan_attempt=attempt,
                           **{k: gate[k] for k in ("ref", "commit", "sha512")})
            plan, port = make_version_plan(name, request=request, targets=targets, state=state, force=force,
                                           destination=destination,
                                           automatic=bool(automatic),promotion_resolver=promotion_resolver)
            ports[name] = port
            if not pr_validation and not plan["jobs"] and not plan["publication_required"]:
                print(f"{name}: published recipe unchanged", flush=True)
                continue
            pending[name] = plan
        if (production or pr_validation) and (not force or attempt > 1) and env.get("GITHUB_ACTIONS") == "true" and pending:
            from .worker_reuse import discover, apply_reuse
            options: dict[str,Any] = {"current_run":int(env["GITHUB_RUN_ID"])}
            if attempt > 1:
                options["current_attempt"] = attempt
            if force:
                options["same_run_only"] = True
            if pr_validation:
                options["pr_number"] = int(payload["pull_request"]["number"])
            evidence = discover([row for plan in pending.values() for row in resolve_plan(plan)[0]], **options)
            for plan in pending.values():
                apply_reuse(plan, evidence)
        dependencies: dict[str,Any] = {"seeds": [], "download_key": "", "download_prefix": ""}
        triplets = {row["triplet"] for plan in pending.values() for row in resolve_plan(plan)[0]}
        if triplets:
            dependencies = global_dependency_plan(ports, destination/"dependencies")
            write_json(destination / "dependencies" / SEED_FILENAME, dependencies)
        for name, plan in pending.items():
            write_json(plan_file(destination, name), plan)
            jobs = [{"id":identifier} for identifier in plan["jobs"]]
            result.append({"version": name, "jobs": jobs, "has_jobs": bool(jobs), "publication_required": plan["publication_required"],
                           "production": plan["request"]["production"], "date": plan["request"]["date"]})
        # No unused generated history is uploaded. Dependency Port is self-contained.
        scheduled_versions = {name for name,plan in pending.items() if plan["jobs"]}
        for name in ports.keys()-scheduled_versions:
            shutil.rmtree(ports[name])
        parallel = version_parallel(payload,env,len(result)) if all_versions else max(1,len(result))
        return {"matrix": result, "seeds": [s for s in dependencies["seeds"] if s["triplet"] in triplets], "download_key": dependencies["download_key"],
                "download_prefix": dependencies["download_prefix"], "parallel": int(parallel),
                "attempt": str(attempt)}

"""One portable plan for every build entry point. No native ABI or toolchain probes."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .identity import utc_release_date
from .recipe import digest, overlay_identity, rows_for, triplet_identity
from .targets import ci_setting, select_targets, load_targets, configured_triplets
from .versions import ROOT, generate_ports, versions, has_source
from .port import ffmpeg_port_name
from .master import recipe_snapshot
from .state import PublishedState
from .planner import plan_builds
from .deps import generate_dependency_manifest

PLAN_DIR = Path("build-plan")


def write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def dependency_plan(manifests: list[dict], targets, destination: Path, *, overlays: str | None = None):
    """Generate dependency-only Port and stable cache identities; never query vcpkg."""
    dep = destination / "ffmpeg-deps"
    profiles = generate_dependency_manifest(manifests, dep, targets=tuple(targets))
    manifest = json.loads((dep / "vcpkg.json").read_text(encoding="utf-8"))
    tag = ci_setting("VCPKG_TAG")
    overlays = overlays or overlay_identity()
    # Download identity is the global declaration set, not files, sources or
    # FFmpeg's version. Restores stay within the same vcpkg tag.
    all_declarations = sorted({json.dumps(entry, sort_keys=True, separators=(",", ":"))
        for feature in manifest["features"].values() for entry in feature["dependencies"]})
    download_key = f"ffbuild-downloads-{tag}-{digest(all_declarations)[:16]}"
    seeds = []
    for triplet, names in sorted(profiles.items()):
        key = digest({"overlays": overlays, "triplet": triplet_identity(triplet),
                      "profiles": [manifest["features"][name]["dependencies"] for name in names]})
        seeds.append({"triplet": triplet, "features": names,
                      "key": f"ffbuild-seed-{tag}-{triplet}-{key[:16]}",
                      "prefix": f"ffbuild-seed-{tag}-{triplet}-"})
    return {"seeds": seeds, "download_deps": digest(all_declarations), "download_key": download_key, "download_prefix": f"ffbuild-downloads-{tag}-"}


def make_version_plan(name: str, *, request: dict, targets, state, force: bool,
                      destination: Path, overlays: str, automatic: bool = False,
                      master_resolver=None) -> tuple[dict, Path]:
    """Generate each selected version once and decide whether it has work."""
    from .master import master_metadata
    from .release_trigger import snapshot
    master_resolver = master_resolver or master_metadata
    pin = {key: request.get(key, "") for key in ("ref", "commit", "sha512")}
    date = request["date"]
    directory = destination / "ports"
    if name == "master":
        normalized = recipe_snapshot()
        normalized_port, = generate_ports([name], output=destination / "normalized", master=normalized)
        normalized_rows = rows_for(name, normalized_port, targets=targets, date=date, snapshot=normalized,
                                   overlays=overlays)
        recipe_ids = {(r["triplet"], r["package"]): r["recipe_hash"] for r in normalized_rows}
        if automatic and not force and state.master_recipes_match({
                (r["triplet"], r["linkage"], r["license"]): r["recipe_hash"] for r in normalized_rows}):
            return {"schema": 3, "jobs": [], "reuse": [], "blocked": [], "release_date": date,
                    "publication_required": False, "versions": [], "request": dict(request, **pin)}, normalized_port
        pin = snapshot(pin) if all(pin.values()) else snapshot(master_resolver())
        port, = generate_ports([name], output=directory, master=pin)
        rows = rows_for(name, port, targets=targets, date=date, snapshot=pin, identity_port=normalized_port,
                        overlays=overlays)
        from .identity import variant_name
        for row in rows:
            row["recipe_hash"] = recipe_ids[(row["triplet"], row["package"])]
            row["id"] = variant_name(row["version"], 0, row["triplet"], row["linkage"],
                                     row["license"], recipe_hash=row["recipe_hash"])
    else:
        port, = generate_ports([name], output=directory)
        rows = rows_for(name, port, targets=targets, date=date, overlays=overlays)
    result = plan_builds({"schema": 3, "jobs": rows, "blocked": []}, state=state, force=force)
    result["request"] = dict(request, **pin)
    return result, port


def workflow_plan(environ=None, payload=None, *, destination: Path = PLAN_DIR) -> dict:
    """Shared Ubuntu planning for maintenance, explicit release, and bot PR."""
    from .release_trigger import build_gate, maintained_targets, prior_source_pins
    env = dict(os.environ if environ is None else environ)
    if payload is None:
        payload = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    all_versions = not env.get("TARGET_VERSION")
    selected = maintained_targets(payload, env) if all_versions else [env["TARGET_VERSION"]]
    state = PublishedState(directory=Path("data"))
    overlays = overlay_identity()
    targets = select_targets(arch=env.get("TARGET_ARCH", ""), license_=env.get("TARGET_LICENSE", ""))
    force = env.get("REQUESTED_FORCE") == "true" or env.get("VALIDATION_ONLY") == "true"
    result = []
    pending = []
    ports = {}
    attempt = int(env["GITHUB_RUN_ATTEMPT"])
    production = env.get("GITHUB_REF") == "refs/heads/main"
    prior = prior_source_pins(env) if all_versions and production and selected else {}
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
                                       automatic=bool(env.get("AUTOMATIC")))
        ports[name] = port
        if not plan["jobs"] and not plan["publication_required"]:
            print(f"{name}: published recipe unchanged", flush=True)
            continue
        pending.append((name, plan))
    dependencies = {"seeds": [], "download_key": "", "download_prefix": ""}
    triplets = {row["triplet"] for _, plan in pending for row in plan["jobs"]}
    if triplets:
        # The cache index represents global dependency declarations, never
        # a particular FFmpeg version. Reuse emitted manifests, and compile
        # only manifests (not full historical Ports) for the remaining recipes.
        from .port import manifest_for
        from .spec import resolve_features
        from .versions import config
        profiles = []
        for name in [*(v for v in versions() if has_source(v)), "master"]:
            if name in ports:
                profiles.append(json.loads((ports[name] / "vcpkg.json").read_text(encoding="utf-8")))
            else:
                recipe = config(name)
                version = name if name != "master" else recipe_snapshot()["ref"].removeprefix("n")
                profiles.append(manifest_for(recipe, resolve_features(recipe, version.split("-", 1)[0]), version))
        normalized = destination / "normalized" / ffmpeg_port_name("master")
        if normalized.is_dir() and normalized != ports.get("master"):
            profiles.append(json.loads((normalized / "vcpkg.json").read_text(encoding="utf-8")))
        dependencies = dependency_plan(profiles, load_targets(), destination / "dependencies", overlays=overlays)
        write(destination / "dependencies" / "seed.json", dependencies)
        dependencies["seeds"] = [s for s in dependencies["seeds"] if s["triplet"] in triplets]
    for name, plan in pending:
        plan["request"]["download_deps"] = dependencies.get("download_deps", "")
        plan["request"]["download_key"] = dependencies["download_key"]
        plan["request"]["seed_keys"] = {s["triplet"]: s["key"] for s in dependencies["seeds"]}
        write(destination / "versions" / name / "ffbuild-plan.json", plan)
        if plan["request"]["production"]:
            write(destination / "versions" / name / "ffbuild-source.json",
                  dict(version=name, **{k: plan["request"][k] for k in ("date", "repository_commit", "ref", "commit", "sha512")},
                       production="true"))
        jobs = [dict(row, seed_key=plan["request"]["seed_keys"].get(row["triplet"], ""))
                for row in plan["jobs"]]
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
    limit = int((payload.get("inputs") or {}).get("parallel", "0") or 0) if all_versions else 1
    parallel = max(1, min(limit or len(result), len(result)))
    return {"matrix": result, "release": result[0] if not all_versions and result else {"jobs": [], "has_jobs": False, "publication_required": False, "production": False}, "seeds": dependencies["seeds"], "download_key": dependencies["download_key"],
            "download_prefix": dependencies["download_prefix"], "parallel": int(parallel),
            "attempt": str(attempt)}


def main() -> None:
    result = workflow_plan()
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in result.items():
            stream.write(f"{key}={json.dumps(value, separators=(',', ':')) if isinstance(value, (list, dict)) else value}\n")
    print(f"Planned {len(result['matrix'])} versions, {sum(len(v['jobs']) for v in result['matrix'])} builds.", flush=True)


if __name__ == "__main__":
    main()

"""Internal GitHub Actions adapters; deliberately not part of the public CLI."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

from .builder import patch_arm_sdk, submit_dependencies



def cache_request(kind: str, *, tag: str, triplet: str = "", abi: str = "",
                  deps_hash: str = "") -> dict[str, str]:
    """Short cache indexes; full native ABIs remain authoritative."""
    from .targets import configured_triplets
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tag):
        raise ValueError("Invalid VCPKG_TAG for cache identity")
    if kind == "seed":
        if triplet not in configured_triplets() or not re.fullmatch(r"[0-9a-f]{64}", abi):
            raise ValueError("Invalid native Seed ABI cache identity")
        prefix = f"ffbuild-seed-{triplet}-"
        key = prefix + abi[:16]
    elif kind == "downloads":
        if not re.fullmatch(r"[0-9a-f]{64}", deps_hash):
            raise ValueError("Invalid source download cache identity")
        prefix = f"ffbuild-downloads-{tag}-"
        key = prefix + deps_hash[:16]
    else:
        raise ValueError("Unknown cache kind")
    return {"key": key, "prefix": prefix}


def download_recipe(port: Path | None = None) -> str:
    """Hash only the global set of dependency declarations.

    The vcpkg tag scopes the cache separately. vcpkg itself validates archives
    and downloads missing sources; build inputs are not cache identities here.
    """
    import tempfile
    from .versions import generate_ports
    from .native_abi import graph_digest
    if port is None:
        with tempfile.TemporaryDirectory(prefix="ffbuild-deps-") as directory:
            port, = generate_ports(["deps"], output=Path(directory) / "ports")
            return download_recipe(port)

    def declarations(entries):
        # Dependency and feature ordering is not a download input.
        normalized = []
        for entry in entries:
            value = {"name": entry} if isinstance(entry, str) else dict(entry)
            if "features" in value:
                value["features"] = sorted(set(value["features"]))
            normalized.append(json.dumps(value, sort_keys=True, separators=(",", ":")))
        return sorted(set(normalized))

    manifest = json.loads((port / "vcpkg.json").read_text(encoding="utf-8"))
    return graph_digest({"dependencies": declarations(
        dep for profile in manifest["features"].values() for dep in profile["dependencies"])})


def valid_download_key(key: str, tag: str) -> bool:
    """Accept current and historical download snapshots only within one tag."""
    prefix = f"ffbuild-downloads-{tag}-"
    return bool(re.fullmatch(re.escape(prefix) + r"(?:[0-9a-f]{16}|[0-9a-f]{64}-[0-9a-f]{64})", key))


def _cache_outputs(request: dict, path: Path | None = None) -> None:
    with open(path or os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for key, value in request.items():
            output.write(f"{key}={value}\n")


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def seed_plans(triplets, *, evidence: Path, output: Path,
               target_evidence: Path | None = None,
               dependency_batches: dict | None = None) -> dict[str, str]:
    from .seed import seed_identity, verify_target_coverage
    plans = {}
    for triplet in triplets:
        _, plan = seed_identity(triplet=triplet, evidence=evidence / triplet,
                                dependency_batches=dependency_batches)
        plans[triplet] = plan
    if target_evidence is not None:
        verify_target_coverage(plans, target_evidence)
    write_json(output, plans)
    return seed_plan_identity(plans)


def seed_plan_identity(plans: dict) -> dict[str, str]:
    from .seed import validate_plan
    for triplet, plan in plans.items():
        validate_plan(plan, triplet)
    return {t: plan["key"] for t, plan in plans.items()}


def aggregate_seed_plans(port: Path, triplets, *, evidence: Path,
                         output: Path) -> dict[str, str]:
    from .deps import dependency_port_profiles
    from .seed import aggregate_seed_identity
    profiles = dependency_port_profiles(port)
    if not set(triplets) <= set(profiles):
        raise ValueError("Missing aggregate Seed Triplets")
    # Retain the exact declaration input beside the native ABI evidence.
    write_json(evidence / "ffmpeg-deps.json",
               json.loads((port / "vcpkg.json").read_text(encoding="utf-8")))
    plans = {}
    for triplet in triplets:
        _, plans[triplet] = aggregate_seed_identity(triplet=triplet, port=port,
            features=profiles[triplet], evidence=evidence / triplet)
    write_json(output, plans)
    return seed_plan_identity(plans)


def plan_shared_seed() -> None:
    """Prepare all supported dependency graphs once for a Build All run."""
    from .targets import configured_triplets
    from .versions import generate_ports, GENERATED_PORTS
    triplets = configured_triplets()
    if "arm-windows" in triplets:
        patch_arm_sdk()
    # The normalized Master recipe is sufficient for dependency discovery.
    # Actual upstream source is resolved only inside the Master pipeline.
    port, = generate_ports(["deps"])
    keys = aggregate_seed_plans(port, triplets, evidence=Path("abi-evidence/seed"),
                                output=GENERATED_PORTS / "seed-plan.json")
    download = cache_request("downloads", tag=os.environ["VCPKG_TAG"],
                             deps_hash=download_recipe(port))
    matrix = []
    for triplet, abi in keys.items():
        cache = cache_request("seed", tag=os.environ["VCPKG_TAG"], triplet=triplet, abi=abi)
        matrix.append(dict(triplet=triplet, abi=abi, seed_key=cache["key"], prefix=cache["prefix"]))
    _cache_outputs({"matrix": json.dumps(matrix, separators=(",", ":")),
                    "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
                    "download_key": download["key"], "download_prefix": download["prefix"]})


def version_seed_plan(triplets, batches: dict, evidence: Path, output: Path) -> dict[str, str]:
    """Plan dependencies using only this version's already observed native ABI graphs."""
    from .seed import select_batches, seed_hash, verify_target_coverage
    plans = {}
    for triplet in triplets:
        selected = select_batches([batch for (_, t, _), batch in batches.items() if t == triplet])
        plans[triplet] = {"triplet": triplet, "batches": selected, "key": seed_hash(selected)}
    verify_target_coverage(plans, evidence)
    write_json(output, plans)
    return seed_plan_identity(plans)


def plan_release(environ=None) -> dict:
    """One source-bound CI plan, written once after every native check succeeds."""
    from .targets import configured_triplets, select_targets, require_complete_targets
    from .versions import generate_ports, GENERATED_PORTS
    from .native_abi import build_requests, scan_native_abis
    from .planner import plan_native, write_github_output
    from .state import PublishedState
    from .catalog import validate_catalog
    env = os.environ if environ is None else environ
    version = env["FFBUILD_VERSION"]
    shared_attempt = env.get("FFBUILD_SHARED_SEED_ATTEMPT", "")
    branch_validation = (env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
                         and env.get("GITHUB_REF", "").startswith("refs/heads/")
                         and env.get("GITHUB_REF") != "refs/heads/main"
                         and env["FFBUILD_PRODUCTION"] == "false" and env["FFBUILD_FORCE"] == "true"
                         and not env.get("FFBUILD_TARGET_ARCH") and not env.get("FFBUILD_TARGET_LICENSE"))
    if shared_attempt and (not shared_attempt.isdecimal() or not 1 <= int(shared_attempt) <= int(env["GITHUB_RUN_ATTEMPT"])
                           or env.get("GITHUB_WORKFLOW") != "Build All"
                           or (env["FFBUILD_PRODUCTION"] != "true" and not branch_validation)):
        raise ValueError("Invalid shared Seed generation")
    shared_download_key = env.get("FFBUILD_SHARED_DOWNLOAD_KEY", "")
    if shared_attempt:
        if not valid_download_key(shared_download_key, env["VCPKG_TAG"]):
            raise ValueError("Invalid shared Seed download cache identity")
    elif shared_download_key:
        raise ValueError("Shared download cache requires a shared Seed")
    if env["FFBUILD_PRODUCTION"] not in ("true", "false") or env["FFBUILD_FORCE"] not in ("true", "false"):
        raise ValueError("Invalid build mode")
    production = env["FFBUILD_PRODUCTION"] == "true"
    force = env["FFBUILD_FORCE"] == "true"
    if production and (env.get("FFBUILD_TARGET_ARCH") or env.get("FFBUILD_TARGET_LICENSE")):
        raise ValueError("Production requires the full configured matrix")
    targets = select_targets(arch=env.get("FFBUILD_TARGET_ARCH", ""), license_=env.get("FFBUILD_TARGET_LICENSE", ""))
    pin = {key: env["FFBUILD_" + key.upper()] for key in ("ref", "commit", "sha512")}
    if production:
        validate_catalog(Path("data"))
    triplets = configured_triplets()
    if "arm-windows" in triplets:
        patch_arm_sdk()
    evidence = Path("abi-evidence")
    state = None if force else PublishedState(directory=Path("data"))
    recipe_abis = {}
    automatic = bool(env.get("FFBUILD_AUTOMATIC"))
    request = dict(yaml=version, date=env["FFBUILD_DATE"],
                   repository_commit=env["GITHUB_SHA"], pr_head=env.get("PR_HEAD", ""),
                   pr_base=env.get("PR_BASE", ""), production=production,
                   plan_attempt=int(env["GITHUB_RUN_ATTEMPT"]), vcpkg_tag=env["VCPKG_TAG"])
    if version == "master" and production:
        from .master import recipe_snapshot, master_metadata
        from .release_trigger import snapshot, prior_source_pin
        normalized = recipe_snapshot()
        generate_ports([version], master=normalized)
        recipe_requests, blocked = build_requests(version=version, targets=targets,
                                                  snapshot=normalized, release_date=env["FFBUILD_DATE"])
        if blocked:
            raise ValueError(f"Unsupported Master recipe targets: {blocked}")
        rows = scan_native_abis(recipe_requests, evidence=evidence / "recipe")
        require_complete_targets(rows, version=version, targets=targets)
        recipe_abis = {(row["triplet"], row["linkage"], row["license"]): row["abi_hash"] for row in rows}
        if automatic and not force and state.master_recipe_matches(recipe_abis):
            result = {"schema": 3, "jobs": [], "reuse": [], "blocked": [],
                      "release_date": env["FFBUILD_DATE"], "publication_required": False,
                      "versions": [], "request": dict(request, **pin)}
            write_json(Path("ffbuild-plan.json"), result)
            write_github_output(result, Path(env["GITHUB_OUTPUT"]), matrix=[])
            _cache_outputs({"plan_attempt": env["GITHUB_RUN_ATTEMPT"], "download_key": "",
                            "download_prefix": "", "shared_seed_attempt": ""}, Path(env["GITHUB_OUTPUT"]))
            print("Master recipe ABIs already published; no upstream source lookup.")
            return result
        if not any(pin.values()):
            if not automatic:
                raise ValueError("Missing Master source pin")
            prior = prior_source_pin(env, version)
            if prior is not None:
                if prior["date"] != env["FFBUILD_DATE"]:
                    raise ValueError("Master retry source date differs from selected request")
                pin = snapshot({key: prior[key] for key in pin})
            else:
                pin = snapshot(master_metadata())
            write_json(Path("ffbuild-source.json"),
                       dict(version=version, date=env["FFBUILD_DATE"], production="true",
                            repository_commit=env["GITHUB_SHA"], **pin))
        else:
            pin = snapshot(pin)
    master = pin if version == "master" else None
    generate_ports([version], master=master)
    requests, blocked = build_requests(version=version, targets=targets, snapshot=master,
                                       release_date=env["FFBUILD_DATE"])
    if blocked:
        raise ValueError(f"Unsupported native build targets: {blocked}")
    dependency_batches = {}
    target_triplets = tuple(t for t in triplets if any(target.triplet == t for target in targets))
    jobs = scan_native_abis(requests, evidence=evidence / "targets", dependency_batches=dependency_batches)
    require_complete_targets(jobs, version=version, targets=targets)
    if recipe_abis:
        for job in jobs:
            job["recipe_abi"] = recipe_abis[(job["triplet"], job["linkage"], job["license"])]
    result = plan_native({"schema": 3, "jobs": jobs, "blocked": blocked}, state=state, force=force)
    if force:
        require_complete_targets(result["jobs"], version=version, targets=targets)
    result["request"] = dict(request, **pin)
    keys = {}
    if result["jobs"]:
        if master is not None:
            result["request"]["seed_master"] = master
        if shared_attempt:
            from .seed import verify_target_coverage, SeedCoverageError
            plans = json.loads(Path("shared-seed/seed-plan.json").read_text(encoding="utf-8"))
            if set(plans) != set(triplets):
                raise ValueError("Shared Seed triplets differ from current configuration")
            keys = seed_plan_identity(plans)
            try:
                verify_target_coverage(plans, evidence / "targets")
            except SeedCoverageError as exc:
                # E.g. the actual Master source may need a different feature
                # graph from its normalized recipe. Never build from a stale Seed.
                print(f"Shared Seed coverage differs; preparing version-local dependencies: {exc}", flush=True)
                shared_attempt = ""
                keys = version_seed_plan(target_triplets, dependency_batches,
                    evidence / "targets", GENERATED_PORTS / "seed-plan.json")
            else:
                result["request"]["shared_seed_attempt"] = int(shared_attempt)
                print(f"Using verified global Seed from attempt {shared_attempt}", flush=True)
        else:
            keys = version_seed_plan(target_triplets, dependency_batches,
                evidence / "targets", GENERATED_PORTS / "seed-plan.json")
        result["request"]["download_deps"] = download_recipe()
    else:
        shared_attempt = ""
    seed_caches = {t: cache_request("seed", tag=env["VCPKG_TAG"], triplet=t, abi=abi)
                   for t, abi in keys.items()}
    download = (cache_request("downloads", tag=env["VCPKG_TAG"],
                              deps_hash=result["request"]["download_deps"]) if keys else {})
    # Runner paths are intentionally not part of the immutable release plan.
    write_json(Path("ffbuild-plan.json"), result)
    matrix = [{"triplet": t, "abi": keys[t],
               "seed_key": seed_caches[t]["key"], "prefix": seed_caches[t]["prefix"],
               "jobs": [job for job in result["jobs"] if job["triplet"] == t]}
              for t in sorted({job["triplet"] for job in result["jobs"]})]
    write_github_output(result, Path(env["GITHUB_OUTPUT"]), matrix=matrix)
    _cache_outputs({"plan_attempt": result["request"]["plan_attempt"],
                    "download_key": download.get("key", ""),
                    "download_prefix": download.get("prefix", ""),
                    "shared_seed_attempt": shared_attempt}, Path(env["GITHUB_OUTPUT"]))
    return result


def download_sources(*, global_plan: bool = False) -> None:
    from .targets import configured_triplets
    from .seed import validate_plan, prepare_seed, DEFAULT_PLAN
    if global_plan:
        from .versions import generate_ports
        port, = generate_ports(["deps"])
        triplets = configured_triplets()
        if "arm-windows" in triplets:
            patch_arm_sdk()
        aggregate_seed_plans(port, triplets, evidence=Path("abi-evidence/download"),
                             output=DEFAULT_PLAN)
    plans = json.loads(DEFAULT_PLAN.read_text(encoding="utf-8"))
    triplets = tuple(t for t in configured_triplets() if t in plans)
    if not triplets or set(triplets) != set(plans):
        raise ValueError("Invalid source download Seed triplets")
    for triplet in triplets:
        validate_plan(plans[triplet], triplet)
    if not global_plan and "arm-windows" in triplets:
        patch_arm_sdk()
    for triplet in triplets:
        prepare_seed(triplet=triplet, plan=plans[triplet], only_downloads=True)


def download_inventory(root: Path) -> dict[str, int]:
    """Compare downloaded archive names and sizes, not content or timestamps.

    vcpkg stores source and tool archives in the downloads root. Extracted
    tools and Git working data are not stable indicators of new downloads.
    """
    if not root.is_dir():
        return {}
    return {path.name: path.stat().st_size for path in root.iterdir()
            if path.is_file() and not path.name.endswith((".part", ".lock"))}


def populate_download_cache(*, key: str, matched_key: str, global_plan: bool) -> dict[str, str]:
    tag = os.environ["VCPKG_TAG"]
    if not valid_download_key(key, tag) or (matched_key and not valid_download_key(matched_key, tag)):
        raise ValueError("Invalid source download cache identity")
    root = Path(os.environ["VCPKG_DOWNLOADS"])
    before = download_inventory(root)
    download_sources(global_plan=global_plan)
    changed = before != download_inventory(root)
    # Keep the recovered snapshot if no new archives were needed.
    save = not matched_key or changed
    return {"save_key": key if save else "",
            "download_key": key if save else matched_key}


def prepare_cache(triplet: str, expected: str, *, matched_key: str = "") -> str:
    from .seed import load_seed_plan, populate_cache, DEFAULT_PLAN
    plan = load_seed_plan(DEFAULT_PLAN, triplet, expected)
    cache = Path(os.environ["FFBUILD_CACHE_DIR"])
    key = cache_request("seed", tag=os.environ["VCPKG_TAG"], triplet=triplet, abi=expected)["key"]
    if triplet == "arm-windows":
        patch_arm_sdk()
    refreshed = populate_cache(triplet=triplet, plan=plan, cache_dir=cache,
                               evidence=Path("abi-evidence/seed-verified"))
    if not refreshed:
        return ""
    # Actions caches are immutable. Only an actually repaired exact snapshot
    # needs a unique suffix; ordinary ABI changes use the deterministic key.
    if matched_key == key or matched_key.startswith(key + "-repair-"):
        return f"{key}-repair-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    return key


def repair_cache_plan(triplets: list[str]) -> dict:
    from .targets import configured_triplets
    from .native_platform import PE_MACHINE
    from .versions import GENERATED_PORTS
    if (not triplets or len(set(triplets)) != len(triplets)
            or not set(triplets) <= set(configured_triplets())
            or len(triplets) > len(PE_MACHINE)):
        raise ValueError("Invalid incident Triplets")
    if "arm-windows" in triplets:
        patch_arm_sdk()
    keys = seed_plans(triplets, evidence=Path(os.environ["FFBUILD_REPAIR_DIR"]) / "abi-evidence/seed",
                         output=GENERATED_PORTS / "seed-plan.json")
    tag = os.environ["VCPKG_TAG"]
    seeds = [dict(cache_request("seed", tag=tag, triplet=t, abi=keys[t]),
                  previous_prefix=f"ffbuild-seed-{tag}-{t}-",
                  previous_key=f"ffbuild-seed-{tag}-{t}-{keys[t]}") for t in triplets]
    return {"seeds": json.dumps(seeds, separators=(",", ":"))}



def worker_build() -> None:
    from .cache_guard import load_job, install_target
    from .versions import GENERATED_PORTS
    from .port import ffmpeg_port_name
    from ffvcpkg import environment
    job = load_job("FFBUILD_JOB")
    cache = Path(os.environ["FFBUILD_CACHE_DIR"])
    env = environment(dict(os.environ, VCPKG_BINARY_SOURCES=f"clear;files,{cache},read"))
    install_target(job, port=GENERATED_PORTS / ffmpeg_port_name(job["yaml"]), paths=[], env=env)


def worker_package() -> None:
    from .cache_guard import load_job
    from .package import package_job
    from .compliance import find_ffmpeg_source
    from .publication import publish
    root = Path(os.environ["VCPKG_ROOT"])
    job = load_job("FFBUILD_JOB")
    package_job(root / "packages" / f"{job['port']}_{job['triplet']}", job, Path("Release"),
                installed_root=root / "installed", source_tree=find_ffmpeg_source(root / "buildtrees"))
    publish(artifacts_dir=Path("Release"), data_dir=Path("data"), dry_run=True)

def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m ffbuild.ci")
    command = parser.add_subparsers(dest="command", required=True)
    command.add_parser("configure")
    command.add_parser("plan")
    command.add_parser("plan-shared-seed")
    download = command.add_parser("download")
    download.add_argument("--key", required=True)
    download.add_argument("--matched-key", default="")
    download.add_argument("--global-plan", action="store_true")
    command.add_parser("worker-build")
    command.add_parser("worker-package")
    repair = command.add_parser("repair-cache-plan")
    repair.add_argument("--triplets-env", required=True)
    seed_prepare = command.add_parser("prepare-cache")
    seed_prepare.add_argument("--triplet", required=True)
    seed_prepare.add_argument("--expected", required=True)
    seed_prepare.add_argument("--matched-key", default="")
    export = command.add_parser("export-seed")
    export.add_argument("--triplet", required=True)
    export.add_argument("--expected", required=True)
    submission = command.add_parser("submit-dependencies")
    submission.add_argument("--triplet")
    prepare = command.add_parser("prepare-host")
    prepare.add_argument("--triplet", required=True)
    compare = command.add_parser("compare-abi")
    compare.add_argument("before", type=Path)
    compare.add_argument("after", type=Path)
    compare.add_argument("--output", type=Path)
    restore = command.add_parser("restore-dependencies")
    restore.add_argument("--job-env", default="FFBUILD_JOB")
    restore.add_argument("--cache-dir", type=Path)
    restore.add_argument("--abi-evidence", type=Path)
    audit = command.add_parser("audit-worker")
    audit.add_argument("--job-env", default="FFBUILD_JOB")
    audit.add_argument("--buildtrees", type=Path)
    sdk = command.add_parser("verify-sdk")
    sdk.add_argument("--artifacts-dir", required=True, type=Path)
    sdk.add_argument("--pkgconf", type=Path)
    sdk.add_argument("--generator", default="Visual Studio 17 2022")
    sdk.add_argument("--report", type=Path)
    installed = command.add_parser("verify-installed-sdk")
    installed.add_argument("--job-env", default="FFBUILD_JOB")
    installed.add_argument("--installed-root", type=Path)
    installed.add_argument("--pkgconf", type=Path)
    installed.add_argument("--report", type=Path)
    installed.add_argument("--generator", default="Visual Studio 17 2022")
    args = parser.parse_args(argv)
    if args.command == "configure":
        from .targets import workflow_defaults, ci_setting, matrix_axes
        matrix_axes()
        values = {name: ci_setting(name) for name in workflow_defaults()}
        from ffvcpkg import environment, install_options
        environment(values)
        install_options(values["VCPKG_INSTALL_OPTIONS"])
        # Keep the literal paths used by actions/cache: its cache version
        # includes the configured path and compression implementation.
        temp = os.environ["RUNNER_TEMP"]
        root = f"{temp}/ffbuild/vcpkg"
        values.update(VCPKG_ROOT=root, VCPKG_DOWNLOADS=f"{root}/downloads",
                      FFBUILD_CACHE_DIR=f"{temp}/ffbuild/vcpkg-cache", FFBUILD_REPAIR_DIR=f"{temp}/ffheal")
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as output:
            for key, value in values.items():
                if "\n" in value or "\r" in value:
                    raise ValueError(f"Multiline CI setting: {key}")
                output.write(f"{key}={value}\n")
        if "GITHUB_OUTPUT" in os.environ:
            _cache_outputs({"vcpkg_tag": values["VCPKG_TAG"], "vcpkg_root": values["VCPKG_ROOT"],
                            "cache_dir": values["FFBUILD_CACHE_DIR"],
                            "downloads_dir": values["VCPKG_DOWNLOADS"],
                            "repair_dir": values["FFBUILD_REPAIR_DIR"]})
    elif args.command == "plan":
        plan_release()
    elif args.command == "plan-shared-seed":
        plan_shared_seed()
    elif args.command == "download":
        _cache_outputs(populate_download_cache(key=args.key, matched_key=args.matched_key,
                                               global_plan=args.global_plan))
    elif args.command == "prepare-cache":
        _cache_outputs({"save_key": prepare_cache(args.triplet, args.expected, matched_key=args.matched_key)})
    elif args.command == "export-seed":
        from .seed import load_seed_plan, export_seed_archives, DEFAULT_PLAN
        plan = load_seed_plan(DEFAULT_PLAN, args.triplet, args.expected)
        destination = Path(os.environ["RUNNER_TEMP"]) / "ffbuild" / "seed-export"
        export_seed_archives(plan, Path(os.environ["FFBUILD_CACHE_DIR"]), destination)
    elif args.command == "worker-build":
        worker_build()
    elif args.command == "worker-package":
        worker_package()
    elif args.command == "repair-cache-plan":
        _cache_outputs(repair_cache_plan(json.loads(os.environ[args.triplets_env])))
    elif args.command == "submit-dependencies":
        submit_dependencies(vcpkg_root=Path(os.environ["VCPKG_ROOT"]), triplet=args.triplet)
    elif args.command == "prepare-host":
        if args.triplet == "arm-windows":
            patch_arm_sdk()
    elif args.command == "compare-abi":
        from .native_abi import compare_abi_evidence
        report = json.dumps(compare_abi_evidence(args.before, args.after), indent=2)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(report + "\n", encoding="utf-8")
        print(report)
    elif args.command == "restore-dependencies":
        from .cache_guard import load_job, restore_dependencies
        from .port import ffmpeg_port_name
        from .versions import GENERATED_PORTS
        job = load_job(args.job_env)
        root = Path(os.environ["VCPKG_ROOT"])
        cache = args.cache_dir or Path(os.environ["FFBUILD_CACHE_DIR"])
        env = dict(os.environ, VCPKG_BINARY_SOURCES=f"clear;files,{cache.resolve()},read")
        restore_dependencies(job, cache, port=GENERATED_PORTS / ffmpeg_port_name(job["yaml"]),
                             installed=root / "installed", paths=[f"--x-install-root={root / 'installed'}"], env=env,
                             evidence=args.abi_evidence)
    elif args.command == "audit-worker":
        from .cache_guard import load_job, verify_no_dependency_builds
        verify_no_dependency_builds(load_job(args.job_env), args.buildtrees or Path(os.environ["VCPKG_ROOT"]) / "buildtrees")
    elif args.command in ("verify-sdk", "verify-installed-sdk"):
        from .sdk_validation import validate_directory, validate_installed
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.unlink(missing_ok=True)
        try:
            if args.command == "verify-sdk":
                pkgconf = args.pkgconf
                if pkgconf is None and os.environ.get("GITHUB_ACTIONS") == "true":
                    pkgconf = Path(os.environ["VCPKG_ROOT"]) / "installed/x64-windows/tools/pkgconf/pkgconf.exe"
                results = validate_directory(args.artifacts_dir, generator=args.generator, pkgconf=pkgconf)
            else:
                from .cache_guard import load_job
                job = load_job(args.job_env)
                installed_root = args.installed_root or Path(os.environ["VCPKG_ROOT"]) / "installed"
                pkgconf = args.pkgconf or installed_root / "x64-windows/tools/pkgconf/pkgconf.exe"
                results = validate_installed(installed_root / job["triplet"], triplet=job["triplet"],
                                             linkage=job["linkage"], features=job["features"],
                                             generator=args.generator, pkgconf=pkgconf)
            if not results or len({row["id"] for row in results}) != len(results):
                raise ValueError("Incomplete or duplicate SDK acceptance evidence")
        except Exception as exc:
            if args.report:
                args.report.write_text(json.dumps({"schema": 1, "suite": args.command,
                                                   "passed": False, "error": str(exc)[-8000:]},
                                                  indent=2) + "\n", encoding="utf-8")
            raise
        runtime_skipped = sum(row["runtime"] == "skipped" for row in results)
        if args.report:
            args.report.write_text(json.dumps({"schema": 1, "suite": args.command,
                                               "passed": True, "runtime_skipped": runtime_skipped,
                                               "results": results}, indent=2) + "\n",
                                   encoding="utf-8")
        suffix = f"; {runtime_skipped} runtime skips (host architecture incompatible)" if runtime_skipped else ""
        print(f"{args.command}: {len(results)} cases passed{suffix}", flush=True)


if __name__ == "__main__":
    main()

"""Synthetic recipe inputs for offline tests; never used by production scans."""
import hashlib
import json
from ffbuild.identity import variant_name, archive_name
from ffbuild.targets import build_requests
from ffbuild.planner import plan_builds

def recipe_fixture(job, value=None):
    from ffbuild.identity import resolve_source_pin
    from ffbuild.versions import config
    job.pop("abi_hash", None)
    from ffbuild.targets import parse_package
    _, roots = parse_package(job["package"])
    roots = set(roots)
    if job["linkage"] == "static":
        roots.add("static")
    job["package"] = "ffmpeg["+",".join(sorted(roots))+"]"
    job["features"] = sorted(set(job["features"]) | roots)
    if "source_pin" not in job:
        job["source_pin"] = resolve_source_pin(config(job["yaml"])["source"],job["version"])
    if not job["source_pin"]["sha512"]:
        raise ValueError("Fixture requires a pinned upstream source")
    job["recipe_hash"] = value or hashlib.sha256(json.dumps(
        {k:v for k,v in job.items() if k not in ("release_date","abi_hash","id")},
        sort_keys=True).encode()).hexdigest()
    job["id"] = variant_name(job["version"],0,job["triplet"],job["linkage"],
                             job["license"],recipe_hash=job["recipe_hash"])
    return job


def scan_fixture(**kwargs):
    kwargs.setdefault("release_date", "2026-11-25")
    jobs = build_requests(**kwargs)
    return {"schema": 3, "jobs": [recipe_fixture(job) for job in jobs]}

def plan_fixture(*, state, force=False, **kwargs):
    return plan_builds(scan_fixture(**kwargs), state=state, force=force)

def install_abi(package, job, content=b"native ABI"):
    path = package / "share/ffmpeg/vcpkg_abi_info.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()

def release_record(job, *, count=1):
    row = dict(job, port="ffmpeg", variant_id=job["id"], channel="master" if job["yaml"] == "master" else "release",
               package_format=1, assets={}, expected_variants=count)
    if row["channel"] == "master":
        row["source_commit"] = job["source_pin"]["ref"]
    for kind in ("binary", "debug") if job["linkage"] == "shared" else ("binary",):
        row["assets"][kind] = {"file": archive_name(row, kind=kind),
                               "size": 100, "digest": "sha256:" + "b"*64}
    return row


def successful_worker(row, *, job_id=1, started="2026-12-01T00:00:00Z"):
    names = [
        "Load target and prepare host",
        "Build and test via native vcpkg",
        "Package and test SDK",
        "Upload distribution and internal audit evidence",
        "Record completed worker acceptance",
        "Upload compact acceptance record",
    ]
    return {"id":job_id, "name":"build / ffbuild-"+row["id"], "conclusion":"success",
            "started_at":started, "steps":[{"name":name,"conclusion":"success"} for name in names]}

def sdk_report_fixture(row, suite="verify-sdk", *, runtime=None):
    """Independent declarative test oracle; do not call production case planners."""
    features = set(row["features"])
    modules = {"avutil","avcodec","avformat","avdevice","avfilter","swresample","swscale"}
    modules |= features & {"avresample","postproc"}
    full = {"check-full","check-full-cpp"}
    per_module = {"check-"+m for m in modules}
    crt = {"check-crt-c-mt","check-crt-c-md","check-crt-cpp-mt","check-crt-cpp-md"}
    complete = {"config": full | per_module | (crt if row["linkage"]=="shared" else set()),
                "module": full | per_module, "legacy": full, "pkgconfig": full | per_module,
                "component": {"check-component-avformat"}}
    runtime = runtime or ("passed" if row["triplet"] in ("x64-windows","x86-windows") else "skipped")
    ids = set()
    if suite=="verify-installed-sdk":
        stages = [("installed", ("release","debug"), complete)]
    elif suite=="verify-sdk":
        ids = {"cli.ffmpeg.exe"} | {"cli."+v+".exe" for v in features & {"ffplay","ffprobe"}}
        stages = []
        if row["linkage"]=="shared":
            stages = [
                ("binary", ("release","debug"), {"config":full|crt,"module":full,"legacy":full,"pkgconfig":full}),
                ("overlay", ("release","debug"), complete),
                ("removed", ("debug",), {"config":full|crt,"legacy":full}),
            ]
    else:
        raise AssertionError("Unknown fixture suite")
    for stage, configs, modes in stages:
        for cfg in configs:
            for mode, targets in modes.items():
                ids.update(f"{stage}.{mode}.{cfg}.{target}" for target in targets)
    results = []
    for identifier in sorted(ids):
        result = {"id":identifier,"runtime":runtime}
        result.update({"binary_inspection":"passed"} if identifier.startswith("cli.") else
                      {"configure":"passed","compile_link":"passed"})
        if runtime=="skipped":
            result["reason"]="host_architecture_incompatible"
        results.append(result)
    return {"schema":1,"suite":suite,"passed":True,
            "runtime_skipped":len(results) if runtime=="skipped" else 0,"results":results}

def distribution_names(row):
    """Fixture assets including every public archive; not production validation."""
    kinds = ("binary","debug") if row["linkage"]=="shared" else ("binary",)
    return {row["id"]+".var.yaml",row["id"]+".audit.zip",
            *(archive_name(row,kind=kind) for kind in kinds)}


def simulated_worker_steps(commit=None):
    from ffbuild.run_artifacts import step_names
    # Independent fixture obligations: do not inherit the production verifier's list.
    return step_names(".github/workflows/build-version.yml","build",
                      ("target","native-build","worker-package",
                       "distribution","record-acceptance","upload-acceptance"))


def release_asset_records(files):
    import hashlib
    return [{"triplet":"x64-windows","license":"lgpl","linkage":"shared",
             "assets":{kind:{"file":file.name,"size":file.stat().st_size,
                             "digest":"sha256:"+hashlib.sha256(file.read_bytes()).hexdigest()}
                       for kind,file in zip(("binary","debug"),files,strict=False)}}]

"""Synthetic ABI inputs for offline tests; never used by production scans."""
import hashlib
import json
from ffbuild.identity import variant_name, archive_name
from ffbuild.targets import build_requests
from ffbuild.planner import plan_builds

def scan_fixture(**kwargs):
    kwargs.setdefault("release_date", "2026-11-25")
    jobs, blocked = build_requests(**kwargs)
    for job in jobs:
        job["abi_hash"] = hashlib.sha256(json.dumps(job, sort_keys=True).encode()).hexdigest()
        job["id"] = variant_name(job["version"], 0, job["triplet"], job["linkage"],
                                 job["license"], abi_hash=job["abi_hash"])
    return {"schema": 3, "jobs": jobs, "blocked": blocked}

def plan_fixture(*, state, force=False, **kwargs):
    return plan_builds(scan_fixture(**kwargs), state=state, force=force)

def install_abi(package, job, content=b"native ABI"):
    path = package / "share/ffmpeg/vcpkg_abi_info.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    job["abi_hash"] = hashlib.sha256(content).hexdigest()
    job["id"] = variant_name(job["version"], 0, job["triplet"], job["linkage"],
                             job["license"], abi_hash=job["abi_hash"])

def release_record(job):
    row = dict(job, variant_id=job["id"], channel="master" if job["yaml"] == "master" else "release",
               package_format=1, assets={})
    if row["channel"] == "master":
        row["source_commit"] = job["source_ref"]
    for kind in ("binary", "debug") if job["linkage"] == "shared" else ("binary",):
        row["assets"][kind] = {"file": archive_name(row, kind=kind),
                               "size": 100, "digest": "sha256:" + "b"*64}
    return row


def successful_worker(row, *, job_id=1, started="2026-12-01T00:00:00Z"):
    names = [
        "Prepare architecture-specific MSVC host",
        "Build and test via native vcpkg",
        "Verify and package installed vcpkg result",
        "Validate extracted public SDK and CLI",
        "Upload distribution and internal audit evidence",
        "Record completed worker acceptance",
        "Upload compact acceptance record",
    ]
    if row["linkage"] == "static":
        names.append("Validate independent installed SDK consumers")
    return {"id":job_id, "name":"build / ffbuild-"+row["id"], "conclusion":"success",
            "started_at":started, "steps":[{"name":name,"conclusion":"success"} for name in names]}

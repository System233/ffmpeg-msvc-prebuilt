"""Collect trusted failed build contexts and prepare a scoped repair candidate."""
import argparse
import json
import os
import re
import subprocess
import tempfile

import yaml
from pathlib import Path

from generate import ROOT
from dependencies import generate_dependencies, cache_keys
from pr import bot_proposal, changes, scope

WORKFLOWS = {"Build All", "Build Release", "Build Master"}
JOB = re.compile(r"(?:^| / )build-(master|\d+\.\d+(?:\.\d+)?) / build-((?:arm64|arm|x86|x64)-windows-(?:shared|static)-(?:lgpl|gpl))$")


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", path], text=True))


def eligible(run, repository, head):
    return (run["name"] in WORKFLOWS and run["conclusion"] == "failure"
            and run["head_branch"] == "main" and run["head_sha"] == head
            and run["head_repository"]["full_name"] == repository)


def failed_jobs(jobs):
    for job in jobs:
        match = JOB.search(job["name"])
        failed = {step["name"] for step in job.get("steps", []) if step["conclusion"] == "failure"}
        if match and job["conclusion"] == "failure" and failed == {"Build FFmpeg"}:
            yield job, match[1], match[2]


def proposal_context(run, repository, main):
    if run["name"] != "Validate" or run["event"] != "pull_request" or run["conclusion"] != "failure":
        return None
    if run["head_repository"]["full_name"] != repository or len(run["pull_requests"]) != 1:
        return None
    item = run["pull_requests"][0]
    pr = api(f"repos/{repository}/pulls/{item['number']}")
    if (not bot_proposal(pr, repository) or pr["base"]["sha"] != main
            or item["base"]["sha"] != main or item["head"]["sha"] != pr["head"]["sha"]):
        return None
    git("fetch", "--no-tags", "origin", f"refs/pull/{pr['number']}/head")
    head = git("rev-parse", "FETCH_HEAD")
    if head != pr["head"]["sha"] or git("merge-base", main, head) != main:
        return None
    authorized = {label["name"].removeprefix("version:") for label in pr["labels"]
                  if label["name"].startswith("version:")}
    scope(changes(main, head), authorized)
    return {"number": pr["number"], "branch": pr["head"]["ref"], "head": head,
            "versions": sorted(authorized), "body": pr.get("body") or ""}


def collect(output, run_id=None):
    repo, head = os.environ["GITHUB_REPOSITORY"], git("rev-parse", "HEAD")
    prefix = f"repos/{repo}/actions"
    runs = [api(f"{prefix}/runs/{run_id}")] if run_id else api(
        f"{prefix}/runs?branch=main&status=failure&head_sha={head}&per_page=30")["workflow_runs"]
    output.mkdir(parents=True, exist_ok=True)
    incidents, proposal = [], None
    for run in runs:
        if not eligible(run, repo, head):
            if not run_id:
                continue
            proposal = proposal_context(run, repo, head)
            if not proposal:
                continue
            (output / "original-pr.patch").write_bytes(subprocess.check_output(
                ["git", "diff", "--binary", head, proposal["head"]], cwd=ROOT))
        ident, attempt = run["id"], run["run_attempt"]
        pages = json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp",
            f"{prefix}/runs/{ident}/attempts/{attempt}/jobs?per_page=100"], text=True))
        for job, version, slot in failed_jobs(j for page in pages for j in page["jobs"]):
            if proposal and version not in proposal["versions"]:
                raise ValueError("Failed PR job is outside its authorized version scope")
            if any(i["version"] == version and i["slot"] == slot for i in incidents):
                continue
            log = subprocess.check_output(["gh", "run", "view", str(ident), "--repo", repo,
                                           "--job", str(job["id"]), "--log"], text=True, errors="replace")
            if not log.strip():
                raise ValueError("Failed build has no readable log")
            failures = re.findall(r"(?im)building\s+([a-z0-9-]+)(?:\[[^\]]+\])?(?::[\w-]+)?\s+failed\b", log)
            if not failures or any(name.lower() != "ffmpeg" for name in failures):
                continue
            folder = output / f"{version}-{slot}"
            folder.mkdir()
            subprocess.run(["gh", "run", "download", str(ident), "--repo", repo,
                            "--name", f"build-logs-{version}-{slot}-{attempt}", "--dir", str(folder)], check=True)
            (folder / "job.log").write_text(log, encoding="utf-8")
            target = json.loads(next(folder.rglob("target.json")).read_text(encoding="utf-8"))
            source = json.loads(next(folder.rglob("source.json")).read_text(encoding="utf-8"))
            if target["slot"] != slot:
                raise ValueError("Failed job target does not match its artifact")
            pin = json.loads(next(folder.rglob("pin.json")).read_text(encoding="utf-8")) if version == "master" else None
            if pin and (pin["ref"] != source["ref"] or pin["sha512"] != source["sha512"]):
                raise ValueError("Master source pin mismatch")
            incidents.append({"version": version, "slot": slot, "target": target, "source": source,
                              "pin": pin, "run": ident, "attempt": attempt, "job": job["id"], "folder": folder.name})
    # A single Master repair must use one exact failed source, not a mixture of snapshots.
    master_pins = {json.dumps(i["pin"], sort_keys=True) for i in incidents if i["version"] == "master"}
    if len(master_pins) > 1:
        raise ValueError("Multiple Master source snapshots require separate repair runs")
    context = {"base": proposal["head"] if proposal else head, "main": head,
               "proposal": proposal, "incidents": incidents}
    (output / "context.json").write_text(json.dumps(context, indent=2), encoding="utf-8")
    print(f"Collected {len(incidents)} failed native builds")
    return context


def check_candidate(context, candidate):
    """Validate scope and pinned sources using Git data, not candidate executables."""
    base = context["base"]
    if git("rev-parse", "HEAD") != base or git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Candidate check requires a clean trusted base")
    patch = candidate / "repair.patch"
    if not patch.stat().st_size or not (candidate / "report.md").read_text(encoding="utf-8").strip():
        raise ValueError("Empty repair candidate or report")
    # Use a scratch Git index. Candidate code never enters the audit worktree.
    with tempfile.TemporaryDirectory() as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index")}
        subprocess.run(["git", "read-tree", base], cwd=ROOT, env=env, check=True)
        subprocess.run(["git", "apply", "--cached", str(patch)], cwd=ROOT, env=env, check=True)
        tree = subprocess.check_output(["git", "write-tree"], cwd=ROOT, env=env, text=True).strip()
        authorized = {i["version"] for i in context["incidents"]}
        modified = set(re.findall(r"(?m)^ffmpeg/((?:master|\d+\.\d+(?:\.\d+)?))\.yaml$",
                                  git("diff", "--name-only", base, tree)))
        if not modified or not modified <= authorized:
            raise ValueError("No authorized recipe changes")
        scope(changes(base, tree), modified)
        for version in modified:
            old = yaml.safe_load(git("show", f"{base}:ffmpeg/{version}.yaml"))
            new = yaml.safe_load(git("show", f"{tree}:ffmpeg/{version}.yaml"))
            if old.get("source") != new.get("source") or old.get("extends") != new.get("extends"):
                raise ValueError(f"Source or recipe inheritance changed: {version}")
            if old.get("features") != new.get("features") or old.get("dep_overrides") != new.get("dep_overrides") or old.get("define") != new.get("define"):
                raise ValueError(f"Dependency or feature selection changed: {version}")
            # Existing source pin overrides cannot be introduced through CMake defines.
            old_defines = old.get("build", {}).get("cmake_defines", {})
            new_defines = new.get("build", {}).get("cmake_defines", {})
            if old_defines != new_defines or old.get("build", {}).get("host_deps") != new.get("build", {}).get("host_deps"):
                raise ValueError(f"CMake definitions or host dependencies changed: {version}")
        return sorted(modified)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--run", type=int)
    parser.add_argument("--candidate", type=Path)
    args = parser.parse_args()
    if args.candidate:
        context = json.loads((args.output / "context.json").read_text(encoding="utf-8"))
        modified = check_candidate(context, args.candidate.resolve())
        print("Authorized candidate versions:", " ".join(modified))
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
                stream.write("versions=" + " ".join(modified) + "\n")
    else:
        context = collect(args.output, args.run)
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
                stream.write(f"count={len(context['incidents'])}\nbase={context['base']}\n")
                if context["incidents"]:
                    with tempfile.TemporaryDirectory() as temp:
                        manifest = generate_dependencies(Path(temp))
                        triplets = sorted({item["target"]["triplet"] for item in context["incidents"]})
                        seeds = [cache_keys(manifest, triplet) for triplet in triplets]
                    stream.write("download_key=" + seeds[0]["download_key"] + "\n")
                    stream.write("download_prefix=" + seeds[0]["download_prefix"] + "\n")
                    stream.write("seeds=" + json.dumps(seeds, separators=(",", ":")) + "\n")

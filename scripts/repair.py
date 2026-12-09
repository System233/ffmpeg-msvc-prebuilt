"""Collect one new-version or Master failure and check its repair candidate."""
import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml

from generate import ROOT, feature_manifest, merge, recipe
from dependencies import generate_dependencies, cache_keys
from plan import settings
from pr import VERSION, bot_proposal, changes, existing_master_proposal, master_pin, proposal_target, proposal_version, scope

WORKFLOWS = {"Check Patches", "Build All", "Build Release", "Build Master"}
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


def collect_patch_failure(output, context, jobs, repository):
    job = next((job for job in jobs if job["conclusion"] == "failure"
                and any(step["name"] == "Check Patches" and step["conclusion"] == "failure"
                        for step in job["steps"])
                and any(step["name"] == "Upload patch failures" and step["conclusion"] == "success"
                        for step in job["steps"])), None)
    if job is None:
        return
    version = context["version"]
    with tempfile.TemporaryDirectory() as temp:
        subprocess.run(["gh", "run", "download", str(context["run"]), "--repo", repository,
                        "--name", f"patch-failures-{context['attempt']}", "--dir", temp], check=True)
        if version is None and context.get("dry_run"):
            names = sorted(p.name for p in Path(temp).iterdir()
                           if re.fullmatch(VERSION, p.name) and (ROOT / "ffmpeg" / f"{p.name}.yaml").is_file()
                           and (p / "failure.json").is_file())
            if not names:
                return
            version = context["version"] = names[0]
            if len(names) > 1:
                print(f"Testing first failed version: {version}; remaining: {', '.join(names[1:])}")
        source_folder = Path(temp) / version
        if not source_folder.is_dir():
            return
        failure = json.loads((source_folder / "failure.json").read_text(encoding="utf-8"))
        source = json.loads((source_folder / "source.json").read_text(encoding="utf-8"))
        pin = json.loads((source_folder / "pin.json").read_text(encoding="utf-8")) if version == "master" else None
        proposal = context["proposal"]
        if failure["version"] != version or (pin and (
                pin["ref"] != source["ref"] or pin["sha512"] != source["sha512"]
                or (proposal and pin != master_pin(proposal)))):
            raise ValueError("Patch failure source identity mismatch")
        shutil.copytree(source_folder, output / "patch")
    context.update(source=source, pin=pin)
    context["incidents"].append({"kind": "patch", "job": job["id"], "folder": "patch",
                                 "patch": failure["patch"]})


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
    try:
        version = proposal_version(main, head, proposal_target(pr))
    except ValueError as error:
        print(f"Skipping PR #{pr['number']}: {error}")
        return None
    return {"number": pr["number"], "branch": pr["head"]["ref"], "head": head,
            "version": version, "body": pr.get("body") or ""}


def collect(output, run_id, *, dry_run=False):
    repo, main = os.environ["GITHUB_REPOSITORY"], git("rev-parse", "HEAD")
    prefix = f"repos/{repo}/actions"
    run = api(f"{prefix}/runs/{run_id}")
    dry_run = dry_run or (run.get("event") == "workflow_dispatch"
                          and run.get("display_title", "").startswith("Dry Run: "))
    if dry_run:
        if (run["name"] not in WORKFLOWS | {"Validate"} or run["conclusion"] != "failure"
                or run["head_repository"]["full_name"] != repo):
            raise ValueError("Dry run requires a failed build in this repository")
        proposal = version = None
    else:
        main_failure = eligible(run, repo, main)
        proposal = None if main_failure else proposal_context(run, repo, main)
        version = proposal["version"] if proposal else "master" if main_failure else None
    ident, attempt = run["id"], run["run_attempt"]
    context = {"main": main, "base": proposal["head"] if proposal else main,
               "version": version, "proposal": proposal, "run": ident, "attempt": attempt,
               "source": None, "pin": None, "incidents": []}
    if dry_run:
        context["dry_run"] = True
    output.mkdir(parents=True, exist_ok=True)
    if proposal:
        (output / "original-pr.patch").write_bytes(subprocess.check_output(
            ["git", "diff", "--binary", main, proposal["head"]], cwd=ROOT))
    if version or dry_run:
        pages = json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp",
            f"{prefix}/runs/{ident}/attempts/{attempt}/jobs?per_page=100"], text=True))
        jobs = [job for page in pages for job in page["jobs"]]
        collect_patch_failure(output, context, jobs, repo)
        version = context["version"]
        for job, name, slot in failed_jobs(jobs):
            if version and name != version:
                continue
            log = subprocess.check_output(["gh", "api", "--allow-escape-sequences", f"{prefix}/jobs/{job['id']}/logs"],
                                          encoding="utf-8-sig", errors="replace")
            log = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", log)
            if not log.strip():
                raise ValueError("Failed build has no readable log")
            failures = re.findall(r"(?im)building\s+([a-z0-9-]+)(?:\[[^\]]+\])?(?::[\w-]+)?\s+failed\b", log)
            if not failures or any(name.lower() != "ffmpeg" for name in failures):
                continue
            if version is None:
                version = context["version"] = name
            folder = output / slot
            folder.mkdir()
            subprocess.run(["gh", "run", "download", str(ident), "--repo", repo,
                            "--name", f"build-logs-{version}-{slot}-{attempt}", "--dir", str(folder)], check=True)
            (folder / "job.log").write_text(log, encoding="utf-8")
            target = json.loads(next(folder.rglob("target.json")).read_text(encoding="utf-8"))
            source = json.loads(next(folder.rglob("source.json")).read_text(encoding="utf-8"))
            if target["slot"] != slot:
                raise ValueError("Failed job target does not match its artifact")
            pin = json.loads(next(folder.rglob("pin.json")).read_text(encoding="utf-8")) if version == "master" else None
            if pin and (pin["ref"] != source["ref"] or pin["sha512"] != source["sha512"]
                        or (proposal and pin != master_pin(proposal))):
                raise ValueError("Master source pin mismatch")
            if context["incidents"] and (source != context["source"] or pin != context["pin"]):
                raise ValueError("Failed targets do not share the same source identity")
            context.update(source=source, pin=pin)
            context["incidents"].append({"slot": slot, "target": target, "job": job["id"], "folder": folder.name})
    if dry_run and not context["incidents"]:
        raise ValueError("No eligible FFmpeg failure to test")
    if not dry_run and version == "master" and not proposal and context["incidents"]:
        pending = existing_master_proposal(repo, context["pin"])
        if pending:
            print(f"Master snapshot already has open repair PR #{pending['number']}")
            context["incidents"].clear()
    (output / "context.json").write_text(json.dumps(context, indent=2), encoding="utf-8")
    print(f"Collected {len(context['incidents'])} build failures for {version or 'no eligible target'}")
    return context


def dependency_contract(config, version):
    """Compare actual generated feature/dependency declarations, not YAML spelling."""
    manifest = feature_manifest(config, version)
    entries = lambda items: sorted(json.dumps(item, sort_keys=True) for item in items)
    return (entries(manifest["dependencies"]), manifest["default-features"],
            {name: entries(info.get("dependencies", [])) for name, info in manifest["features"].items()})


def check_candidate(context, candidate):
    """Check the final main-relative candidate without executing candidate code."""
    base, main, version = context["base"], context["main"], context["version"]
    if git("rev-parse", "HEAD") != base or git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Candidate check requires the clean failed checkout")
    if not context["incidents"]:
        raise ValueError("No authorized build failure")
    if context.get("proposal"):
        if git("merge-base", main, base) != main:
            raise ValueError("Failed proposal is not based on the recorded main")
        proposal_version(main, base, version)
    elif base != main or (version != "master" and not context.get("dry_run")):
        raise ValueError("Only Master may be repaired directly from main")
    patch = candidate / "repair.patch"
    if not patch.stat().st_size or not (candidate / "report.md").read_text(encoding="utf-8").strip():
        raise ValueError("Empty repair candidate or report")
    with tempfile.TemporaryDirectory() as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index")}
        subprocess.run(["git", "read-tree", main], cwd=ROOT, env=env, check=True)
        subprocess.run(["git", "apply", "--cached", str(patch)], cwd=ROOT, env=env, check=True)
        tree = subprocess.check_output(["git", "write-tree"], cwd=ROOT, env=env, text=True).strip()
        final_changes = changes(main, tree)
        scope(final_changes, version, proposal=not context.get("dry_run"))
        if tree == git("rev-parse", base + "^{tree}"):
            raise ValueError("Candidate is unchanged from the failed checkout")
        if version.count(".") == 2 and git("diff", "--name-only", base, tree, "--",
                                          f"ffmpeg/{version.rsplit('.', 1)[0]}.yaml"):
            raise ValueError("Unauthorized change to the inherited family recipe")
        old = yaml.safe_load(git("show", f"{base}:ffmpeg/{version}.yaml"))
        new = yaml.safe_load(git("show", f"{tree}:ffmpeg/{version}.yaml"))
        if old.get("source") != new.get("source") or old.get("extends") != new.get("extends"):
            raise ValueError(f"Source or recipe inheritance changed: {version}")
        parent = version.rsplit(".", 1)[0] if version.count(".") == 2 else old.get("extends", "base")
        inherited = recipe(parent, ROOT / "ffmpeg")
        before, after = merge(inherited, old), merge(inherited, new)
        for key in ("FFMPEG_REF", "FFMPEG_SHA512", "FFMPEG_VERSION"):
            if before["build"].get("cmake_defines", {}).get(key) != after["build"].get("cmake_defines", {}).get(key):
                raise ValueError(f"Source override changed: {key}")
        pin, source = context["pin"], before["source"]
        expected = {"repository": source["repo"],
                    "ref": pin["ref"] if pin else source["ref"].replace("${VERSION}", version),
                    "sha512": pin["sha512"] if pin else source["sha512"]}
        if expected != context["source"]:
            raise ValueError("Source identity differs from failed build")
        label = pin["version"].split("-", 1)[0] if pin else version
        if dependency_contract(before, label) != dependency_contract(after, label):
            raise ValueError("Generated feature or dependency contract changed")
        added_patches = {path.removeprefix("patches/") for status, path, _ in final_changes
                         if status == "A" and path.startswith("patches/")}
        if not added_patches <= set(after.get("patches", [])):
            raise ValueError("Candidate contains unused new source patches")
        return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", type=int)
    mode.add_argument("--candidate", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.candidate:
        context = json.loads((args.output / "context.json").read_text(encoding="utf-8"))
        print("Authorized candidate:", check_candidate(context, args.candidate.resolve()))
    else:
        context = collect(args.output, args.run, dry_run=args.dry_run)
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
                stream.write(f"count={len(context['incidents'])}\nbase={context['base']}\nmain={context['main']}\n")
                stream.write(f"dry_run={str(bool(context.get('dry_run'))).lower()}\n")
                if context.get("dry_run"):
                    stream.write("seeds=[]\n")
                elif context["incidents"]:
                    with tempfile.TemporaryDirectory() as temp:
                        manifest = generate_dependencies(Path(temp))
                        triplets = (settings()["TRIPLETS"].split() if any(
                            item.get("kind") == "patch" for item in context["incidents"]) else
                            sorted({item["target"]["triplet"] for item in context["incidents"]}))
                        seeds = [cache_keys(manifest, triplet) for triplet in triplets]
                    stream.write("download_key=" + seeds[0]["download_key"] + "\n")
                    stream.write("download_prefix=" + seeds[0]["download_prefix"] + "\n")
                    stream.write("seeds=" + json.dumps(seeds, separators=(",", ":")) + "\n")

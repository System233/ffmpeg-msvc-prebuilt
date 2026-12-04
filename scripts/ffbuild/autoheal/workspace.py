"""Deterministic shared Repair baseline reconstructed from trusted Collect evidence.

A synthetic baseline is not a proposed change or a publication commit.
It contains only the authenticated merge trees of the selected existing PRs
on the collected main. Audit can reconstruct it independently using the
same original Git objects and the immutable collection.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from . import github
from .models import commit_sha, version_name
from .scope import check_pr, version_recipe_changed
from .series import git, file_digest
from ..acceptance import artifact_identity, target_identity
from ..planner import require_coverage
from ..release_trigger import automatic_pr, snapshot
from ..targets import require_complete_targets, load_targets
from ..versions import ROOT, TRIPLETS


def safe_file(directory: Path, relative: str, limit: int) -> Path:
    if (not isinstance(relative,str) or any(c in relative for c in ("\\",":"))
            or any(ord(c)<32 for c in relative)
            or any(part in ("",".","..") for part in relative.split("/"))):
        raise ValueError("Unsafe collection path")
    file = directory.joinpath(*relative.split("/"))
    if (not file.resolve().is_relative_to(directory.resolve()) or file.is_symlink()
            or any(p.is_symlink() for p in file.parents if p != directory and directory in p.parents)):
        raise ValueError("Collection path leaves its evidence root")
    if not file.is_file() or file.stat().st_size > limit:
        raise ValueError("Missing or oversized collection file")
    return file


def _positive(value) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("Invalid CI source identity")
    return value


def read_collection(directory: Path, expected: str) -> dict:
    """Verify the trusted job's index and every referenced Plan/log binding."""
    index = safe_file(directory,"collect.json",16*1024*1024)
    if file_digest(index,16*1024*1024) != expected:
        raise ValueError("Collection digest differs from trusted producer")
    result = json.loads(index.read_text(encoding="utf-8"))
    if result.get("schema") != 1 or not isinstance(result.get("incidents"),list):
        raise ValueError("Invalid collection")
    main = commit_sha(result["main"])
    plans = {}
    for incident in result["incidents"]:
        version = version_name(incident["yaml"])
        jobs = incident["jobs"]
        if not isinstance(jobs,list) or not jobs:
            raise ValueError("Empty collected incident")
        pr = incident.get("pr")
        if pr is not None:
            _positive(pr["number"])
        if incident.get("repairable") is True and not any(j.get("repairable") is True for j in jobs):
            raise ValueError("Incident has no repairable worker")
        seen = set()
        for failed, entries in ((True,jobs),(False,incident["successful"])):
            for entry in entries:
                row = entry["row"]
                src = entry["source"]
                run = _positive(src["run_id"])
                generation = _positive(src["plan_attempt"])
                attempt = _positive(src["run_attempt"])
                head = commit_sha(src["head_sha"])
                if generation > attempt:
                    raise ValueError("Collection attempt precedes its Plan")
                name = f"plans/{run}/{generation}/{version}.json"
                if src["plan"] != name:
                    raise ValueError("Unexpected collected Plan location")
                artifact = src["plan_artifact"]
                if artifact.get("name") != f"ffbuild-plans-a{generation}":
                    raise ValueError("Unexpected collected Plan producer")
                artifact_identity(artifact)
                if name not in plans:
                    path = safe_file(directory,name,8_000_000)
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    require_coverage(raw)
                    require_complete_targets(raw["required"],version=version,targets=load_targets())
                    if raw.get("schema") != 3 or raw.get("blocked"):
                        raise ValueError("Invalid collected Plan")
                    plans[name] = (file_digest(path,8_000_000),raw)
                digest,plan = plans[name]
                req = plan["request"]
                if (src.get("plan_sha256") != digest or src.get("request") != req
                        or req["yaml"] != version or req["plan_attempt"] != generation
                        or row.get("yaml") != version or row.get("release_date") != req["date"]
                        or row not in plan["jobs" if failed else "required"]):
                    raise ValueError("Collected worker is not bound to its exact Plan")
                identity = target_identity(row)
                if identity in seen:
                    raise ValueError("Duplicate collected target identity")
                seen.add(identity)
                if pr is None:
                    if req.get("production") is not True or commit_sha(req["repository_commit"]) != head:
                        raise ValueError("Invalid production source binding")
                elif (req.get("production") is not False or req.get("pr_base") != main
                      or req.get("pr_head") != head or head != pr["head"]["sha"]):
                    raise ValueError("Invalid PR source binding")
                if failed:
                    worker_attempt = _positive(src["worker_attempt"])
                    job_id = _positive(entry["job_id"])
                    job = entry["job"]
                    if (not generation <= worker_attempt <= attempt
                            or job.get("id") != job_id or job.get("conclusion") != entry.get("conclusion")
                            or entry["conclusion"] not in ("failure","timed_out")
                            or job.get("name","").split(" / ")[-1] != "ffbuild-"+row["id"]):
                        raise ValueError("Invalid collected failed worker")
                    for log in entry["logs"]:
                        log_path = log["path"]
                        if not log_path.startswith(f"logs/{run}/{worker_attempt}/{job_id}/"):
                            raise ValueError("Log differs from its collected worker")
                        if file_digest(safe_file(directory,log_path,128*1024*1024),128*1024*1024) != log["sha256"]:
                            raise ValueError("Collected log digest differs")
    return result


def proposal_blobs(root: Path, main: str, version: str, proposal: dict) -> dict[str,str]:
    """Authenticate one exact PR merge and extract only its permitted blobs."""
    version_name(version)
    head, merge = commit_sha(proposal["head"]),commit_sha(proposal["merge"])
    allow_new = proposal["allow_new"]
    if type(allow_new) is not bool:
        raise ValueError("Invalid proposal scope")
    if git(root,"rev-list","--parents","-n","1",merge).split() != [merge,main,head]:
        raise ValueError("Collected PR merge parents differ")
    if git(root,"merge-tree","--write-tree",main,head) != git(root,"rev-parse",merge+"^{tree}"):
        raise ValueError("Collected PR merge tree differs")
    scope = proposal.get("scope",{version:allow_new})
    if scope.get(version) is not allow_new:
        raise ValueError("Proposal scope differs from its version")
    check_pr(scope,main,head,root)
    paths = check_pr(scope,main,merge,root)
    changed = {}
    for path in paths:
        item = git(root,"ls-tree",merge,"--",path)
        meta, sep, actual = item.partition("\t")
        fields = meta.split()
        if not sep or actual != path or len(fields) != 3 or fields[:2] != ["100644","blob"]:
            raise ValueError("Unexpected collected PR blob")
        changed[path] = commit_sha(fields[2])
    return changed


def assemble_base(root: Path, main: str, proposals: dict[str,dict],
                  production: set[str]) -> tuple[str,dict[str,dict],dict[str,str]]:
    """Combine scope-checked Git blobs; independently defer conflicting PRs."""
    main = commit_sha(main)
    blobs = {}
    deferred = {}
    owners = {}
    for version,proposal in sorted(proposals.items()):
        try:
            blobs[version] = proposal_blobs(root,main,version,proposal)
            for path,blob in blobs[version].items():
                owners.setdefault(path,{}).setdefault(blob,set()).add(version)
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,subprocess.SubprocessError) as exc:
            deferred[version] = str(exc)
    for path,by_blob in owners.items():
        if len(by_blob) > 1:
            for versions in by_blob.values():
                for version in versions:
                    deferred[version] = "Conflicting collected PR paths: "+path
    accepted = {v:p for v,p in sorted(proposals.items()) if v not in deferred}
    if not accepted:
        return main,accepted,deferred
    changed = {}
    parents = []
    authorized = {}
    for version,proposal in accepted.items():
        changed.update(blobs[version])
        authorized.update(proposal.get("scope",{version:proposal["allow_new"]}))
        if proposal["merge"] not in parents:
            parents.append(proposal["merge"])
    with TemporaryDirectory(prefix="ffbuild-base-index-") as tmp:
        env = dict(os.environ,GIT_INDEX_FILE=str(Path(tmp)/"index"))
        def index(*args):
            return subprocess.check_output(["git","--no-replace-objects","-c","core.hooksPath=/dev/null",*args],
                                           cwd=root,env=env,text=True,encoding="utf-8").strip()
        index("read-tree",main)
        for path,blob in sorted(changed.items()):
            index("update-index","--add","--cacheinfo",f"100644,{blob},{path}")
        tree = index("write-tree")
        env.update(GIT_AUTHOR_NAME="FFbuild workspace",GIT_AUTHOR_EMAIL="workspace@example.invalid",
                   GIT_COMMITTER_NAME="FFbuild workspace",GIT_COMMITTER_EMAIL="workspace@example.invalid",
                   GIT_AUTHOR_DATE="2000-01-01T00:00:00Z",GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")
        args = ["-c","commit.gpgsign=false","commit-tree",tree,"-p",main]
        for parent in parents:
            args.extend(["-p",parent])
        base = commit_sha(index(*args,"-m","Authenticated repair workspace baseline"))
    check_pr(authorized,main,base,root)
    for version,proposal in accepted.items():
        if version_recipe_changed(version,proposal["merge"],base,root):
            raise ValueError("Combined baseline changes an original PR recipe: "+version)
    for version in production:
        if version_recipe_changed(version,main,base,root):
            raise ValueError("Combined baseline changes a production recipe: "+version)
    return base,accepted,deferred


def bind_collection(directory: Path, expected: str, *, root: Path = ROOT) -> dict:
    """Reconstruct the same baseline on Repair and Audit; no candidate code runs."""
    data = read_collection(directory,expected)
    main = commit_sha(data["main"])
    repo = github.repository()
    if git(root,"rev-parse","HEAD") != main:
        raise ValueError("Collection must be bound on its exact trusted main checkout")
    if commit_sha(github.api(f"repos/{repo}/git/ref/heads/main")["object"]["sha"]) != main:
        raise ValueError("Main moved after collection")
    opened = {}
    for pr in github.collection(f"repos/{repo}/pulls?state=open&base=main","pulls"):
        try:
            authority = automatic_pr(pr,repo)
        except ValueError:
            continue
        if authority and pr.get("state") == "open":
            for version in authority:
                opened.setdefault(version,[]).append(pr["number"])
    eligible = {}
    duplicates = set()
    deferred = {}
    for incident in data["incidents"]:
        if incident.get("repairable") is not True:
            continue
        version = incident["yaml"]
        if version in eligible:
            duplicates.add(version)
        eligible[version] = incident
    for version in duplicates:
        eligible.pop(version,None)
        deferred[version] = "Multiple authorized incidents for version"
    proposals = {}
    production = set()
    targets = {}
    for version,incident in sorted(eligible.items()):
        pr = incident.get("pr")
        requests = [j["source"]["request"] for j in incident["jobs"]]
        source = requests[0]
        if version == "master":
            pin = snapshot({k:source[k] for k in ("ref","commit","sha512")})
            if any({k:r[k] for k in pin} != pin for r in requests):
                raise ValueError("Conflicting Master source pins")
        if pr is None:
            if data.get("main_deferred") or version in data.get("deferred_versions",[]):
                deferred[version] = "Production build still active"
                continue
            if opened.get(version):
                deferred[version] = "An open proposal now owns this version"
                continue
            production.add(version)
            original = main
        else:
            if opened.get(version) != [pr["number"]]:
                deferred[version] = "PR ownership changed or is ambiguous"
                continue
            latest = github.api(f"repos/{repo}/pulls/{_positive(pr['number'])}")
            try:
                authority = automatic_pr(latest,repo)
            except ValueError:
                authority = None
            if (not authority or version not in authority or latest.get("state") != "open"
                    or latest["head"]["sha"] != pr["head"]["sha"] or latest["head"]["ref"] != pr["head"]["ref"]
                    or latest["base"]["sha"] != main):
                deferred[version] = "PR changed after collection"
                continue
            head = commit_sha(pr["head"]["sha"])
            merge = commit_sha(source["repository_commit"])
            if any(r["repository_commit"] != merge for r in requests):
                raise ValueError("PR incident combines different merge checkouts")
            try:
                git(root,"fetch","--no-tags","origin",head,merge)
            except (OSError,subprocess.SubprocessError):
                deferred[version] = "Original PR Git objects unavailable"
                continue
            proposals[version] = {"head":head,"merge":merge,"allow_new":authority[version],"scope":authority}
            original = merge
        triplets = sorted({j["row"]["triplet"] for j in incident["jobs"]})
        if not triplets or not set(triplets) <= set(TRIPLETS):
            raise ValueError("Invalid collected triplets")
        targets[version] = {"target_yaml":version,"source_snapshot":source,
                            "baseline_commit":original,"triplets":triplets,
                            "allow_new":authority[version] if pr else False,
                            "pr":pr,"diagnostics":incident["jobs"],"successful":incident["successful"]}
    base,accepted,rejected = assemble_base(root,main,proposals,production)
    for version in rejected:
        targets.pop(version,None)
    for version in accepted:
        recorded = targets[version]["pr"]
        latest = github.api(f"repos/{repo}/pulls/{recorded['number']}")
        if (latest.get("state") != "open" or latest["head"]["sha"] != recorded["head"]["sha"]
                or latest["base"]["sha"] != main or automatic_pr(latest,repo) != automatic_pr(recorded,repo)):
            raise ValueError("PR moved during baseline reconstruction")
    if commit_sha(github.api(f"repos/{repo}/git/ref/heads/main")["object"]["sha"]) != main:
        raise ValueError("Main moved during baseline reconstruction")
    for target in targets.values():
        target["base_sha"] = base
    return {"main":main,"base_sha":base,"collection_sha256":expected,
            "collection_directory":str(directory.resolve()),"targets":targets,
            "deferred_versions":dict(sorted({**deferred,**rejected}.items()))}


def prepare_collected(directory: Path, expected: str) -> dict:
    """Prepare a single native environment from the authenticated multi-run collection."""
    from .repair import prepare_workspace
    from .collect import current_targets
    from ..state import PublishedState
    if directory.resolve().is_relative_to(ROOT.resolve()):
        raise ValueError("Collect evidence must be outside the source worktree")
    workspace = bind_collection(directory,expected,root=ROOT)
    if not workspace["targets"]:
        raise ValueError("No current repair targets remain")
    if git(ROOT,"status","--porcelain","--untracked-files=no"):
        raise ValueError("Repair requires a clean trusted checkout")
    git(ROOT,"checkout","--detach",workspace["base_sha"])
    # Recompute the effective recipe under the combined baseline before any
    # native command or Agent. Historical production failures can only be
    # carried forward when their current acceptance identities still match.
    with TemporaryDirectory(prefix="ffbuild-workspace-recipes-") as tmp:
        for version,target in workspace["targets"].items():
            current = current_targets(version,target["source_snapshot"],PublishedState(),Path(tmp))
            for entry in [*target["diagnostics"],*target["successful"]]:
                if target_identity(entry["row"]) not in current:
                    raise ValueError("Collected target recipe no longer matches: "+version)
    return prepare_workspace(workspace)

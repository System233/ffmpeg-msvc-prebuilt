"""Project Agent commits onto their real PR destinations before independent review.

The shared workspace is never published. Every projection starts from the
authenticated main and keeps only authorized final recipe blobs. Existing
PRs retain their ownership; production stable repairs share one proposal,
while Master remains independent.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from ..identity import commit_sha
from .scope import _tree, check_pr, check_series, version_recipe_changed, authorization, source_delta
from ..process import git_text
from ..github import automatic_pr
from ..spec import read_spec


def blob(root: Path, revision: str, path: str) -> str:
    line = git_text(root,"ls-tree",revision,"--",path)
    meta,sep,name = line.partition("\t")
    parts = meta.split()
    if not sep or name != path or len(parts) != 3 or parts[:2] != ["100644","blob"]:
        raise ValueError("Expected exact regular Git blob: "+path)
    return commit_sha(parts[2])


def project_commit(root: Path, original: str, parent: str, tree: str) -> str:
    """Keep original author, committer and message bytes; replace tree/parent only."""
    raw = subprocess.check_output(["git","--no-replace-objects","cat-file","commit",commit_sha(original)],cwd=root)
    header,sep,message = raw.partition(b"\n\n")
    lines = header.splitlines()
    if (not sep or len(lines)!=4 or not lines[0].startswith(b"tree ")
            or not lines[1].startswith(b"parent ") or not lines[2].startswith(b"author ")
            or not lines[3].startswith(b"committer ")):
        raise ValueError("Expected an unsigned, linear Agent commit")
    # Reject unexpected metadata rather than silently changing its semantics.
    for line in lines[2:]:
        if any(c<32 for c in line):
            raise ValueError("Unsafe Git author or committer metadata")
        line.decode("utf-8")
    message.decode("utf-8")
    contents = (b"tree "+commit_sha(tree).encode()+b"\nparent "+commit_sha(parent).encode()
                +b"\n"+lines[2]+b"\n"+lines[3]+b"\n\n"+message)
    return commit_sha(subprocess.check_output(
        ["git","--no-replace-objects","hash-object","-t","commit","-w","--stdin"],
        cwd=root,input=contents).decode().strip())


def groups(workspace: dict, manifest: dict, repo: str) -> list[dict]:
    result: dict[str,dict] = {}
    for entry in manifest["commits"]:
        version = entry["target"]
        target = workspace["targets"][version]
        pr = target["pr"]
        key = f"pr-{pr['number']}" if pr else ("master" if version=="master" else "stable")
        scope = automatic_pr(pr,repo) if pr else None
        if pr and (not scope or version not in scope):
            raise ValueError("Candidate no longer belongs to its authorized PR")
        group = result.setdefault(key,{"destination":key,"pr":pr,
                    "scope":dict(scope or {}),"completed":[]})
        if group["pr"] != pr:
            raise ValueError("Conflicting collected PR ownership")
        if not pr:
            group["scope"][version] = target["allow_new"]
        group["completed"].append(version)
    return list(result.values())


def _original_entries(root: Path, group: dict, main: str) -> list[dict]:
    if not group["pr"]:
        return []
    head = commit_sha(group["pr"]["head"]["sha"])
    scope = group["scope"]
    # An old single-version PR may contain several rounds. Its complete
    # final diff is reviewed afresh, using the Agent's one final commit.
    if len(scope)==1 and set(group["completed"])==set(scope):
        paths = check_pr(scope,main,head,root)
        return [{"target":next(iter(scope)),"commit":head,"paths":paths}]
    base = git_text(root,"merge-base",main,head)
    entries = check_series(base,head,scope,root)
    if {e["target"] for e in entries} != set(scope):
        raise ValueError("Existing batch PR does not have one final commit per version")
    return entries


def _order(preferred: list[str], dependencies: dict[str,set[str]], completed: list[str]) -> list[str]:
    # The final Agent sequence remains ordered even when already validated
    # siblings must be retained in an existing batch PR.
    for before,after in zip(completed,completed[1:]):
        dependencies[after].add(before)
    pending = list(preferred)
    result: list[str] = []
    while pending:
        ready = next((v for v in pending if dependencies[v] <= set(result)),None)
        if ready is None:
            raise ValueError("Version commit dependencies are not closed or ordered")
        result.append(ready)
        pending.remove(ready)
    return result


def _project(root: Path, main: str, final: str, group: dict, entries: dict[str,dict],
             before: Path, after: Path) -> dict:
    scope = group["scope"]
    original = _original_entries(root,group,main)
    completed = group["completed"]
    originals = {e["target"]:e for e in original}
    sources = {v:entries[v] if v in completed else originals[v] for v in scope}
    # Only additions belonging to this destination may satisfy a reference.
    # Other open PRs or an unapproved group cannot be implicit dependencies.
    owners: dict[str,str] = {}
    for entry in [*original,*(entries[v] for v in completed)]:
        for path in entry["paths"]:
            if path.startswith("patches/") and not (before/path).exists():
                if path in owners and owners[path]!=entry["target"]:
                    raise ValueError("Ambiguous new patch ownership: "+path)
                owners[path] = entry["target"]
    references = {}
    dependencies: dict[str,set[str]] = {v:set() for v in scope}
    paths = {v:{f"ffmpeg/{v}.yaml"} for v in scope}
    for version in scope:
        cfg,files = read_spec(version,directory=after/"ffmpeg")
        references[version] = {"patches/"+p for p in cfg.get("patches",[])}
        for file in files:
            path = file.relative_to(after).as_posix()
            if not (before/path).exists() and path != f"ffmpeg/{version}.yaml":
                # New family templates may be shared; the first projected
                # version introduces the identical empty template.
                if path != f"ffmpeg/{'.'.join(version.split('.')[:2])}.yaml" or not scope[version]:
                    raise ValueError("Candidate depends on a foreign recipe: "+path)
                paths[version].add(path)
        for path in references[version]:
            if (before/path).is_file():
                if (before/path).read_bytes() != (after/path).read_bytes():
                    raise ValueError("Published patch changed: "+path)
                continue
            owner = owners.get(path)
            if owner is None or owner not in scope:
                raise ValueError("Cross-destination patch dependency: "+path)
            if owner != version:
                dependencies[version].add(owner)
            paths[owner].add(path)
    for owner, owned in paths.items():
        if any(p.startswith("patches/") and p not in references[owner] for p in owned):
            raise ValueError("New patch is not retained by its owning commit")
    preferred = [e["target"] for e in original if e["target"] not in completed]+completed
    ordered = _order(preferred,dependencies,completed)
    with TemporaryDirectory(prefix="ffbuild-projection-") as temp:
        env = dict(os.environ,GIT_INDEX_FILE=str(Path(temp)/"index"))
        def index(*args):
            return subprocess.check_output(["git","--no-replace-objects",*args],cwd=root,
                                           env=env,text=True,encoding="utf-8").strip()
        index("read-tree",main)
        parent = main
        introduced: set[str] = set()
        for version in ordered:
            for path in sorted(paths[version]-introduced):
                index("update-index","--add","--cacheinfo",f"100644,{blob(root,final,path)},{path}")
                introduced.add(path)
            tree = commit_sha(index("write-tree"))
            source = sources[version]["commit"]
            if git_text(root,"rev-parse",source+"^") == parent and git_text(root,"rev-parse",source+"^{tree}") == tree:
                parent = source
            else:
                parent = project_commit(root,source,parent,tree)
    commits = check_series(main,parent,scope,root)
    check_pr(scope,main,parent,root)
    if [e["target"] for e in commits] != ordered:
        raise ValueError("Projected version sequence differs")
    for version in scope:
        if version_recipe_changed(version,final,parent,root):
            raise ValueError("Projected recipe differs from repaired candidate: "+version)
    return {"destination":group["destination"],"pr":group["pr"],"scope":scope,
            "completed":completed,"base":main,"head":parent,"tree":commits[-1]["tree"],
            "commits":commits,"origins":{v:sources[v]["commit"] for v in ordered}}


def project(root: Path, workspace: dict, manifest: dict, *, repo: str,
            selected: set[str] | None = None) -> dict:
    """Reconstruct exact final PR heads, without a checkout or remote write."""
    main = commit_sha(workspace["main"])
    base,head = commit_sha(workspace["base_sha"]),commit_sha(manifest["head"])
    if manifest["base"] != base or manifest["commits"] != check_series(base,head,authorization(workspace),root):
        raise ValueError("Projection requires a verified Agent series")
    entries = {e["target"]:e for e in manifest["commits"]}
    if selected is not None and not selected <= set(entries):
        raise ValueError("Projection selection is not a subset of the Agent series")
    deliveries = []
    deferred = {}
    with TemporaryDirectory(prefix="ffbuild-projected-trees-") as temp:
        before,after = Path(temp)/"main",Path(temp)/"final"
        _tree(root,main,before)
        _tree(root,head,after)
        for group in groups(workspace,manifest,repo):
            if selected is not None:
                retained = [v for v in group["completed"] if v in selected]
                if not retained:
                    continue
                if group["pr"] and retained != group["completed"]:
                    deferred[group["destination"]] = {"versions":sorted(group["scope"]),
                        "reason":"Existing PR requires a complete approved replacement"}
                    continue
                group = dict(group,completed=retained,
                             scope=group["scope"] if group["pr"] else {v:group["scope"][v] for v in retained})
            try:
                deliveries.append(_project(root,main,head,group,entries,before,after))
            except (ValueError,KeyError,OSError,subprocess.SubprocessError) as exc:
                deferred[group["destination"]] = {"versions":sorted(group["scope"]),"reason":str(exc)}
    return {"deliveries":deliveries,"deferred":deferred}


def closed_stable_subset(root: Path, delivery: dict, accepted: set[str]) -> set[str]:
    """Remove only versions depending on rejected patch owners in a new batch."""
    if delivery["destination"] != "stable" or not accepted <= set(delivery["completed"]):
        raise ValueError("Subset must belong to the new stable delivery")
    owners: dict[str,str] = {}
    for entry in delivery["commits"]:
        for path in entry["paths"]:
            if path.startswith("patches/"):
                owners[path.removeprefix("patches/")] = entry["target"]
    deps = {}
    with TemporaryDirectory(prefix="ffbuild-approval-closure-") as temp:
        after = Path(temp)/"candidate"
        _tree(root,delivery["head"],after)
        for version in delivery["scope"]:
            cfg,_=read_spec(version,directory=after/"ffmpeg")
            deps[version] = {owners[p] for p in cfg.get("patches",[]) if p in owners}
    result = set(accepted)
    while True:
        closed = {v for v in result if deps[v] <= result}
        if closed == result:
            return closed
        result = closed


# The prior source/security review remains applicable only if its build
# control plane is unchanged. New native CI always verifies the new head.
CONTROL_PATHS=("scripts","ports","triplets",".github",".agents","pyproject.toml",
               "requirements.txt","vcpkg-configuration.json")


def project_rebase(root: Path, base: str, head: str, main: str, scope: dict,
                   *, scanner: bool=False) -> dict:
    """Reconstruct a linear sequence with identical deltas and recipe effects.

    No checkout, merge conflict resolution, candidate execution or remote
    write is permitted. A different effective recipe needs a fresh audit.
    """
    base,head,main=map(commit_sha,(base,head,main))
    if base==main:
        return {"head":head,"control":[],"recipes":[]}
    git_text(root,"merge-base","--is-ancestor",base,main)
    control=git_text(root,"diff","--name-only",base,main,"--",*CONTROL_PATHS).splitlines()
    if scanner:
        if git_text(root,"rev-list","--parents","-n","1",head).split()!=[head,base]:
            raise ValueError("Scanner proposal is not one linear commit")
        check_pr(scope,base,head,root)
        entries=[{"commit":head,"parent":base}]
    else:
        entries=check_series(base,head,scope,root)
    with TemporaryDirectory(prefix="ffbuild-refresh-") as temp:
        env=dict(os.environ,GIT_INDEX_FILE=str(Path(temp)/"index"))
        def index_git(*args, data=None):
            return subprocess.check_output(["git","--no-replace-objects","-c","core.hooksPath=/dev/null",*args],
                    cwd=root,env=env,input=data).decode("utf-8").strip()
        index_git("read-tree",main)
        parent=main
        for entry in entries:
            patch=source_delta(root,entry["parent"],entry["commit"])
            index_git("apply","--cached","--binary","--check","-",data=patch)
            index_git("apply","--cached","--binary","-",data=patch)
            tree=index_git("write-tree")
            rebased=project_commit(root,entry["commit"],parent,tree)
            if source_delta(root,parent,rebased)!=patch:
                raise ValueError("Rebased commit delta differs from approved bytes")
            parent=rebased
    check_pr(scope,main,parent,root)
    if not scanner:
        fresh=check_series(main,parent,scope,root)
        if [(e["target"],e["delta_sha256"]) for e in fresh]!=[
                (e["target"],e["delta_sha256"]) for e in entries]:
            raise ValueError("Rebased commit sequence differs from approved deltas")
    changed=[v for v in sorted(scope) if version_recipe_changed(v,head,parent,root)]
    return {"head":parent,"control":control,"recipes":changed}


def rebase_exact(root: Path, base: str, head: str, main: str, scope: dict,
                 *, scanner: bool=False) -> str:
    projected=project_rebase(root,base,head,main,scope,scanner=scanner)
    if projected["control"]:
        raise ValueError("Trusted build or review contract changed; fresh audit required")
    if projected["recipes"]:
        raise ValueError("Rebased effective recipe differs; fresh audit required")
    return projected["head"]

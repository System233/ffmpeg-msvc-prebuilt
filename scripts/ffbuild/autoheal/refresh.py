"""Deterministic, byte-identical rebasing of an approved PR onto current main."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import github

from . import audit, series, delivery
from ..identity import commit_sha, file_sha256
from .projection import project_commit
from .scope import check_pr, check_series, version_recipe_changed
from ..release_trigger import automatic_pr
from ..spec import read_spec
from .scope import _tree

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
    series.git(root,"merge-base","--is-ancestor",base,main)
    control=series.git(root,"diff","--name-only",base,main,"--",*CONTROL_PATHS).splitlines()
    if scanner:
        if series.git(root,"rev-list","--parents","-n","1",head).split()!=[head,base]:
            raise ValueError("Scanner proposal is not one linear commit")
        check_pr(scope,base,head,root)
        entries=[{"commit":head,"parent":base}]
    else:
        entries=check_series(base,head,scope,root)
    from .audit import delta
    with TemporaryDirectory(prefix="ffbuild-refresh-") as temp:
        env=dict(os.environ,GIT_INDEX_FILE=str(Path(temp)/"index"))
        def git(*args, data=None):
            return subprocess.check_output(["git","--no-replace-objects","-c","core.hooksPath=/dev/null",*args],
                    cwd=root,env=env,input=data).decode("utf-8").strip()
        git("read-tree",main)
        parent=main
        for entry in entries:
            patch=delta(root,entry["parent"],entry["commit"])
            git("apply","--cached","--binary","--check","-",data=patch)
            git("apply","--cached","--binary","-",data=patch)
            tree=git("write-tree")
            rebased=project_commit(root,entry["commit"],parent,tree)
            if delta(root,parent,rebased)!=patch:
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


def _candidate(root: Path, main: str, pr: dict) -> dict | None:
    scope=automatic_pr(pr,github.repository())
    if not scope or pr.get("state")!="open" or pr["base"]["sha"]!=main:
        return None
    head=commit_sha(pr["head"]["sha"])
    series.git(root,"fetch","--no-tags","origin",head)
    base=series.git(root,"merge-base",main,head)
    if base==main:
        return None
    approval=delivery.approved_for_pr(pr,root)
    scanner=approval is None
    if scanner and not delivery._scanner_proposal(pr,scope,root,main):
        return None
    projected=project_rebase(root,base,head,main,scope,scanner=scanner)
    updated=projected["head"]
    if updated==head:
        return None
    changed=bool(projected["control"] or projected["recipes"])
    if scanner and changed:
        raise ValueError("Scanner proposal has changed inputs; regenerate from its trusted source")
    previous=None
    if approval:
        old_record,old_group=approval
        previous={"kind":old_record["kind"],"run":old_record["audit_run"],
                  "attempt":old_record["audit_attempt"],"head":head}
    identity={"pr":pr["number"],"base":main,"old":head,"head":updated,
              "branch":pr["head"]["ref"],"scope":scope,"previous":previous,
              "control":projected["control"],"recipes":projected["recipes"]}
    if not changed:
        return {"identity":identity,"delivery":None,"snapshots":{}}
    # No new repair bytes are allowed. The projected commits are the original
    # Agent's exact deltas, authorship and messages on a new trusted parent.
    commits=check_series(main,updated,scope,root)
    if {e["target"] for e in commits}!=set(scope):
        raise ValueError("Refresh does not cover every authorized version")
    original=check_series(base,head,scope,root)
    # Ensure even new-version proposals preserve the original upstream pin.
    with TemporaryDirectory(prefix="ffbuild-refresh-source-") as temp:
        old,new=Path(temp)/"old",Path(temp)/"new"
        _tree(root,head,old)
        _tree(root,updated,new)
        for v in scope:
            before=read_spec(v,directory=old/"ffmpeg")[0].get("source")
            after=read_spec(v,directory=new/"ffmpeg")[0].get("source")
            if before!=after:
                raise ValueError("Refresh changes pinned upstream source")
    recorded={"number":pr["number"],"head":{"sha":head,"ref":pr["head"]["ref"]},
              "base":{"sha":main,"ref":"main"},"body":pr.get("body") or ""}
    if len(recorded["body"].encode("utf-8"))>128*1024:
        raise ValueError("Prior proposal body exceeds review budget")
    group={"destination":f"pr-{pr['number']}","pr":recorded,
           "scope":scope,"completed":sorted(scope),"base":main,"head":updated,
           "tree":commits[-1]["tree"],"commits":commits,
           "origins":{e["target"]:e["commit"] for e in original}}
    snapshots={v:old_record["binding"]["source_snapshots"].get(v,{}) for v in scope}
    if "master" in scope:
        from ..release_trigger import snapshot
        snapshot({k:snapshots["master"][k] for k in ("ref","commit","sha512")})
    return {"identity":identity,"delivery":group,"snapshots":snapshots,
            "previous_reviews":old_group["reviews"]}


def candidates(root: Path, main: str) -> tuple[list[dict],list[dict]]:
    from .collect import discover
    if series.git(root,"rev-parse","HEAD")!=main or delivery.main_head()!=main:
        raise ValueError("Refresh requires the exact current main checkout")
    _,_,proposals=discover()
    result=[]
    rejected=[]
    for _,pr in proposals:
        try:
            item=_candidate(root,main,pr)
            if item is not None:
                result.append(item)
        except (ValueError,KeyError,OSError,RuntimeError,subprocess.SubprocessError) as exc:
            rejected.append({"destination":f"pr-{pr['number']}","reason":audit.redact(str(exc))[:2000]})
    return sorted(result,key=lambda x:x["identity"]["pr"]),rejected


def _review(root: Path, candidate: dict, config) -> list[dict]:
    group=candidate["delivery"]
    identity=candidate["identity"]
    control_diff=b""
    if identity["control"]:
        old_base=series.git(root,"merge-base",group["base"],identity["old"])
        control_diff=subprocess.check_output(
            ["git","--no-replace-objects","diff","--no-ext-diff","--no-color",
             old_base,group["base"],"--",*CONTROL_PATHS],cwd=root)
        if len(control_diff)>512*1024:
            raise ValueError("Changed control-plane review context exceeds budget")
    workspace={"main":group["base"],"targets":{
        v:{"target_yaml":v,"source_snapshot":candidate["snapshots"][v],
           # A new version has no declaration in main; its last approved
           # declaration is the source-contract baseline, not an invented one.
           "baseline_commit":identity["old"] if group["scope"][v] else group["base"],
           "diagnostics":[],"successful":[]}
        for v in group["scope"]},
        "review_context":{"kind":"refresh","prior_approval":identity["previous"],
                          "changed_recipes":identity["recipes"],
                          "changed_control_paths":identity["control"],
                          "trusted_control_diff":control_diff.decode("utf-8"),
                          "prior_reviews":candidate["previous_reviews"],
                          "new_native_feedback":"none; full PR acceptance required"}}
    return audit._review_group(root,workspace,group,{"completed":{}},
        "Previously approved byte-identical commit deltas on a new trusted main. "
        "Do not represent previous local feedback as current native validation.",
        config,None)


def review_current(root: Path, output: Path) -> dict:
    """Read-only refresh preparation, with fresh independent review when needed."""
    main=delivery.main_head()
    pending,rejected=candidates(root,main)
    exact=[]
    approved=[]
    selected=[]
    snapshots={}
    config=None
    for candidate in pending:
        identity=candidate["identity"]
        group=candidate["delivery"]
        if group is None:
            exact.append(identity)
            selected.append(identity)
            continue
        try:
            if config is None:
                config=audit.api_config(audit=True)
            reviews=_review(root,candidate,config)
            if audit._approved(group,reviews):
                approved.append({"delivery":group,"reviews":reviews})
                selected.append(identity)
                snapshots.update(candidate["snapshots"])
            else:
                rejected.append({"destination":group["destination"],"versions":sorted(group["scope"]),
                                 "reason":"Changed context was not independently approved","reviews":reviews})
        except (ValueError,KeyError,OSError,RuntimeError,subprocess.SubprocessError) as exc:
            rejected.append({"destination":group["destination"],"reason":audit.redact(str(exc))[:2000]})
    if delivery.main_head()!=main:
        raise ValueError("Main moved during refresh review")
    record={"schema":1,"kind":"refresh","audit_run":int(os.environ.get("GITHUB_RUN_ID","0")),
            "audit_attempt":int(os.environ.get("GITHUB_RUN_ATTEMPT","0")),
            "model":config.model if config else None,
            "binding":{"main":main,"refresh":selected,"source_snapshots":snapshots},
            "exact":exact,"approved":approved,"rejected":rejected}
    audit.write_record(output,record)
    return record


def verify_current(root: Path, output: Path, digest: str) -> dict:
    """Reconstruct selected refreshes on a clean trusted runner, without a model."""
    file=output/"audit.json"
    if file_sha256(file,audit.MAX_RECORD)!=digest:
        raise ValueError("Refresh audit differs from trusted digest")
    record=json.loads(audit.bounded(file,audit.MAX_RECORD))
    if record.get("schema")!=1 or record.get("kind")!="refresh":
        raise ValueError("Invalid refresh audit contract")
    if os.environ.get("GITHUB_ACTIONS")=="true" and (
            record["audit_run"]!=int(os.environ["GITHUB_RUN_ID"])
            or record["audit_attempt"]!=int(os.environ["FFBUILD_REFRESH_ATTEMPT"])):
        raise ValueError("Refresh audit belongs to another workflow attempt")
    main=commit_sha(record["binding"]["main"])
    pending,_=candidates(root,main)
    by_pr={c["identity"]["pr"]:c for c in pending}
    selected=[]
    snapshots={}
    for identity in record["exact"]:
        item=by_pr.get(identity["pr"])
        if not item or item["identity"]!=identity or item["delivery"] is not None:
            raise ValueError("Exact refresh changed after review")
        selected.append(identity)
    for group in record["approved"]:
        d=group["delivery"]
        item=by_pr.get(d["pr"]["number"])
        if (not item or item["delivery"]!=d or not record.get("model")
                or not audit._approved(d,group["reviews"])):
            raise ValueError("Refresh approval differs from exact reconstructed series")
        selected.append(item["identity"])
        snapshots.update(item["snapshots"])
    if len({i["pr"] for i in selected})!=len(selected):
        raise ValueError("Duplicate refresh proposal")
    if (sorted(selected,key=lambda x:x["pr"])!=record["binding"]["refresh"]
            or snapshots!=record["binding"]["source_snapshots"]):
        raise ValueError("Refresh record binding differs")
    return record


def deliver_current(root: Path, output: Path, digest: str) -> None:
    record=verify_current(root,output,digest)
    if not record["binding"]["refresh"]:
        return
    token=os.environ.get("FFBUILD_REFRESH_TOKEN")
    if not token:
        raise ValueError("Missing trusted refresh writer credentials")
    main=record["binding"]["main"]
    env={**os.environ,"GH_TOKEN":token}
    delivery.run("gh","auth","setup-git",env=env)
    for item in record["exact"]:
        current=github.api(f"repos/{github.repository()}/pulls/{item['pr']}")
        if (delivery.main_head()!=main or current.get("state")!="open"
                or current["head"]["sha"]!=item["old"] or current["head"]["ref"]!=item["branch"]
                or current["base"]["sha"]!=main or automatic_pr(current,github.repository())!=item["scope"]
                or delivery._remote_head(root,item["branch"])!=item["old"]):
            raise ValueError("PR or main moved before refresh")
        ref="refs/heads/"+item["branch"]
        series.git(root,"check-ref-format",ref)
        delivery.run("git","-c","core.hooksPath=/dev/null","push",
                     f"--force-with-lease={ref}:{item['old']}","origin",f"{item['head']}:{ref}",
                     cwd=root,env=env)
        print(f"PR #{item['pr']} refreshed; independent incremental Validate required.")
    # The same exact-commit writer handles freshly reviewed destinations. It
    # receives write credentials only after the independent read-only gate.
    prior=os.environ.get("GH_TOKEN")
    os.environ["GH_TOKEN"]=token
    try:
        for group in record["approved"]:
            delivery._deliver_group(root,group,record)
    finally:
        if prior is None:
            os.environ.pop("GH_TOKEN",None)
        else:
            os.environ["GH_TOKEN"]=prior

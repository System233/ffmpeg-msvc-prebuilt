"""Resolve the exact accepted Master source after a repair PR is merged."""
from __future__ import annotations

import subprocess
from pathlib import Path

from . import github, series
from .models import commit_sha
from .scope import version_recipe_changed
from ..release_trigger import automatic_pr, snapshot


def merged_pin(repository_commit: str, *, root: Path, state=None) -> dict | None:
    """Find the PR introducing the current Master declaration on main.

    An ordinary maintainer change has no repair pin. A recognized merged
    repair must have the matching independently accepted Plan: missing
    evidence is an error, never a request to silently fetch another HEAD.
    """
    head = commit_sha(repository_commit)
    changed = series.git(root,"log","-1","--first-parent","--format=%H",head,"--","ffmpeg/master.yaml")
    if not changed:
        return None
    changed = commit_sha(changed)
    if state is not None:
        from ..identity import record_release_tag
        latest=state.latest_release({"yaml":"master","channel":"master","version":"master"})
        if latest:
            tag=record_release_tag(latest["variants"][0])
            try:
                published=commit_sha(series.git(root,"rev-parse",f"refs/tags/{tag}^{{commit}}"))
                series.git(root,"merge-base","--is-ancestor",changed,published)
                series.git(root,"merge-base","--is-ancestor",published,head)
            except (ValueError,subprocess.SubprocessError):
                pass
            else:
                # The repaired declaration has already been published. A
                # later control-plane change does not resurrect an old pin.
                return None
    repo = github.repository()
    related = github.collection(f"repos/{repo}/commits/{changed}/pulls","pulls")
    proposals = []
    for item in related:
        if item.get("state")!="closed" or automatic_pr(item,repo) != {"master":False}:
            continue
        pr = github.api(f"repos/{repo}/pulls/{int(item['number'])}")
        if (pr.get("merged") is True and automatic_pr(pr,repo)=={"master":False}
                and commit_sha(pr["merge_commit_sha"])==changed):
            proposals.append(pr)
    if not proposals:
        return None
    if len(proposals)!=1:
        raise ValueError("Ambiguous merged Master repair")
    pr=proposals[0]
    if version_recipe_changed("master",changed,head,root):
        # An intervening change to an inherited recipe or referenced patch is
        # a different recipe and follows the ordinary source-resolution path.
        return None
    from .delivery import approved_for_pr
    from .collect import _runs, read_plans, VALIDATE
    from ..worker_reuse import trusted_pr_run, pr_plan_commit
    approval=approved_for_pr(pr,root)
    if approval is None:
        raise ValueError("Merged Master repair lacks independent approval")
    record, group=approval
    pin=snapshot({k:record["binding"]["source_snapshots"]["master"][k]
                  for k in ("ref","commit","sha512")})
    # Rebase merge may replace the Git commit ID, never its accepted recipe.
    source_head=commit_sha(pr["head"]["sha"])
    base=group["delivery"]["base"]
    if series.git(root,"rev-parse",changed+"^")!=base:
        # A deterministic refreshed head is accepted only through the same
        # validated linear parent relationship.
        base=series.git(root,"rev-parse",source_head+"^")
        if series.git(root,"rev-parse",changed+"^")!=base:
            raise ValueError("Merged Master commit parent differs from accepted proposal")
    if series.git(root,"rev-parse",changed+"^{tree}")!=series.git(root,"rev-parse",source_head+"^{tree}"):
        raise ValueError("Merged Master tree differs from accepted proposal")
    runs=_runs(VALIDATE,event="pull_request",head_sha=source_head)
    matching=[r for r in runs if r.get("head_sha")==source_head
              and any(p.get("number")==pr["number"] for p in r.get("pull_requests",[]))]
    if not matching:
        raise ValueError("Merged Master repair has no acceptance run")
    run=matching[0]
    authority=trusted_pr_run(run)
    if not authority or run.get("conclusion")!="success" or authority[0]["number"]!=pr["number"]:
        raise ValueError("Master repair acceptance is not a trusted successful PR run")
    _,attempt,jobs,_=github.run_data(int(run["id"]),int(run["run_attempt"]))
    final=[j for j in jobs if j.get("name")=="all-checks-passed" and j.get("conclusion")=="success"]
    if attempt!=int(run["run_attempt"]) or len(final)!=1 or not any(
            s.get("name")=="Verify complete acceptance matrix" and s.get("conclusion")=="success"
            for s in final[0].get("steps",[])):
        raise ValueError("Master repair has no completed independent matrix")
    loaded=read_plans(run)
    if loaded is None or loaded[5] or set(loaded[3])!={"master"}:
        raise ValueError("Merged Master repair Plan is unavailable")
    plan=loaded[3]["master"]
    request=plan["request"]
    merge=pr_plan_commit(run,authority,request)
    if (request["pr_base"]!=base or request["pr_head"]!=source_head
            or series.git(root,"rev-parse",merge+"^{tree}")!=series.git(root,"rev-parse",changed+"^{tree}")
            or snapshot({k:request[k] for k in pin})!=pin):
        raise ValueError("Master repair Plan differs from merged approved tree or source")
    for row in plan["required"]:
        if row["source_pin"]!={"repository":"ffmpeg/ffmpeg","ref":pin["commit"],"sha512":pin["sha512"]}:
            raise ValueError("Accepted Master worker pin differs from approved source")
    return pin

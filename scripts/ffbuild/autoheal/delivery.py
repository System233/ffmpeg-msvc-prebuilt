"""Deliver exactly the independently reviewed PR heads.

Only this trusted writer receives a GitHub App token. The candidate objects
are imported and checked without checkout, execution or a new commit.
"""
from __future__ import annotations

import json
import html
import subprocess
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from . import github, series, audit
from .models import commit_sha
from .scope import check_series
from ..release_trigger import automatic_pr, ensure_label, snapshot


def run(*command: str, cwd: Path | None = None, env: dict | None = None) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"{command[0]} failed: {result.stderr[-1000:]}")
    return result.stdout.strip()


def public_text(text: str) -> str:
    # Reports are evidence, not executable Markdown or notification commands.
    return html.escape(text, quote=False).replace("@", "&#64;").replace("[", "&#91;").replace("]", "&#93;").replace(chr(96), "&#96;")


def main_head() -> str:
    return commit_sha(github.api(f"repos/{github.repository()}/git/ref/heads/main")["object"]["sha"])


def branch_for(delivery: dict, record: dict) -> str:
    if delivery["pr"]:
        return delivery["pr"]["head"]["ref"]
    run_id, attempt = record["audit_run"], record["audit_attempt"]
    if type(run_id) is not int or run_id <= 0 or type(attempt) is not int or attempt <= 0:
        raise ValueError("Invalid audit producer")
    kind = "master" if delivery["destination"] == "master" else "batch"
    return f"autoheal/{kind}/{run_id:016x}" + (f"-r{attempt}" if attempt > 1 else "")


def approval_url(record: dict) -> str:
    return (f"https://github.com/{github.repository()}/actions/runs/"
            f"{record['audit_run']}/attempts/{record['audit_attempt']}")


def body_for(group: dict, record: dict) -> str:
    label="Independent refresh audit" if record["kind"]=="refresh" else "Independent audit"
    lines=["## Repair","", "Agent-authored commit series; full PR CI is required.","",
           "## Independent security audit","",
           f"[{label}]({approval_url(record)})",""]
    for review in group["reviews"]:
        lines.extend([f"### FFmpeg {review['target']}","",public_text(review["verdict"]["summary"]),""])
    return "\n".join(lines)


def _remote_head(root: Path, branch: str) -> str | None:
    ref="refs/heads/"+branch
    lines=series.git(root,"ls-remote","origin",ref).split()
    if not lines:
        return None
    if len(lines)!=2 or lines[1]!=ref:
        raise ValueError("Unexpected remote branch identity")
    return commit_sha(lines[0])


def _current_owner(delivery: dict, branch: str) -> dict | None:
    scope=delivery["scope"]
    repo=github.repository()
    owners=[]
    for pr in github.collection(f"repos/{repo}/pulls?state=open&base=main","pulls"):
        selected=automatic_pr(pr,repo)
        if selected and set(selected).intersection(scope):
            owners.append(pr)
    recorded=delivery["pr"]
    if recorded is not None:
        if len(owners)!=1 or owners[0]["number"]!=recorded["number"]:
            raise ValueError("PR ownership changed after audit")
        current=github.api(f"repos/{repo}/pulls/{recorded['number']}")
        if (current.get("state")!="open" or automatic_pr(current,repo)!=scope
                or current["head"]["ref"]!=branch
                or current["head"]["sha"] not in (recorded["head"]["sha"],delivery["head"])
                or current["base"]["sha"]!=delivery["base"]):
            raise ValueError("PR moved or lost authorization after audit")
        return current
    if not owners:
        return None
    if len(owners)==1 and (owners[0]["head"]["ref"]==branch and
            owners[0]["head"]["sha"]==delivery["head"] and automatic_pr(owners[0],repo)==scope):
        return owners[0]
    raise ValueError("Another PR now owns an approved version")


def _deliver_group(root: Path, group: dict, record: dict) -> None:
    delivery=group["delivery"]
    base,head=commit_sha(delivery["base"]),commit_sha(delivery["head"])
    if base!=main_head():
        raise ValueError("Main moved after audit; recollect")
    if (check_series(base,head,delivery["scope"],root)!=delivery["commits"]
            or not audit._approved(delivery,group["reviews"])):
        raise ValueError("Delivery does not match independently approved commits")
    branch=branch_for(delivery,record)
    series.git(root,"check-ref-format","refs/heads/"+branch)
    pr=_current_owner(delivery,branch)
    remote=_remote_head(root,branch)
    expected=delivery["pr"]["head"]["sha"] if delivery["pr"] else None
    if remote not in (expected,head) or (pr and pr["head"]["sha"]!=remote):
        raise ValueError("Remote branch differs from exact leased head")
    if pr and remote==head:
        print("[Delivery] Exact approved PR head already present.")
        return
    with TemporaryDirectory(prefix="ffbuild-series-deliver-") as temp:
        file=Path(temp)/"body.md"
        file.write_text(body_for(group,record),encoding="utf-8")
        # The audit URL is a locator, not authorization. Set it before a new
        # synchronize event so Master validation can resolve its pinned source.
        if pr:
            run("gh","pr","edit",str(pr["number"]),"--repo",github.repository(),"--body-file",str(file))
        else:
            labels=[ensure_label(v) for v in sorted(delivery["scope"])]
        if main_head()!=base or _remote_head(root,branch)!=remote:
            raise ValueError("Main or proposal moved before delivery")
        if remote!=head:
            ref="refs/heads/"+branch
            series.git(root,"push",f"--force-with-lease={ref}:{remote or ''}","origin",f"{head}:{ref}")
        if not pr:
            title=delivery["commits"][0]["subject"] if len(delivery["scope"])==1 else (
                "Repair FFmpeg "+", ".join(sorted(delivery["scope"])))
            args=["gh","pr","create","--repo",github.repository(),"--base","main",
                  "--head",branch,"--title",title,"--body-file",str(file)]
            for label in labels:
                args.extend(["--label",label])
            run(*args)
    print("[Delivery] Exact approved head submitted; full independent PR CI pending.")


def deliver(root: Path, workspace: dict, candidate: Path, output: Path, *, expected_digest: str) -> None:
    record=audit.verify(root,workspace,candidate,output,repo=github.repository(),expected_digest=expected_digest)
    if not record["approved"]:
        return
    if main_head()!=workspace["main"]:
        raise ValueError("Main moved before delivery")
    run("gh","auth","setup-git")
    for group in record["approved"]:
        _deliver_group(root,group,record)


def approved_for_pr(pr: dict, root: Path, *, _seen: frozenset= frozenset()) -> tuple[dict,dict] | None:
    """Find the named trusted audit artifact and verify the exact current PR head.

    PR text only locates a workflow. It cannot authorize a candidate.
    """
    repo=github.repository()
    scope=automatic_pr(pr,repo)
    if not scope:
        return None
    pattern=r"\[(Independent (?:refresh )?audit)\]\(https://github\.com/"+re.escape(repo)+r"/actions/runs/([1-9]\d*)/attempts/([1-9]\d*)\)"
    refs=re.findall(pattern,pr.get("body") or "")
    if len(refs)!=1:
        return None
    label,run_value,attempt_value=refs[0]
    run_id,attempt=int(run_value),int(attempt_value)
    kind="refresh" if label=="Independent refresh audit" else "repair"
    locator=(kind,run_id,attempt)
    if locator in _seen or len(_seen)>=16:
        raise ValueError("Cyclic or oversized audit delivery history")
    producer_name="refresh-audit" if kind=="refresh" else "audit"
    workflow,actual,jobs,artifacts=github.run_data(run_id,attempt,allow_active=True)
    producers=[j for j in jobs if j.get("name")==producer_name and j.get("conclusion")=="success"]
    if (actual!=attempt or workflow.get("path")!=".github/workflows/auto-heal.yml"
            or workflow.get("head_branch")!="main"
            or workflow.get("event") not in ("workflow_run","workflow_dispatch","schedule")
            or (workflow.get("head_repository") or {}).get("full_name","").lower()!=repo.lower()
            or (workflow.get("repository") or {}).get("full_name","").lower()!=repo.lower()
            or len(producers)!=1 or not producers[0].get("started_at")):
        raise ValueError("Untrusted independent audit producer")
    name=f"autoheal-refresh-audit-a{attempt}" if kind=="refresh" else f"autoheal-audit-a{attempt}"
    matches=[a for a in artifacts if a.get("name")==name and not a.get("expired")]
    if len(matches)!=1 or matches[0].get("created_at","")<producers[0]["started_at"]:
        raise ValueError("Missing exact independent audit artifact")
    from ..acceptance import artifact_identity
    artifact_identity(matches[0])
    with TemporaryDirectory(prefix="ffbuild-series-approval-") as temp:
        directory=Path(temp)
        github.download_artifact(run_id,name,directory)
        record=json.loads(audit.bounded(directory/"audit.json",audit.MAX_RECORD))
    if (record.get("schema")!=1 or record.get("kind")!=kind or record.get("audit_run")!=run_id or record.get("audit_attempt")!=attempt
            or not record.get("model")):
        raise ValueError("Invalid independent audit provenance")
    head=commit_sha(pr["head"]["sha"])
    approved=[g for g in record["approved"] if g["delivery"]["scope"]==scope
              and branch_for(g["delivery"],record)==pr["head"]["ref"]]
    if len(approved)!=1:
        raise ValueError("PR head is not the independently approved commit series")
    group=approved[0]
    delivery=group["delivery"]
    base=commit_sha(delivery["base"])
    if delivery["pr"] and delivery["pr"]["number"]!=pr["number"]:
        raise ValueError("Audit belongs to another existing PR")
    original=commit_sha(delivery["head"])
    series.git(root,"fetch","--no-tags","origin",base,original)
    series.git(root,"merge-base","--is-ancestor",base,"origin/main")
    if (record["binding"]["main"]!=base or
            check_series(base,original,scope,root)!=delivery["commits"]
            or not audit._approved(delivery,group["reviews"])):
        raise ValueError("Independent approval differs from Git commit series")
    if head!=original:
        # Body is updated before the leased push to make the pinned Master
        # source available to synchronize CI. An interrupted push may leave
        # the old head with the new locator; authenticate the exact recorded
        # predecessor instead of losing its existing approval.
        previous=delivery.get("pr")
        if previous and previous["head"]["sha"]==head:
            return approved_for_pr(dict(pr,body=previous.get("body") or ""),root,
                                   _seen=_seen|{locator})
        try:
            from .refresh import rebase_exact
            series.git(root,"fetch","--no-tags","origin",head)
            count=len(delivery["commits"])
            actual_base=series.git(root,"rev-parse",f"{head}~{count}")
            series.git(root,"merge-base","--is-ancestor",actual_base,"origin/main")
            if rebase_exact(root,base,original,actual_base,scope)!=head:
                raise ValueError("Unexpected projected head")
        except (ValueError,KeyError,OSError,subprocess.SubprocessError) as exc:
            raise ValueError("PR head is not the independently approved commit series or its exact refresh") from exc
    return record,group


def master_pin(pr: dict, root: Path) -> dict | None:
    approved=approved_for_pr(pr,root)
    if approved is None:
        return None
    record,group=approved
    if group["delivery"]["scope"]!={"master":False}:
        raise ValueError("Expected an independently approved Master proposal")
    request=record["binding"]["source_snapshots"]["master"]
    return snapshot({k:request[k] for k in ("ref","commit","sha512")})

def _strict_merge_protection() -> bool:
    """Do not merge across a base race unless GitHub itself enforces strict CI."""
    repo=github.repository()
    try:
        rules=github.api(f"repos/{repo}/branches/main/protection")
        settings=github.api(f"repos/{repo}")
        checks=rules.get("required_status_checks") or {}
        review=rules.get("required_pull_request_reviews") or {}
        required=checks.get("checks") or []
        bypass=review.get("bypass_pull_request_allowances") or {}
        if (settings.get("allow_rebase_merge") is True and checks.get("strict") is True
                and (rules.get("enforce_admins") or {}).get("enabled") is True
                and any(c.get("context")=="all-checks-passed" and c.get("app_id")==15368 for c in required)
                and not any(bypass.values())):
            return True
    except (RuntimeError,ValueError,KeyError):
        pass
    print("::warning::Automatic merge requires readable strict main protection, GitHub Actions all-checks-passed, no bypass and rebase enabled.")
    return False


def _scanner_proposal(pr: dict, scope: dict, root: Path, main: str) -> bool:
    """An untouched scanner proposal is independently reproducible, not a repair."""
    if len(scope)!=1 or not next(iter(scope.values())):
        return False
    version=next(iter(scope))
    head=commit_sha(pr["head"]["sha"])
    if len(series.git(root,"rev-list",f"{main}..{head}").splitlines())!=1:
        return False
    message=series.git(root,"show","-s","--format=%B",head)
    from ..updates import proposal_source, _source_sha512, _recover_proposal
    try:
        proposal_source(version,message)
    except ValueError:
        return False
    remote=f"{head} refs/heads/{pr['head']['ref']}"
    _recover_proposal(version,pr["head"]["ref"],remote,main,_source_sha512(version))
    return True


def _accepted_pr(run: dict, pr: dict, main: str, root: Path) -> dict | None:
    from .collect import pr_authorized, read_plans, authorize_pr_plan
    scope=pr_authorized(run,pr,main)
    if not scope or run.get("conclusion")!="success":
        return None
    run_id,attempt=int(run["id"]),int(run["run_attempt"])
    actual,number,jobs,_=github.run_data(run_id,attempt)
    if (actual.get("run_attempt")!=attempt or number!=attempt or actual.get("conclusion")!="success"
            or actual.get("head_sha")!=pr["head"]["sha"]):
        return None
    final=[j for j in jobs if j.get("name")=="all-checks-passed"]
    if (len(final)!=1 or final[0].get("conclusion")!="success" or
            not any(s.get("name")=="Verify complete acceptance matrix" and s.get("conclusion")=="success"
                    for s in final[0].get("steps",[]))):
        return None
    loaded=read_plans(actual)
    if loaded is None:
        return None
    generation,_,_,plans,_,problems=loaded
    if problems or set(plans)!=set(scope):
        return None
    if not all(authorize_pr_plan(actual,pr,plan,main,scope) for plan in plans.values()):
        return None
    head=commit_sha(pr["head"]["sha"])
    # Strict protection requires a current linear branch; stale candidates
    # must be refreshed/revalidated instead of asking GitHub to bypass CI.
    import subprocess
    if subprocess.run(["git","merge-base","--is-ancestor",main,head],cwd=root,
                      stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
        return None
    approval=approved_for_pr(pr,root)
    if approval is None and not _scanner_proposal(pr,scope,root,main):
        return None
    if approval is not None:
        check_series(main,head,scope,root)
    return {"pr":pr["number"],"head":head,"base":main,"scope":scope,"run":run_id,"attempt":attempt}


def merge_current(*, check: bool=False, expected: dict | None=None) -> dict:
    """Find and merge one exact current accepted PR, preserving commit boundaries."""
    from .collect import discover
    root=Path.cwd()
    main=main_head()
    if series.git(root,"rev-parse","HEAD")!=main:
        raise ValueError("Merge requires the exact current main checkout")
    if not _strict_merge_protection():
        return {"ready":"false","identity":""}
    _,_,proposals=discover()
    for source_run,pr in proposals:
        if expected and pr["number"]!=expected["pr"]:
            continue
        try:
            identity=_accepted_pr(source_run,pr,main,root)
        except (ValueError,KeyError,RuntimeError,OSError) as exc:
            print("::warning::PR acceptance cannot be established: "+type(exc).__name__)
            continue
        if not identity:
            continue
        if check:
            return {"ready":"true","identity":json.dumps(identity,separators=(",",":"))}
        if identity!=expected:
            raise ValueError("Merge authorization changed after read-only gate")
        current=github.api(f"repos/{github.repository()}/pulls/{identity['pr']}")
        if (main_head()!=main or current.get("state")!="open" or
                current["head"]["sha"]!=identity["head"] or current["base"]["sha"]!=main or
                automatic_pr(current,github.repository())!=identity["scope"]):
            raise ValueError("Main or PR moved before merge")
        token=os.environ.get("FFBUILD_MERGE_TOKEN")
        if not token:
            raise ValueError("Missing trusted merge writer credentials")
        env={**os.environ,"GH_TOKEN":token}
        run("gh","pr","merge",str(identity["pr"]),"--repo",github.repository(),
            "--rebase","--match-head-commit",identity["head"],env=env)
        return {"ready":"false","identity":""}
    return {"ready":"false","identity":""}

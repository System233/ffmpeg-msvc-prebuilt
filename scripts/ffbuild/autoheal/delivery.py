"""Deliver independently audited diffs; merge only after standard PR CI."""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from . import github
from .audit import candidate_identity, read_approved_audit, validate_verdict, delta, review_base
from .models import commit_sha
from .pr_state import commits, open_repairs, repair_branch
from .repair import repair_base, require_merge_checkout, step_summary
from .scope import check_pr, check_worktree, version_recipe_changed
from ..release_trigger import automatic_pr, ensure_label

BOT = "ffmpeg-dev[bot]"


def run(*command: str, cwd: Path | None = None, env: dict | None = None) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"{command[0]} failed: {result.stderr[-1000:]}")
    return result.stdout.strip()


def git(*args: str, cwd: Path | None = None) -> str:
    return run("git", "-c", "core.hooksPath=/dev/null", *args, cwd=cwd)


def merged_tree(base: str, head: str, *, cwd: Path | None = None) -> str:
    return commit_sha(git("merge-tree", "--write-tree", commit_sha(base), commit_sha(head), cwd=cwd))


def same_build_inputs(target: str, a: str, b: str, *, cwd: Path | None = None) -> bool:
    if a == b:
        return True
    return not git("diff", "--name-only", a, b, "--",
                   "scripts", "ports", "triplets", "licenses", "schema", "tests",
                   "pyproject.toml", "requirements.txt", "vcpkg-configuration.json",
                   ".agents", ".github", cwd=cwd) and not version_recipe_changed(
                       target, a, b, cwd or Path.cwd())


def current_main() -> str:
    return commit_sha(github.api(f"repos/{github.repository()}/git/ref/heads/main")["object"]["sha"])


def current_pr(report: dict, target: str) -> dict:
    recorded = report["pr"]
    pr = github.api(f"repos/{github.repository()}/pulls/{recorded['number']}")
    selected = automatic_pr(pr, github.repository())
    if (not selected or selected[0] != target or pr.get("state") != "open"
            or pr["head"]["ref"] != recorded["head"] or pr["head"]["sha"] != recorded["head_sha"]):
        raise ValueError("PR moved, closed or lost authorization; use its latest CI")
    return pr


def public_text(text: str) -> str:
    # Reports are evidence, not executable Markdown or notification commands.
    return html.escape(text, quote=False).replace("@", "&#64;").replace("[", "&#91;").replace("]", "&#93;").replace(chr(96), "&#96;")


def report_body(record: dict, output: Path, source: dict, *, repo: str) -> str:
    url = f"https://github.com/{repo}/actions/runs/{source['run_id']}/attempts/{source['run_attempt']}"
    audit_url = f"https://github.com/{repo}/actions/runs/{record['audit_run']}/attempts/{record['audit_attempt']}"
    return (f"## Repair\n\nFailed CI: [original build]({url})\n\n"
            + public_text((output / "repair-report.md").read_text(encoding="utf-8")[:16000])
            + "\n\n## Independent security audit\n\n" + public_text(record["verdict"]["summary"])
            + f"\n\n[Audit report and repair logs]({audit_url})\n\n"
            "Candidate approved for delivery; full PR build and tests are required before merge.")


def _ensure_auto_merge(pr: dict) -> None:
    # Full CI is already complete. Merge now instead of arming an auto-merge
    # request that might execute against a different base later.
    env = dict(os.environ)
    if token := env.pop("FFBUILD_MERGE_TOKEN", None):
        env["GH_TOKEN"] = token
    run("gh", "pr", "merge", str(pr["number"]), "--repo", github.repository(),
        "--squash", "--match-head-commit", commit_sha(pr["head"]["sha"]), env=env)


def verified_merge_current(report: dict, pr: dict) -> bool:
    """Only merge a full modern CI result whose effective build inputs still match."""
    request = report["source"].get("request") or {}
    if not report.get("verified_version_ci") or not all(request.get(k) for k in
            ("repository_commit", "pr_head", "pr_base", "yaml")):
        return False
    selected = automatic_pr(pr, github.repository())
    if not selected or request["yaml"] != selected[0] or request["pr_head"] != pr["head"]["sha"]:
        return False
    tested = repair_base(report)
    current = commit_sha(github.api(f"repos/{github.repository()}/git/ref/heads/main")["object"]["sha"])
    git("fetch", "origin", current, tested)
    require_merge_checkout(report)
    if current == request["pr_base"]:
        return True
    try:
        tree = merged_tree(current, request["pr_head"])
    except RuntimeError:
        print("::warning::Current main conflicts with the validated PR; fresh validation is required.")
        return False  # merge conflict
    if not same_build_inputs(selected[0], tested, tree):
        print("::warning::Build inputs changed on main; fresh PR validation is required.")
        return False
    return True


def deliver(report: dict, yaml: str, output: Path, audit_output: Path | None = None) -> None:
    if not report.get("trusted_repair_source"):
        raise ValueError("Untrusted repair source")
    binding, manifest, patch = candidate_identity(report, yaml, output)
    if patch is None:
        return
    approved = read_approved_audit(binding, audit_output or Path("audit-output"))
    audit_run, audit_attempt = approved["audit_run"], approved["audit_attempt"]
    if type(audit_run) is not int or audit_run < 1 or type(audit_attempt) is not int or audit_attempt < 1:
        raise ValueError("Invalid audit workflow provenance")
    base = repair_base(report)
    reviewed_base = review_base(report)
    if approved["review_base"] != reviewed_base:
        raise ValueError("Audit base differs from the source build")
    source = report["source"]
    pr = current_pr(report, yaml) if report.get("pr") else None
    parent = commit_sha(pr["head"]["sha"]) if pr else base
    branch = pr["head"]["ref"] if pr else repair_branch(yaml, source["run_id"], source["run_attempt"])
    if not pr:
        request = source.get("request") or {}
        if request.get("production") is not True or request.get("yaml") != yaml or request.get("repository_commit") != base:
            raise ValueError("Repair does not refer to a production version build")
        if open_repairs(yaml):
            print("[Deliver] Another automatic PR already owns this version; use its CI.")
            return
    main = current_main()
    git("fetch", "origin", main, parent, base, reviewed_base)
    require_merge_checkout(report)
    # Credentials exist only in the trusted delivery job. Candidate content is
    # applied as inert Git data and never executed in this job.
    run("gh", "auth", "setup-git")
    remote = git("ls-remote", "origin", f"refs/heads/{branch}").split()
    if pr and (not remote or remote[0] != parent):
        raise ValueError("PR branch moved before delivery")
    if not pr and remote:
        raise ValueError("Repair branch already exists; inspect its PR instead of overwriting")
    if git("diff", "--name-only", parent, base, "--", *manifest["paths"]):
        raise ValueError("Repair paths differ between failed build and PR head")
    with tempfile.TemporaryDirectory(prefix="ffbuild-deliver-") as temp:
        workspace = Path(temp) / "candidate"
        patch_path = Path(temp) / "repair.patch"
        patch_path.write_bytes(patch)
        git("worktree", "add", "--detach", str(workspace), parent)
        try:
            git("apply", "--index", str(patch_path), cwd=workspace)
            paths = check_worktree(yaml, parent, workspace)
            if set(paths) != set(manifest["paths"]):
                raise ValueError("Delivered patch differs from audited scope")
            git("diff", "--cached", "--check", cwd=workspace)
            # Keep only two source pointers: the failed run (Master pin) and
            # the independent audit run. Reports stay in GitHub artifacts.
            git("-c", "user.name=ffmpeg-dev[bot]",
                "-c", "user.email=295689149+ffmpeg-dev[bot]@users.noreply.github.com",
                "-c", "commit.gpgsign=false", "commit", "-m", manifest["subject"],
                "-m", f"Autoheal-Source-Run: {source['run_id']}\n"
                      f"Autoheal-Source-Attempt: {source['run_attempt']}\n"
                      f"Autoheal-Audit-Run: {audit_run}\nAutoheal-Audit-Attempt: {audit_attempt}", cwd=workspace)
            head = commit_sha(git("rev-parse", "HEAD", cwd=workspace))
            reviewed = merged_tree(reviewed_base, head, cwd=workspace)
            if reviewed != binding["candidate_tree"] or hashlib.sha256(delta(workspace, reviewed_base, reviewed)).hexdigest() != approved["pr_delta_sha256"]:
                raise ValueError("Delivered source differs from audited candidate")
            check_pr(yaml, main, head, workspace, allow_new=bool(pr and pr["head"]["ref"].startswith("auto/ffmpeg-")))
            if not same_build_inputs(yaml, reviewed, merged_tree(main, head, cwd=workspace), cwd=workspace):
                raise ValueError("Main build inputs changed; obtain a fresh CI failure before repair")
            # A normal fast-forward push rejects a concurrently moved branch.
            git("push", "origin", f"HEAD:refs/heads/{branch}", cwd=workspace)
        finally:
            git("worktree", "remove", "--force", str(workspace))
    body = report_body(approved, output, source, repo=github.repository())
    if pr:
        try:
            run("gh", "pr", "comment", str(pr["number"]), "--repo", github.repository(), "--body", body)
        except RuntimeError:
            print("::warning::Repair pushed, but the explanatory PR comment could not be published. See CI artifacts.")
    else:
        with tempfile.TemporaryDirectory(prefix="ffbuild-pr-") as temp:
            file = Path(temp) / "body.md"
            file.write_text(body, encoding="utf-8")
            run("gh", "pr", "create", "--repo", github.repository(), "--base", "main",
                "--head", branch, "--title", manifest["subject"], "--body-file", str(file),
                "--label", ensure_label(yaml))
    print("[Deliver] Candidate submitted; standard PR CI will verify all variants.")
    step_summary(f"## Delivery: FFmpeg {yaml}\n\nAudited patch submitted. Awaiting full PR CI.")


def approved_pr(report: dict, pr: dict, target: str) -> bool:
    """Verify the latest approval, not a linear chain of historical rounds.

    Main merge commits are harmless when the exact audited PR delta and build
    inputs are unchanged. No PR body, comment or repair-history ledger is read.
    """
    entries = commits(pr)
    ordinary = [item for item in entries if len(item.get("parents", [])) == 1]
    if not ordinary:
        return False
    last = ordinary[-1]
    message = (last.get("commit") or {}).get("message", "")
    if (last.get("author") or {}).get("login") != BOT:
        return False
    sha = commit_sha(last["sha"])
    request = report["source"]["request"]
    tested = repair_base(report)
    # An untouched scanner proposal contains only its version declaration.
    if message == f"feat(ffmpeg): propose {target} build spec":
        if len(ordinary) != 1 or not pr["head"]["ref"].startswith("auto/ffmpeg-"):
            return False
        changed = git("diff", "--name-only", request["pr_base"], tested).splitlines()
        family = ".".join(target.split(".")[:2])
        if not changed or not set(changed) <= {f"ffmpeg/{target}.yaml", f"ffmpeg/{family}.yaml"}:
            return False
        # A main sync may not introduce unaudited edits into the original proposal.
        return merged_tree(request["pr_base"], sha) == git("rev-parse", tested + "^{tree}")
    run_id = re.findall(r"(?m)^Autoheal-Audit-Run: ([1-9][0-9]*)$", message)
    attempts = re.findall(r"(?m)^Autoheal-Audit-Attempt: ([1-9][0-9]*)$", message)
    if len(run_id) != 1 or len(attempts) != 1:
        return False
    run_id, attempt = int(run_id[0]), int(attempts[0])
    workflow, _, jobs, artifacts = github.run_data(run_id, attempt, allow_active=True)
    if (workflow.get("head_branch") != "main" or workflow.get("name") not in
            {"FFmpeg Auto-Heal", "Build All", "Build Release", "Build Master"}):
        return False
    if not any(j.get("name", "").split(" / ")[-1] == "audit" and j.get("conclusion") == "success" for j in jobs):
        return False
    name = f"autoheal-audit-{target}-a{attempt}"
    if not any(item.get("name") == name and not item.get("expired") for item in artifacts):
        print("::warning::The independent audit artifact is unavailable; re-audit before merging.")
        return False
    with tempfile.TemporaryDirectory(prefix="ffbuild-approval-") as temp:
        github.download_artifact(run_id, name, Path(temp))
        record = json.loads((Path(temp) / "audit.json").read_text(encoding="utf-8"))
    if (record.get("schema") != 1 or not record.get("model") or not record.get("response_id") or
            record.get("audit_run") != run_id or record.get("audit_attempt") != attempt or
            record.get("decision") != "approve" or validate_verdict(record.get("verdict"))["decision"] != "approve"
            or record.get("binding", {}).get("yaml") != target):
        return False
    reviewed_base = commit_sha(record["review_base"])
    git("fetch", "origin", reviewed_base, sha)
    reviewed = merged_tree(reviewed_base, sha)
    return (reviewed == record["binding"]["candidate_tree"]
            and hashlib.sha256(delta(Path.cwd(), request["pr_base"], tested)).hexdigest() == record["pr_delta_sha256"]
            and same_build_inputs(target, reviewed, tested))


def merge(report: dict) -> None:
    if not report.get("verified_version_ci") or not report.get("pr"):
        return
    target = report["source"]["request"]["yaml"]
    pr = current_pr(report, target)
    if not verified_merge_current(report, pr):
        return
    git("fetch", "origin", pr["head"]["sha"])
    check_pr(target, current_main(), pr["head"]["sha"], Path.cwd(),
             allow_new=pr["head"]["ref"].startswith("auto/ffmpeg-"))
    if not approved_pr(report, pr, target):
        print("::warning::Full CI passed, but no matching independent approval for this repair. Not merging.")
        return
    if not verified_merge_current(report, pr):
        return
    _ensure_auto_merge(pr)
    step_summary(f"## Merge: FFmpeg {target}\n\nComplete PR CI passed; exact candidate merged.")

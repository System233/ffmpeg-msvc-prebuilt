"""Bind an independent audit to the exact candidate and deliver only reviewed changes."""
import argparse
import json
import os
import subprocess
from pathlib import Path

from generate import ROOT
from package import file_hash
from plan import digest
from repair import api, check_candidate, git
from pr import audit_reference, bot_proposal, branch_pulls, diff_hash, existing_master_proposal, master_pin, proposal_target, proposal_version, recipe_identity


def read_context(folder):
    return json.loads((folder / "context.json").read_text(encoding="utf-8"))


def repair_report(candidate, version):
    title, _, body = (candidate / "report.md").read_text(encoding="utf-8").strip().partition("\n")
    prefix = f"# fix({version}): "
    if not title.startswith(prefix) or not title[len(prefix):].strip() or len(title) > 122:
        raise ValueError("Repair report requires a specific conventional commit title")
    if not all(section in body.splitlines() for section in ("## Root cause", "## Changes", "## Validation")):
        raise ValueError("Repair report requires root cause, changes and validation")
    return title[2:], body.strip()


def evidence_hash(folder):
    return digest([(path.relative_to(folder).as_posix(), file_hash(path))
                   for path in sorted(folder.rglob("*")) if path.is_file()])


def approved_verdict(path):
    text = path.read_text(encoding="utf-8").strip()
    if text.startswith("\x60\x60\x60json\n") and text.endswith("\x60\x60\x60"):
        text = text[8:-3].strip()
    verdict = json.loads(text)
    if verdict.get("decision") != "approve" or not isinstance(verdict.get("summary"), str) or not verdict["summary"].strip():
        raise ValueError("Independent audit did not approve the candidate")
    if not all(isinstance(verdict.get(key), list) for key in ("findings", "limitations")):
        raise ValueError("Incomplete audit verdict")
    return verdict


def audit_markdown(verdict):
    body = "## Independent security audit\n" + verdict["summary"]
    for key in ("findings", "limitations"):
        if verdict[key]:
            body += "\n\n### " + key.title() + "\n" + "\n".join("- " + str(item) for item in verdict[key])
    return body


def approval(context, candidate, audit):
    approved_verdict(audit / "verdict.json")
    info = read_context(context)
    version = check_candidate(info, candidate)
    repair_report(candidate, version)
    return {"base": info["base"], "version": version,
            "context": evidence_hash(context), "candidate": evidence_hash(candidate),
            "patch": file_hash(candidate / "repair.patch"), "verdict": file_hash(audit / "verdict.json")}


def verify(context, candidate, audit):
    expected = json.loads((audit / "approval.json").read_text(encoding="utf-8"))
    actual = approval(context, candidate, audit)
    if actual != expected:
        raise ValueError("Candidate or audit changed after review")
    return actual


def deliver(context, candidate, audit):
    approved = verify(context, candidate, audit)
    info = read_context(context)
    base, version, proposal = approved["base"], approved["version"], info.get("proposal")
    if git("ls-remote", "origin", "refs/heads/main").split()[0] != info["main"]:
        raise ValueError("Main changed; candidate requires new review")
    branch = proposal["branch"] if proposal else f"auto/repair-{info['run']}"
    remote = git("ls-remote", "--heads", "origin", branch)
    if proposal:
        if not remote or remote.split()[0] != base:
            raise ValueError("Proposal head changed; candidate requires new review")
        repo = os.environ["GITHUB_REPOSITORY"]
        pr = api(f"repos/{repo}/pulls/{proposal['number']}")
        if (not bot_proposal(pr, repo) or pr["head"]["sha"] != base
                or pr["head"]["ref"] != branch or pr["base"]["sha"] != info["main"]
                or proposal_target(pr) != version
                or (version == "master" and master_pin(pr) != info["pin"])):
            raise ValueError("Proposal is no longer the approved open PR")
    else:
        if branch_pulls(branch) or existing_master_proposal(os.environ["GITHUB_REPOSITORY"], info["pin"]):
            print("Master repair proposal already exists")
            return
        if remote:
            git("fetch", "--no-tags", "origin", branch)
            orphan = git("rev-parse", "FETCH_HEAD")
            if orphan != remote.split()[0]:
                raise ValueError("Repair branch changed during recovery")
            parent = git("merge-base", base, orphan)
            proposal_version(parent, orphan, version)
            audit_reference(parent, orphan, version)
    subprocess.run(["gh", "auth", "setup-git"], check=True)
    git("switch", "-c", branch)
    subprocess.run(["git", "apply", "--index", str(candidate / "repair.patch")], cwd=ROOT, check=True)
    title, report = repair_report(candidate, version)
    if any(line.startswith("Repair-Audit:") for line in report.splitlines()):
        raise ValueError("Candidate report cannot declare its own audit reference")
    reference = f"{os.environ['GITHUB_RUN_ID']}/{os.environ['GITHUB_RUN_ATTEMPT']}"
    git("commit", "-m", title, "-m", report.split("\n## Validation", 1)[0].strip(),
        "-m", f"Repair-Audit: {reference}")
    head = git("rev-parse", "HEAD")
    record = {"version": version, "base": base, "main": info["main"], "head": head,
              "pin": info["pin"], "recipe": recipe_identity(head, version),
              "diff": diff_hash(info["main"], head), "approval": file_hash(audit / "approval.json"),
              "input_artifact": os.environ["INPUT_ARTIFACT"], "candidate_artifact": os.environ["CANDIDATE_ARTIFACT"]}
    body = report + "\n\n" + audit_markdown(approved_verdict(audit / "verdict.json"))
    if any(line.startswith("Master-Pin:") for line in body.splitlines()):
        raise ValueError("Candidate report cannot declare trusted source pins")
    if version == "master":
        body += "\n\nMaster-Pin: " + json.dumps(info["pin"], separators=(",", ":"))
    repo = os.environ["GITHUB_REPOSITORY"]
    run, attempt = info["run"], info["attempt"]
    body += f"\n\n## References\n- [Failed build {run}, attempt {attempt}](https://github.com/{repo}/actions/runs/{run}/attempts/{attempt})"
    body += f"\n- [Repair and independent audit](https://github.com/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}/attempts/{os.environ['GITHUB_RUN_ATTEMPT']})"
    body += "\n\nFull PR CI is required before merge."
    if proposal:
        original = "\n".join(line for line in proposal["body"].splitlines() if not line.startswith("Master-Pin:"))
        body = original + "\n\n## Subsequent repair\n" + body
    body_file = audit / "pr.md"
    body_file.write_text(body, encoding="utf-8")
    if proposal:
        subprocess.run(["gh", "pr", "edit", str(proposal["number"]), "--title", title, "--body-file", str(body_file)], check=True)
        git("push", f"--force-with-lease=refs/heads/{branch}:{base}", "origin", branch)
        url = f"https://github.com/{repo}/pull/{proposal['number']}"
    else:
        if remote:
            git("push", f"--force-with-lease=refs/heads/{branch}:{orphan}", "origin", branch)
        else:
            git("push", "-u", "origin", branch)
        label = "version:" + version
        subprocess.run(["gh", "label", "create", label, "--color", "1d76db", "--force"], check=True)
        url = subprocess.check_output(["gh", "pr", "create", "--base", "main", "--head", branch,
                                      "--label", label, "--title", title, "--body-file", str(body_file)], text=True).strip()
    record["pr"] = url
    (audit / "delivery.json").write_text(json.dumps(record, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("context", type=Path, nargs="?")
    parser.add_argument("candidate", type=Path, nargs="?")
    parser.add_argument("audit", type=Path, nargs="?")
    parser.add_argument("--review-verdict", type=Path)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--deliver", action="store_true")
    args = parser.parse_args()
    if args.review_verdict:
        print(audit_markdown(approved_verdict(args.review_verdict)))
    elif args.deliver:
        deliver(args.context, args.candidate, args.audit)
    elif args.verify:
        verify(args.context, args.candidate, args.audit)
    else:
        result = approval(args.context, args.candidate, args.audit)
        (args.audit / "approval.json").write_text(json.dumps(result, indent=2), encoding="utf-8")

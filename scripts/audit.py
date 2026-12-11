"""Bind an independent audit to the exact candidate and deliver only reviewed changes."""
import argparse
import json
import os
import subprocess
from pathlib import Path

from package import file_hash
from plan import digest
from repair import api, check_candidate, git
from pr import bot_proposal, branch_pulls, existing_master_proposal, master_pin, proposal_target, recipe_identity, commit_message, rewrite_commit, series_hash


def read_context(folder):
    return json.loads((folder / "context.json").read_text(encoding="utf-8"))


def repair_report(candidate, version):
    title, _, body = (candidate / "report.md").read_text(encoding="utf-8").strip().partition("\n")
    prefix = f"# fix({version}): "
    if not title.startswith(prefix) or not title[len(prefix):].strip() or len(title) > 122:
        raise ValueError("Repair report requires a specific PR title")
    if not all(section in body.splitlines() for section in ("## Root cause", "## Changes", "## Validation")):
        raise ValueError("Repair report requires root cause, changes and validation")
    if any(line.startswith("Repair-Audit:") for line in body.splitlines()):
        raise ValueError("Candidate report cannot declare its own audit reference")
    return title[2:], body.strip()


def evidence_hash(folder):
    return digest([(path.relative_to(folder).as_posix(), file_hash(path))
                   for path in sorted(folder.rglob("*")) if path.is_file()])


def required_checks():
    skills = Path(__file__).resolve().parents[1] / ".agents/skills"
    return [line[6:] for name in ("ffmpeg-autoheal", "ffmpeg-autoheal-audit")
            for line in (skills / name / "SKILL.md").read_text(encoding="utf-8").splitlines()
            if line.startswith("- [ ] ")]


def approved_audit(path):
    text = path.read_text(encoding="utf-8").strip()
    lines = text.splitlines()
    if lines[-1:] != ["Decision: PASS"] or sum(line.startswith("Decision:") for line in lines) != 1:
        raise ValueError("Independent audit did not approve the candidate")
    if any(line.lstrip().startswith("- [ ]") for line in lines):
        raise ValueError("Incomplete audit checklist")
    if any(lines.count("- [x] " + check) != 1 for check in required_checks()):
        raise ValueError("Incomplete audit checklist")
    return text


def approval(context, candidate, audit):
    approved_audit(audit / "audit.md")
    info = read_context(context)
    head = check_candidate(info, candidate)
    repair_report(candidate, info["version"])
    return {"base": info["base"], "version": info["version"], "head": head,
            "context": evidence_hash(context), "candidate": evidence_hash(candidate),
            "audit": file_hash(audit / "audit.md")}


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
    if proposal:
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
        if git("ls-remote", "--heads", "origin", branch):
            raise ValueError(f"Proposal branch already exists: {branch}")
    subprocess.run(["gh", "auth", "setup-git"], check=True)
    title, _, report = (candidate / "report.md").read_text(encoding="utf-8").strip().partition("\n")
    title, report = title[2:], report.strip()
    reference = os.environ["GITHUB_RUN_ID"]
    original = approved["head"]
    message = commit_message(original)
    separator = b"\n" if message.endswith(b"\n") else b"\n\n"
    head = rewrite_commit(original, git("rev-parse", original + "^{tree}"),
                          git("rev-parse", original + "^"),
                          message + separator + f"Repair-Audit: {reference}\n".encode())
    git("switch", "-c", branch, head)
    record = {"version": version, "base": base, "main": info["main"], "head": head,
              "pin": info["pin"], "recipe": recipe_identity(head, version),
              "series": series_hash(info["main"], head), "approval": file_hash(audit / "approval.json")}
    body = report + "\n\n" + (audit / "audit.md").read_text(encoding="utf-8").strip()
    if any(line.startswith("Master-Pin:") for line in body.splitlines()):
        raise ValueError("Candidate report cannot declare trusted source pins")
    if version == "master":
        body += "\n\nMaster-Pin: " + json.dumps(info["pin"], separators=(",", ":"))
    repo = os.environ["GITHUB_REPOSITORY"]
    run = info["run"]
    body += f"\n\n## References\n- [Failed build {run}](https://github.com/{repo}/actions/runs/{run})"
    body += f"\n- [Repair and independent audit](https://github.com/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']})"
    body += "\n\nFull PR CI is required before merge."
    body_file = audit / "pr.md"
    body_file.write_text(body, encoding="utf-8")
    if proposal:
        subprocess.run(["gh", "pr", "edit", str(proposal["number"]), "--title", title, "--body-file", str(body_file)], check=True)
        git("push", f"--force-with-lease=refs/heads/{branch}:{base}", "origin", branch)
        url = f"https://github.com/{repo}/pull/{proposal['number']}"
    else:
        git("push", f"--force-with-lease=refs/heads/{branch}:", "origin", branch)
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
    parser.add_argument("--review-audit", type=Path)
    parser.add_argument("--deliver", action="store_true")
    args = parser.parse_args()
    if args.review_audit:
        approved_audit(args.review_audit)
    elif args.deliver:
        deliver(args.context, args.candidate, args.audit)
    else:
        result = approval(args.context, args.candidate, args.audit)
        (args.audit / "approval.json").write_text(json.dumps(result, indent=2), encoding="utf-8")

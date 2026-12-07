"""Bind an independent audit to the exact candidate and deliver only reviewed changes."""
import argparse
import json
import os
import subprocess
from pathlib import Path

from generate import ROOT
from package import file_hash
from repair import check_candidate, git


def read_context(folder):
    return json.loads((folder / "context.json").read_text(encoding="utf-8"))


def approval(context, candidate, audit):
    text = (audit / "verdict.json").read_text(encoding="utf-8").strip()
    if text.startswith("\x60\x60\x60json\n") and text.endswith("\x60\x60\x60"):
        text = text[8:-3].strip()
    verdict = json.loads(text)
    if verdict.get("decision") != "approve" or not isinstance(verdict.get("summary"), str) or not verdict["summary"].strip():
        raise ValueError("Independent audit did not approve the candidate")
    if not all(isinstance(verdict.get(key), list) for key in ("findings", "limitations")):
        raise ValueError("Incomplete audit verdict")
    versions = check_candidate(read_context(context), candidate)
    return {"base": read_context(context)["base"], "versions": versions,
            "context": file_hash(context / "context.json"), "patch": file_hash(candidate / "repair.patch"),
            "report": file_hash(candidate / "report.md"), "verdict": file_hash(audit / "verdict.json")}


def verify(context, candidate, audit):
    expected = json.loads((audit / "approval.json").read_text(encoding="utf-8"))
    actual = approval(context, candidate, audit)
    if actual != expected:
        raise ValueError("Candidate or audit changed after review")
    return actual


def deliver(context, candidate, audit):
    approved = verify(context, candidate, audit)
    info = read_context(context)
    base, proposal = approved["base"], info.get("proposal")
    if git("ls-remote", "origin", "refs/heads/main").split()[0] != info.get("main", base):
        raise ValueError("Main changed; candidate requires new review")
    incidents = info["incidents"]
    branch = proposal["branch"] if proposal else f"auto/repair-{max(i['run'] for i in incidents)}"
    remote = git("ls-remote", "--heads", "origin", branch)
    if proposal:
        if not remote or remote.split()[0] != base:
            raise ValueError("Proposal head changed; candidate requires new review")
        pr = json.loads(subprocess.check_output(["gh", "pr", "view", str(proposal["number"]),
                        "--json", "state,headRefOid,author,baseRefName"], text=True))
        if pr["state"] != "OPEN" or pr["headRefOid"] != base or pr["author"]["login"] != "ffmpeg-dev[bot]" or pr["baseRefName"] != "main":
            raise ValueError("Proposal is no longer the approved open PR")
    elif remote:
        print(f"Repair proposal already exists: {branch}")
        return
    subprocess.run(["gh", "auth", "setup-git"], check=True)
    git("switch", "-c", branch)
    subprocess.run(["git", "apply", "--index", str(candidate / "repair.patch")], cwd=ROOT, check=True)
    git("commit", "-m", "fix(ffmpeg): repair " + ", ".join(approved["versions"]))
    verdict = json.loads((audit / "verdict.json").read_text(encoding="utf-8").strip().removeprefix("\x60\x60\x60json\n").removesuffix("\x60\x60\x60"))
    body = (candidate / "report.md").read_text(encoding="utf-8") + "\n\n## Independent audit\n" + verdict["summary"]
    for key in ("findings", "limitations"):
        if verdict[key]:
            body += "\n\n### " + key.title() + "\n" + "\n".join("- " + str(item) for item in verdict[key])
    if any(line.startswith("Master-Pin:") for line in body.splitlines()):
        raise ValueError("Candidate report cannot declare trusted source pins")
    if "master" in approved["versions"]:
        pin = next(i["pin"] for i in incidents if i["version"] == "master")
        body += "\n\nMaster-Pin: " + json.dumps(pin, separators=(",", ":"))
    body += "\n\nFull PR CI is required before merge."
    if proposal:
        original = "\n".join(line for line in proposal["body"].splitlines() if not line.startswith("Master-Pin:"))
        if "master" not in approved["versions"]:
            pins = [line for line in proposal["body"].splitlines() if line.startswith("Master-Pin:")]
            if pins:
                body += "\n\n" + pins[0]
        body = original + "\n\n## Subsequent repair\n" + body
    body_file = audit / "pr.md"
    body_file.write_text(body, encoding="utf-8")
    git("push", "-u", "origin", branch)
    if proposal:
        subprocess.run(["gh", "pr", "edit", str(proposal["number"]), "--body-file", str(body_file)], check=True)
        return
    labels = []
    for version in approved["versions"]:
        label = "version:" + version
        subprocess.run(["gh", "label", "create", label, "--color", "1d76db", "--force"], check=True)
        labels.extend(["--label", label])
    subprocess.run(["gh", "pr", "create", "--base", "main", "--head", branch, *labels,
                    "--title", "Repair FFmpeg " + ", ".join(approved["versions"]), "--body-file", str(body_file)], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("context", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("audit", type=Path)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--deliver", action="store_true")
    args = parser.parse_args()
    if args.deliver:
        deliver(args.context, args.candidate, args.audit)
    elif args.verify:
        verify(args.context, args.candidate, args.audit)
    else:
        result = approval(args.context, args.candidate, args.audit)
        (args.audit / "approval.json").write_text(json.dumps(result, indent=2), encoding="utf-8")

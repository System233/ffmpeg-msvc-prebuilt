"""Determine the version scope of a bot-owned recipe proposal from its actual diff."""
import argparse
import json
import os
import re
import subprocess
from pathlib import Path

VERSION = r"(?:master|\d+\.\d+(?:\.\d+)?)"


def scope(changes, authorized):
    if not authorized or any(not re.fullmatch(VERSION, v) for v in authorized):
        raise ValueError("Automatic PR requires explicit version labels")
    families = {v.rsplit(".", 1)[0] for v in authorized if v.count(".") == 2}
    majors = {v.split(".")[0] for v in authorized if v != "master"}
    changed_versions = set()
    for status, path, mode in changes:
        if mode != "100644":
            raise ValueError(f"Not a regular non-executable source file: {path}")
        match = re.fullmatch(r"ffmpeg/(" + VERSION + r")\.yaml", path)
        if match and status in ("A", "M"):
            version = match[1]
            if version in authorized:
                changed_versions.add(version)
                continue
            if status == "A" and version in families:
                continue
        if status == "A" and re.fullmatch(r"\d+\.x/[A-Za-z0-9._-]+\.patch", path.removeprefix("patches/")) and path.startswith("patches/"):
            if path.split("/")[1].split(".")[0] in majors or "master" in authorized:
                continue
        raise ValueError(f"Unauthorized automatic PR change: {status} {path}")
    if changed_versions != authorized:
        raise ValueError("Recipe changes do not match authorized versions")
    return sorted(authorized)


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def changes(base, head):
    result = []
    for line in git("diff", "--no-renames", "--name-status", base, head).splitlines():
        status, path = line.split("\t")
        mode = git("ls-tree", head, "--", path).split(" ", 1)[0]
        result.append((status, path, mode))
    return result


def master_pin(pr):
    matches = re.findall(r"(?m)^Master-Pin: (\{.*\})$", pr.get("body") or "")
    if len(matches) != 1:
        raise ValueError("Master repair requires one exact failed source pin")
    pin = json.loads(matches[0])
    if (set(pin) != {"version", "ref", "sha512"}
            or not re.fullmatch(r"\d+\.\d+(?:\.\d+)?(?:-[\w.-]+)?", pin["version"])
            or not re.fullmatch(r"[0-9a-f]{40}", pin["ref"])
            or not re.fullmatch(r"[0-9a-f]{128}", pin["sha512"])
            or pin["ref"] == "0" * 40 or pin["sha512"] == "0" * 128):
        raise ValueError("Invalid Master pin")
    return pin


def merged_master_pin(pulls, repository, commit):
    candidates = [pr for pr in pulls
                  if pr.get("merged_at") and pr.get("merge_commit_sha") == commit
                  and pr["user"]["login"] == "ffmpeg-dev[bot]"
                  and pr["base"]["ref"] == "main"
                  and pr["head"]["repo"]["full_name"] == repository
                  and pr["head"]["ref"].startswith("auto/repair-")
                  and "version:master" in {label["name"] for label in pr["labels"]}]
    if not candidates:
        return None
    if len(candidates) != 1:
        raise ValueError("Ambiguous merged Master repair")
    return master_pin(candidates[0])


def bot_proposal(pr, repo):
    return (pr["state"] == "open" and not pr["draft"] and pr["user"]["login"] == "ffmpeg-dev[bot]"
            and pr["base"]["ref"] == "main" and pr["head"]["repo"]["full_name"] == repo
            and pr["head"]["ref"].startswith(("auto/ffmpeg-", "auto/repair-")))


def refresh_head(main, head, authorized):
    """Refresh an unchanged, previously reviewed patch without checking out candidate code."""
    base = git("merge-base", main, head)
    if base == main:
        return None
    scope(changes(base, head), authorized)
    before = git("diff", "--binary", "--no-renames", base, head)
    merged = subprocess.run(["git", "merge-tree", "--write-tree", main, head],
                            capture_output=True, text=True)
    if merged.returncode != 0:
        print("Proposal conflicts with main; renewed review required")
        return None
    tree = merged.stdout.splitlines()[0]
    if git("diff", "--binary", "--no-renames", main, tree) != before:
        print("Proposal patch changed; renewed review required")
        return None
    scope(changes(main, tree), authorized)
    return git("commit-tree", tree, "-p", main, "-m", "Refresh reviewed FFmpeg proposal")


def refresh():
    repo, main = os.environ["GITHUB_REPOSITORY"], git("rev-parse", "HEAD")
    if os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("Proposal refresh requires main")
    pages = json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp",
        f"repos/{repo}/pulls?state=open&base=main&per_page=100"], text=True))
    subprocess.run(["gh", "auth", "setup-git"], check=True)
    for pr in (item for page in pages for item in page):
        if not bot_proposal(pr, repo) or pr["base"]["sha"] != main:
            continue
        git("fetch", "--no-tags", "origin", f"refs/pull/{pr['number']}/head")
        head = git("rev-parse", "FETCH_HEAD")
        if head != pr["head"]["sha"]:
            continue
        authorized = {label["name"].removeprefix("version:") for label in pr["labels"]
                      if label["name"].startswith("version:")}
        new = refresh_head(main, head, authorized)
        if not new:
            continue
        if git("ls-remote", "origin", "refs/heads/main").split()[0] != main:
            return
        ref = "refs/heads/" + pr["head"]["ref"]
        subprocess.run(["git", "push", f"--force-with-lease={ref}:{head}", "origin", f"{new}:{ref}"], check=True)
        print(f"Refreshed PR #{pr['number']}; full PR CI required")


def accepted(run, pr, jobs, repo, main):
    """Only the exact current bot proposal with successful standard PR CI may merge."""
    if run.get("name") != "Validate" or run.get("event") != "pull_request" or run.get("conclusion") != "success":
        return False
    if not bot_proposal(pr, repo) or pr["base"]["sha"] != main:
        return False
    return any(p["number"] == pr["number"] and p["head"]["sha"] == pr["head"]["sha"]
               and p["base"]["sha"] == main for p in run["pull_requests"]) and any(
                   j["name"] == "all-checks-passed" and j["conclusion"] == "success" for j in jobs)


def accepted_run(run_id):
    repo = os.environ["GITHUB_REPOSITORY"]
    def api(path):
        return json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"], text=True))
    run = api(f"actions/runs/{run_id}")
    main = api("git/ref/heads/main")["object"]["sha"]
    pages = json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp",
        f"repos/{repo}/actions/runs/{run_id}/attempts/{run['run_attempt']}/jobs?per_page=100"], text=True))
    jobs = [job for page in pages for job in page["jobs"]]
    for item in run["pull_requests"]:
        pr = api(f"pulls/{item['number']}")
        if accepted(run, pr, jobs, repo, main):
            git("fetch", "--no-tags", "origin", f"refs/pull/{pr['number']}/head")
            head = git("rev-parse", "FETCH_HEAD")
            if head != pr["head"]["sha"] or git("rev-parse", "HEAD") != main:
                continue
            authorized = {label["name"].removeprefix("version:") for label in pr["labels"]
                          if label["name"].startswith("version:")}
            scope(changes(git("merge-base", main, head), head), authorized)
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
                out.write(f"number={pr['number']}\nhead={pr['head']['sha']}\n")
            return


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", nargs="?")
    parser.add_argument("head", nargs="?")
    parser.add_argument("--accepted-run", type=int)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    if args.refresh:
        refresh()
        raise SystemExit(0)
    if args.accepted_run:
        accepted_run(args.accepted_run)
        raise SystemExit(0)
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pr = event["pull_request"]
    if pr["user"]["login"] != "ffmpeg-dev[bot]" or pr["head"]["repo"]["full_name"] != os.environ["GITHUB_REPOSITORY"]:
        raise ValueError("Not an authenticated automatic proposal")
    if pr["head"]["sha"] != args.head or pr["base"]["sha"] != args.base:
        raise ValueError("PR revision changed")
    authorized = {label["name"].removeprefix("version:") for label in pr["labels"] if label["name"].startswith("version:")}
    versions = scope(changes(git("merge-base", args.base, args.head), args.head), authorized)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write("versions=" + " ".join(versions) + "\n")
        if "master" in versions:
            pin = master_pin(pr)
            out.write("master_pin=" + json.dumps(pin, separators=(",", ":")) + "\n")

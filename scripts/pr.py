"""Determine the version scope of a bot-owned recipe proposal from its actual diff."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

VERSION = r"(?:master|\d+\.\d+(?:\.\d+)?)"


def scope(changes, version, *, proposal=False):
    """A stable PR adds a recipe; a repair only edits its one target recipe."""
    if not re.fullmatch(VERSION, version):
        raise ValueError("Invalid automatic proposal version")
    target = f"ffmpeg/{version}.yaml"
    status_expected = "A" if proposal and version != "master" else "M"
    family = f"ffmpeg/{version.rsplit('.', 1)[0]}.yaml" if version.count(".") == 2 else None
    seen = False
    for status, path, mode in changes:
        if mode != "100644":
            raise ValueError(f"Not a regular non-executable source file: {path}")
        if path == target and status == status_expected:
            seen = True
            continue
        if proposal and status == "A" and path == family:
            continue
        patch = re.fullmatch(r"patches/(\d+)\.x/[A-Za-z0-9._-]+\.patch", path)
        if status == "A" and patch and (version == "master" or patch[1] == version.split(".")[0]):
            continue
        raise ValueError(f"Unauthorized automatic PR change: {status} {path}")
    if not seen:
        raise ValueError("Automatic proposals may only add a new version or modify Master; repair must edit its target")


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


def proposal_version(main, head, version):
    scope(changes(main, head), version, proposal=True)
    return version


def proposal_target(pr):
    versions = {label["name"].removeprefix("version:") for label in pr["labels"]
                if label["name"].startswith("version:")}
    if len(versions) != 1:
        raise ValueError("Automatic PR requires one explicit version label")
    version, = versions
    branch = pr["head"]["ref"]
    if not (branch.startswith("auto/repair-") if version == "master" else branch == f"auto/ffmpeg-{version}"):
        raise ValueError("Automatic PR branch does not match its version")
    return version


def recipe_identity(head, version, output=None, pin=None):
    """Generate the same recipe identities as CI from an immutable Git tree."""
    from generate import generate
    from plan import targets
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / "source"
        root.mkdir()
        archive = Path(temp) / "source.tar"
        subprocess.run(["git", "archive", "--format=tar", "-o", str(archive), head, "--",
                        "ffmpeg", "patches", "scripts/cmake", "triplets", "vcpkg-configuration.json",
                        ".github/ci.env"], check=True)
        with tarfile.open(archive) as stream:
            stream.extractall(root, filter="data")
        port = generate(version, output or Path(temp) / "generated", root=root)
        identity = {row["slot"]: row["recipe_hash"] for row in targets(version, port, root=root)}
        if output and pin:
            generate(version, output, pin, root=root)
        return identity


def proposal_diff(main, head):
    return subprocess.check_output(["git", "diff", "--binary", "--full-index", "--no-color", "--no-renames", main, head])


def diff_hash(main, head):
    return hashlib.sha256(proposal_diff(main, head)).hexdigest()


def single_commit(main, head):
    return git("rev-list", "--parents", "-n", "1", head) == f"{head} {main}"


def audit_reference(main, head, version):
    message = git("show", "-s", "--format=%B", head)
    refs = re.findall(r"(?m)^Repair-Audit: (\d+)/(\d+)$", message)
    if len(refs) == 1:
        return refs[0]
    if version != "master" and message.strip() == f"feat(ffmpeg): add {version} build spec" and all(
            path.startswith("ffmpeg/") for _, path, _ in changes(main, head)):
        return None
    raise ValueError("Repaired proposal requires its independent audit reference")


def branch_pulls(branch):
    return json.loads(subprocess.check_output(["gh", "pr", "list", "--state", "all", "--base", "main",
        "--head", branch, "--limit", "100", "--json", "number,state,url"], text=True))


def existing_master_proposal(repository, pin):
    pages = json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp",
        f"repos/{repository}/pulls?state=open&base=main&per_page=100"], text=True))
    for pr in (item for page in pages for item in page):
        if bot_proposal(pr, repository) and pr["head"]["ref"].startswith("auto/repair-"):
            if master_pin(pr) == pin:
                return pr
    return None


def refresh_head(main, head, version):
    """Refresh an unchanged, previously reviewed patch without checking out candidate code."""
    base = git("merge-base", main, head)
    if single_commit(main, head):
        return None
    proposal_version(base, head, version)
    before = proposal_diff(base, head)
    merged = subprocess.run(["git", "merge-tree", "--write-tree", main, head],
                            capture_output=True, text=True)
    if merged.returncode != 0:
        print("Proposal conflicts with main; renewed review required")
        return None
    tree = merged.stdout.splitlines()[0]
    if proposal_diff(main, tree) != before:
        print("Proposal patch changed; renewed review required")
        return None
    proposal_version(main, tree, version)
    if audit_reference(base, head, version) and recipe_identity(head, version) != recipe_identity(tree, version):
        print("Effective recipe changed; independent audit must be renewed after full PR CI")
    message = git("show", "-s", "--format=%B", head)
    return git("commit-tree", tree, "-p", main, "-m", message)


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
        try:
            new = refresh_head(main, head, proposal_target(pr))
        except ValueError as error:
            print(f"Skipping PR #{pr['number']}: {error}")
            continue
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


def reviewed_delivery(repository, reference, pr, main, head, version, review_dir, ci_run, jobs):
    """Retrieve the trusted delivery receipt; renew review if only the build inputs changed."""
    run, attempt = reference
    prefix = f"repos/{repository}/actions/runs/{run}"
    source = json.loads(subprocess.check_output(
        ["gh", "api", f"{prefix}/attempts/{attempt}"], text=True))
    if (source["path"].split("@", 1)[0] != ".github/workflows/auto-heal.yml"
            or source["head_branch"] != "main" or source["head_repository"]["full_name"] != repository
            or source["conclusion"] != "success"):
        raise ValueError("Independent audit workflow did not complete successfully")
    pages = json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp",
        f"{prefix}/attempts/{attempt}/jobs?per_page=100"], text=True))
    steps = {(job["name"], step["name"]) for page in pages for job in page["jobs"]
             if job["conclusion"] == "success" for step in job.get("steps", [])
             if step["conclusion"] == "success"}
    if not {("deliver", "Check exact audit and scope"), ("deliver", "Upload reviewed delivery")} <= steps:
        raise ValueError("Trusted reviewed delivery did not complete")
    review_dir.mkdir(parents=True, exist_ok=True)
    def download(name, folder):
        subprocess.run(["gh", "run", "download", run, "--repo", repository,
                        "--name", name, "--dir", str(folder)], check=True)
    download(f"repair-delivery-{attempt}", review_dir / "delivery")
    folder = review_dir / "delivery"
    record = json.loads((folder / "delivery.json").read_text(encoding="utf-8"))
    approval = (folder / "approval.json").read_bytes()
    verdict = (folder / "verdict.json").read_bytes()
    approved = json.loads(approval)
    if (record["approval"] != hashlib.sha256(approval).hexdigest()
            or approved["verdict"] != hashlib.sha256(verdict).hexdigest()
            or approved["version"] != version or approved["base"] != record["base"]
            or record["version"] != version
            or record["pr"] != f"https://github.com/{repository}/pull/{pr['number']}"
            or record["diff"] != diff_hash(main, head)
            or record["pin"] != (master_pin(pr) if version == "master" else None)):
        raise ValueError("PR no longer matches its independently reviewed delivery")
    from audit import approved_verdict, evidence_hash
    approved_verdict(folder / "verdict.json")
    current = recipe_identity(head, version, review_dir / "generated", record["pin"])
    if record["recipe"] == current:
        return False
    download(record["input_artifact"], review_dir / "original")
    download(record["candidate_artifact"], review_dir / "candidate")
    if (evidence_hash(review_dir / "original") != approved["context"]
            or evidence_hash(review_dir / "candidate") != approved["candidate"]):
        raise ValueError("Original audit evidence no longer matches its approval")
    (review_dir / "current.patch").write_bytes(proposal_diff(main, head))
    (review_dir / "current.json").write_text(json.dumps({
        "version": version, "base": main, "head": head, "recipe": current,
        "pin": record["pin"], "run": ci_run["id"], "attempt": ci_run["run_attempt"],
        "jobs": jobs}, indent=2), encoding="utf-8")
    return True


def accepted_run(run_id, review_dir, attempt=None):
    repo = os.environ["GITHUB_REPOSITORY"]
    def api(path):
        return json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"], text=True))
    run = api(f"actions/runs/{run_id}")
    if attempt is not None and run["run_attempt"] != attempt:
        raise ValueError("Validate run attempt changed")
    main = api("git/ref/heads/main")["object"]["sha"]
    pages = json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp",
        f"repos/{repo}/actions/runs/{run_id}/attempts/{run['run_attempt']}/jobs?per_page=100"], text=True))
    jobs = [job for page in pages for job in page["jobs"]]
    for item in run["pull_requests"]:
        pr = api(f"pulls/{item['number']}")
        if accepted(run, pr, jobs, repo, main):
            git("fetch", "--no-tags", "origin", f"refs/pull/{pr['number']}/head")
            head = git("rev-parse", "FETCH_HEAD")
            if (head != pr["head"]["sha"] or git("rev-parse", "HEAD") != main
                    or not single_commit(main, head)):
                continue
            version = proposal_version(main, head, proposal_target(pr))
            reference = audit_reference(main, head, version)
            renew = reference and reviewed_delivery(repo, reference, pr, main, head, version, review_dir, run, jobs)
            from release import validate_pr_plan
            folder = review_dir / "publication"
            subprocess.run(["gh", "run", "download", str(run_id), "--repo", repo,
                            "--name", "publication-plan", "--dir", str(folder)], check=True)
            receipt = json.loads((folder / "publication.json").read_text(encoding="utf-8"))
            validate_pr_plan(receipt, run_id, pr["number"], main, head, version,
                             master_pin(pr) if version == "master" else None)
            pages = json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp",
                f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"], text=True))
            artifacts = [item for page in pages for item in page["artifacts"] if not item["expired"]]
            names = ["publication-plan", *(f"{version}-{row['slot']}" for row in receipt["plan"]["targets"])]
            ids = []
            for name in names:
                matches = [item["id"] for item in artifacts if item["name"] == name]
                if len(matches) != 1:
                    raise ValueError(f"Missing or ambiguous validated artifact: {name}")
                ids.append(str(matches[0]))
            latest = api(f"actions/runs/{run_id}")
            if latest["run_attempt"] != run["run_attempt"] or latest["conclusion"] != "success":
                raise ValueError("Validate run changed while selecting artifacts")
            receipt_hash = hashlib.sha256((folder / "publication.json").read_bytes()).hexdigest()
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
                out.write(f"number={pr['number']}\nhead={head}\nbase={main}\nrenew={'true' if renew else 'false'}\n")
                out.write(f"plan_id={ids[0]}\nartifact_ids={','.join(ids[1:])}\nplan_hash={receipt_hash}\n")
            return


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", nargs="?")
    parser.add_argument("head", nargs="?")
    parser.add_argument("--accepted-run", type=int)
    parser.add_argument("--attempt", type=int)
    parser.add_argument("--review-dir", type=Path)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    if args.refresh:
        refresh()
        raise SystemExit(0)
    if args.accepted_run:
        accepted_run(args.accepted_run, args.review_dir, args.attempt)
        raise SystemExit(0)
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pr = event["pull_request"]
    if pr["user"]["login"] != "ffmpeg-dev[bot]" or pr["head"]["repo"]["full_name"] != os.environ["GITHUB_REPOSITORY"]:
        raise ValueError("Not an authenticated automatic proposal")
    if pr["head"]["sha"] != args.head or pr["base"]["sha"] != args.base:
        raise ValueError("PR revision changed")
    version = proposal_version(args.base, args.head, proposal_target(pr))
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write("version=" + version + "\n")
        if version == "master":
            pin = master_pin(pr)
            out.write("master_pin=" + json.dumps(pin, separators=(",", ":")) + "\n")

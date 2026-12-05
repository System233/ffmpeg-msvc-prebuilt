"""GitHub transport and workflow identity; callers own write authorization."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, quote


BOT = "ffmpeg-dev[bot]"
_AUTO = re.compile(r"auto/ffmpeg-(\d+\.\d+(?:\.\d+)?)")
_REPAIR = re.compile(r"autoheal/(master|\d+\.\d+(?:\.\d+)?)/[0-9a-f]{16}(?:-r[1-9]\d*)?")
_BATCH = re.compile(r"autoheal/batch/[0-9a-f]{16}(?:-r[1-9]\d*)?")


def automatic_pr(pr: dict, repo: str) -> dict[str,bool] | None:
    """Authenticate the full version scope; values authorize new declarations."""
    from .identity import version_name
    head = pr.get("head") or {}
    branch = head.get("ref", "")
    reserved = branch.startswith(("auto/ffmpeg-", "autoheal/", "fix/ffmpeg-"))
    same_repo = (head.get("repo") or {}).get("full_name", "").lower() == repo.lower()
    bot = (pr.get("user") or {}).get("login") == BOT
    if not bot or not same_repo:
        return None
    labels = [v.get("name","") for v in pr.get("labels",[]) if isinstance(v,dict)]
    version_labels = [v for v in labels if v.startswith("version:")]
    if not reserved and not version_labels:
        return None
    if (pr.get("base") or {}).get("ref") != "main":
        raise ValueError("Invalid automatic version PR branch/base")
    versions = [version_name(v.removeprefix("version:")) for v in version_labels]
    if len(set(versions)) != len(versions) or not versions:
        raise ValueError("Automatic PR requires unique version labels")
    if _BATCH.fullmatch(branch):
        if "master" in versions:
            raise ValueError("Master must retain an independent pinned proposal")
        return {v:False for v in sorted(versions)}
    match = _AUTO.fullmatch(branch) or _REPAIR.fullmatch(branch)
    if not match or versions != [match[1]]:
        raise ValueError("Automatic PR requires exactly one matching version label")
    return {match[1]:bool(_AUTO.fullmatch(branch))}


def write_outputs(values: dict, path: Path | None = None) -> None:
    lines = []
    for key,value in values.items():
        if not isinstance(key,str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*",key):
            raise ValueError("Invalid workflow output name")
        if isinstance(value,(dict,list,bool,int)):
            value = json.dumps(value,separators=(",",":"))
        if not isinstance(value,str) or any(c in value for c in ("\r","\n","\0")):
            raise ValueError("Invalid workflow output value: " + key)
        lines.append(f"{key}={value}\n")
    with (Path(os.environ["GITHUB_OUTPUT"]) if path is None else path).open("a",encoding="utf-8") as stream:
        stream.writelines(lines)


def step_summary(text: str) -> None:
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(text + "\n")


def ensure_label(version: str) -> str:
    from .identity import version_name
    name = "version:" + version_name(version)
    # gh label create --force is idempotent for the bot-owned namespace.
    subprocess.run(["gh", "label", "create", name, "--repo", repository(),
                    "--color", "1d76db", "--description", "Automatic FFmpeg build target",
                    "--force"], check=True)
    return name


def repository() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if repo.count("/") != 1 or any(not part for part in repo.split("/")):
        raise ValueError("GITHUB_REPOSITORY must identify owner/name")
    return repo


def api(path: str, *, method: str = "GET", fields: dict[str, str] | None = None) -> Any:
    if not path.startswith("repos/") or any(c in path for c in "\n\r"):
        raise ValueError("Expected a repository-relative GitHub API resource")
    args = ["gh", "api", path, "--method", method]
    for key, value in (fields or {}).items():
        args.extend(["-f", f"{key}={value}"])
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"GitHub API {path} failed: {result.stderr[-800:]}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def collection(endpoint: str, key: str, *, limit: int = 2000) -> list[dict]:
    output: list[dict] = []
    for page in range(1, 1 + (limit + 99) // 100):
        separator = "&" if "?" in endpoint else "?"
        payload = api(f"{endpoint}{separator}per_page=100&page={page}")
        rows = payload.get(key, []) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise ValueError(f"Invalid GitHub {key} collection")
        output.extend(rows)
        if len(output) > limit:
            raise ValueError(f"GitHub {key} exceeds maximum page budget")
        if len(rows) < 100:
            return output
    raise ValueError(f"GitHub {key} pagination exhausted")


def run_data(run_id: int, attempt: int | None = None, *, allow_active: bool = False) -> tuple[dict, int, list[dict], list[dict]]:
    repo = repository()
    run = api(f"repos/{repo}/actions/runs/{run_id}")
    if run.get("repository", {}).get("full_name", repo).lower() != repo.lower():
        raise ValueError("Run does not belong to configured repository")
    actual_attempt = int(run.get("run_attempt", 0))
    attempt = actual_attempt if attempt is None else attempt
    if attempt < 1 or attempt > actual_attempt:
        raise ValueError("Unrecognized run attempt")
    # GitHub may report an active matrix parent as queued/waiting/pending
    # even while a version-local reusable workflow is executing.
    active = {"requested", "queued", "waiting", "pending", "in_progress"}
    if run.get("status") != "completed" and not (
            allow_active and run.get("status") in active and attempt == actual_attempt):
        raise ValueError("Build has not completed")
    jobs = collection(f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
    artifacts = collection(f"repos/{repo}/actions/runs/{run_id}/artifacts", "artifacts")
    return run, attempt, jobs, artifacts


def download_artifact(run_id: int, name: str, directory: Path) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name or "") or ".." in name:
        raise ValueError("Invalid artifact name")
    directory.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["gh", "run", "download", str(run_id), "--repo", repository(),
         "--name", name, "--dir", str(directory)],
        capture_output=True, text=True,
    )
    if result.returncode:
        raise RuntimeError(f"Could not download {name}: {result.stderr[-800:]}")


def pr_for_run(run: dict) -> dict | None:
    numbers = [entry.get("number") for entry in run.get("pull_requests", [])]
    if len(numbers) != 1 or type(numbers[0]) is not int:
        return None
    return api(f"repos/{repository()}/pulls/{numbers[0]}")


# The entrypoint file path and event are the identity, not its display name.
ALL_WORKFLOW = ".github/workflows/build-all.yml"
RELEASE_WORKFLOW = ".github/workflows/build-release.yml"
MASTER_WORKFLOW = ".github/workflows/build-master.yml"
VALIDATE_WORKFLOW = ".github/workflows/validate.yml"
AUTOHEAL_WORKFLOW = ".github/workflows/auto-heal.yml"
PRODUCTION_WORKFLOWS = {
    ALL_WORKFLOW: frozenset(("push", "workflow_dispatch")),
    RELEASE_WORKFLOW: frozenset(("workflow_dispatch",)),
    MASTER_WORKFLOW: frozenset(("schedule", "workflow_dispatch")),
}


def workflow_path(environ) -> str:
    """Resolve the root caller from GitHub's immutable workflow-ref context."""
    repo = environ.get("GITHUB_REPOSITORY", "")
    prefix = repo + "/"
    raw = environ.get("GITHUB_WORKFLOW_REF", "")
    path, separator, ref = raw.partition("@")
    if (not re.fullmatch(r"[^/]+/[^/]+", repo) or not separator or not ref
            or not path.lower().startswith(prefix.lower())):
        raise ValueError("Missing or foreign caller workflow identity")
    path = path[len(prefix):]
    if path not in (*PRODUCTION_WORKFLOWS, VALIDATE_WORKFLOW):
        raise ValueError("Unauthorized native build workflow")
    return path


def production_context(environ, *, caller: str | None = None) -> bool:
    if caller is None:
        caller = workflow_path(environ)
    return (environ.get("GITHUB_REF") == "refs/heads/main"
            and production_workflow({"path":caller,"event":environ.get("GITHUB_EVENT_NAME")}))


def automatic_commit(environ, *, caller: str | None = None) -> str:
    """Only main maintenance is automatic; no second caller-supplied SHA."""
    from .identity import commit_sha
    if caller is None:
        caller = workflow_path(environ)
    return (commit_sha(environ.get("GITHUB_SHA")) if caller == ALL_WORKFLOW
            and production_context(environ,caller=caller) else "")


def production_workflow(run: dict) -> bool:
    path = run.get("path")
    return isinstance(path,str) and run.get("event") in PRODUCTION_WORKFLOWS.get(path, frozenset())


def workflow_runs(workflow: str, **filters) -> list[dict]:
    name = workflow.rsplit("/", 1)[-1]
    rows = []
    # The filtered Actions endpoint exposes at most 1000 runs. Never silently
    # interpret a truncated history as the complete current repair set.
    for page in range(1, 11):
        query = urlencode(dict(filters, per_page=100, page=page))
        result = api(f"repos/{repository()}/actions/workflows/{name}/runs?{query}")
        batch = result["workflow_runs"]
        if not isinstance(batch, list) or len(batch) > 100:
            raise ValueError("Invalid workflow run listing")
        rows.extend(batch)
        if len(batch) < 100 or len(rows) >= int(result["total_count"]):
            break
    if len(rows) < int(result["total_count"]):
        raise ValueError("Workflow history exceeds collection window; narrow the discovery scope")
    return sorted(rows, key=lambda r: (r.get("created_at", ""), int(r["id"])), reverse=True)


def list_releases() -> list[dict]:
    result = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repository()}/releases?per_page=100"],
        capture_output=True, text=True, check=True)
    pages = json.loads(result.stdout)
    if not isinstance(pages,list) or not all(isinstance(page,list) for page in pages):
        raise ValueError("Invalid GitHub Release listing")
    releases = [row for page in pages for row in page]
    if any(not isinstance(row,dict) or type(row.get("id")) is not int for row in releases):
        raise ValueError("Invalid GitHub Release listing")
    return releases


def release_by_tag(tag: str) -> dict | None:
    """Fetch the authoritative REST release, distinguishing 404 from failures."""
    repo = repository()
    response = subprocess.run(
        ["gh", "api", f"repos/{repo}/releases/tags/{quote(tag, safe='')}"],
        capture_output=True, text=True,
    )
    if response.returncode:
        if "HTTP 404" in response.stderr:
            # Authenticated release listing also includes unpublished drafts.
            matches = [release for release in list_releases() if release.get("tag_name") == tag]
            if len(matches) > 1 or any(type(release.get("id")) is not int for release in matches):
                raise ValueError(f"Ambiguous or invalid GitHub Release: {tag}")
            return matches[0] if matches else None
        raise RuntimeError(f"Could not inspect GitHub Release {tag}: {response.stderr[-800:]}")
    parsed = json.loads(response.stdout)
    if not isinstance(parsed, dict) or type(parsed.get("id")) is not int:
        raise ValueError("Invalid GitHub Release response")
    return parsed


def write_release(endpoint: str, method: str, fields: dict) -> dict:
    """Use the REST response directly, including the identity of a new draft."""
    result = subprocess.run(
        ["gh", "api", endpoint, "--method", method, "--input", "-"],
        input=json.dumps(fields), capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def verify_release_identity(release: dict, tag: str, *, release_id: int | None = None,
                             snapshot: bool, draft: bool | None = None) -> dict:
    if (not isinstance(release, dict) or type(release.get("id")) is not int
            or release["id"] <= 0 or release.get("tag_name") != tag
            or (release_id is not None and release["id"] != release_id)
            or release.get("prerelease") is not snapshot
            or type(release.get("draft")) is not bool
            or (draft is not None and release["draft"] is not draft)):
        raise ValueError(f"Release identity or state differs: {tag}")
    return release


def release_by_id(release_id: int, tag: str, *, snapshot: bool,
                   draft: bool | None = None) -> dict:
    repo = repository()
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/releases/{release_id}"],
        capture_output=True, text=True, check=True,
    )
    return verify_release_identity(json.loads(result.stdout), tag, release_id=release_id,
                                    snapshot=snapshot, draft=draft)


def upload_release_asset(release_id: int, file: Path) -> None:
    # Address the authenticated upload by immutable Release ID, not its
    # unpublished tag. gh streams the binary file through its HTTP client.
    repo = repository()
    endpoint = f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={quote(file.name, safe='')}"
    subprocess.run(["gh", "api", endpoint, "--method", "POST",
                    "--header", "Content-Type: application/zip", "--input", str(file)],
                   capture_output=True, text=True, check=True)


def release_asset_list(release_id: int) -> dict[str, dict]:
    repo = repository()
    indexed: dict[str, dict] = {}
    for page in range(1, 101):
        response = subprocess.run(
            ["gh", "api", f"repos/{repo}/releases/{release_id}/assets"
             f"?per_page=100&page={page}"],
            capture_output=True, text=True, check=True,
        )
        batch = json.loads(response.stdout)
        if not isinstance(batch, list):
            raise ValueError("Malformed GitHub Release asset list")
        for asset in batch:
            if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
                raise ValueError("Malformed GitHub Release asset")
            name = asset["name"]
            if name in indexed:
                raise ValueError(f"Duplicate remote asset name: {name}")
            indexed[name] = asset
        if len(batch) < 100:
            return indexed
    raise ValueError("GitHub Release asset pagination limit exceeded")


def delete_release(release_id: int) -> None:
    if type(release_id) is not int or release_id <= 0:
        raise ValueError("Invalid GitHub Release identity")
    subprocess.run(["gh","api",f"repos/{repository()}/releases/{release_id}","--method","DELETE"],
                   capture_output=True,text=True,check=True)

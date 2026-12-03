"""GitHub PR discovery and bounded retry accounting; no event ledger."""
from __future__ import annotations

from . import github
from .models import version_name


def repair_branch(target: str, run_id: int, attempt: int) -> str:
    return f"autoheal/{version_name(target)}/{run_id:016x}" + (f"-r{attempt}" if attempt > 1 else "")


def open_repairs(target: str) -> list[dict]:
    from ..release_trigger import automatic_pr
    repo = github.repository()
    result = []
    for pr in github.collection(f"repos/{repo}/pulls?state=open&base=main", "pulls"):
        try:
            selected = automatic_pr(pr, repo)
            if pr.get("state") == "open" and selected and selected[0] == target:
                result.append(pr)
        except ValueError:
            continue
    return result


def commits(pr: dict) -> list[dict]:
    return github.collection(f"repos/{github.repository()}/pulls/{pr['number']}/commits", "commits")


def repair_count(pr: dict) -> int:
    """A merge from main is not an Agent round. Ignore PR descriptions/comments."""
    return sum(
        len(item.get("parents", [])) == 1
        and (item.get("author") or {}).get("login") == "ffmpeg-dev[bot]"
        and any(line.startswith("Autoheal-Source-Run: ")
                for line in (item.get("commit") or {}).get("message", "").splitlines())
        for item in commits(pr)
    )

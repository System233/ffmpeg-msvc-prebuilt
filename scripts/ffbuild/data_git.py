#!/usr/bin/env python3
"""Commit and push only validated Data catalog index changes."""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path


def has_staged_changes(directory: str) -> bool:
    """Return ``True`` if the working tree in *directory* has staged changes."""
    result = subprocess.run(
        ["git", "diff", "--staged", "--quiet"],
        cwd=directory,
    )
    # exit code 0  → no differences  → False
    # exit code 1  → differences     → True
    # exit code >1 → error
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        return True
    # Unexpected error — let subprocess raise
    result.check_returncode()
    return False  # unreachable


def git_commit(directory: str, message: str) -> None:
    """Commit staged changes with *message* in *directory*."""
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=directory,
        check=True,
    )


def git_push(directory: str, branch: str, max_retries: int, delay: float) -> None:
    """Push *branch* from *directory* with retry logic.

    Each attempt runs ``git pull --rebase origin {branch}`` followed by
    ``git push origin {branch}``.  Up to *max_retries* attempts are made,
    waiting *delay* seconds between retries.
    """
    for attempt in range(1, max_retries + 1):
        try:
            subprocess.run(
                ["git", "pull", "--rebase", "origin", branch],
                cwd=directory,
                check=True,
            )
            subprocess.run(
                ["git", "push", "origin", f"HEAD:{branch}"],
                cwd=directory,
                check=True,
            )
            print(f"Pushed to {branch!r} on attempt {attempt}")
            return
        except subprocess.CalledProcessError:
            if attempt < max_retries:
                print(
                    f"Push attempt {attempt} failed, retrying in {delay:.0f}s..."
                )
                time.sleep(delay)
            else:
                raise

    # Should not be reached, but guard against edge cases
    print(
        f"ERROR: failed to push after {max_retries} attempts",
        file=sys.stderr,
    )
    sys.exit(1)


def commit_catalog(directory: Path, message: str, *, max_retries: int = 3, delay: float = 5.0) -> None:
    from .catalog import stage_index
    stage_index(directory)
    if not has_staged_changes(str(directory)):
        print("No changes to commit on data branch.")
        return
    git_commit(str(directory), message)
    git_push(str(directory), "data", max_retries=max_retries, delay=delay)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stage, commit, and push changes on a data branch."
    )
    parser.add_argument(
        "--message",
        required=True,
        help="Commit message to use.",
    )
    parser.add_argument(
        "--directory",
        default="data",
        help="Working directory for git operations (default: %(default)s).",
    )
    parser.add_argument(
        "--branch",
        default="data",
        help="Target branch to push to (default: %(default)s).",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Maximum push retry attempts (default: %(default)s).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=5.0,
        help="Seconds to wait between retries (default: %(default)s).",
    )
    args = parser.parse_args()

    if args.branch != "data":
        raise ValueError("Catalog commits may target only the data branch")
    commit_catalog(Path(args.directory), args.message, max_retries=args.max_retries, delay=args.delay)


if __name__ == "__main__":
    main()

"""Resolve pinned upstream master source identity for snapshot builds."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from .identity import UPSTREAM_URL, commit_sha


def snapshot(value: dict) -> dict:
    if not isinstance(value, dict) or set(value) != {"ref", "commit", "sha512"}:
        raise ValueError("Master requires a pinned source snapshot")
    if not re.fullmatch(r"n?\d+\.[A-Za-z0-9.+-]+", value["ref"]):
        raise ValueError("Invalid master describe")
    if commit_sha(value["commit"]) == "0" * 40 or value["sha512"] == "0" * 128:
        raise ValueError("Master build requires a real upstream source snapshot")
    if not re.fullmatch(r"[0-9a-f]{128}", value["sha512"]):
        raise ValueError("Invalid master source SHA512")
    return value


def recipe_snapshot() -> dict[str, str]:
    """Stable, offline source identity for recipe hashing, never a build pin.

    The symbolic branch name is not an FFmpeg release version. Upstream HEAD
    and the latest release number cannot change this identity.
    """
    return {"ref": "master", "commit": "0" * 40, "sha512": "0" * 128}


def master_metadata() -> dict[str, str]:
    with tempfile.TemporaryDirectory(prefix="ffbuild-master-") as scratch:
        source = Path(scratch) / "ffmpeg"
        subprocess.run(
            ["git", "clone", "--filter=blob:none", UPSTREAM_URL + ".git",
             str(source)], check=True,
        )
        description = subprocess.check_output(
            ["git", "-C", str(source), "describe", "--tags", "--abbrev=7"],
            text=True,
        ).strip()
        commit = subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD"], text=True,
        ).strip()
        url = f"{UPSTREAM_URL}/archive/{commit}.tar.gz"
        digest = hashlib.sha512()
        with urllib.request.urlopen(url, timeout=120) as response:
            while block := response.read(1024 * 1024):
                digest.update(block)
        return {"ref": description, "commit": commit, "sha512": digest.hexdigest()}


def main() -> None:
    import os

    record = master_metadata()
    if os.environ.get("GITHUB_OUTPUT"):
        from .github import write_outputs
        write_outputs(record)
    print(json.dumps(record))


if __name__ == "__main__":
    main()

"""Native target invocation; vcpkg owns dependency resolution and cache reuse."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
import json
import os
import subprocess
from pathlib import Path
from ffvcpkg import command as vcpkg_command, environment
from .versions import ROOT
from .targets import require_recipe_target
from .targets import BuildTarget


def load_job(job_env: str) -> BuildTarget:
    raw = os.environ.get(job_env)
    if not raw:
        raise ValueError(f"Missing CI job environment variable: {job_env}")
    job = json.loads(raw)
    require_recipe_target(job)
    return job


def install_target(job: Mapping[str, Any], *, port: Path, paths: list[str], env: dict, run=None) -> None:
    """Compile stable FFmpeg and Tester using the same native command in CI and Repair."""
    if job["port"] != "ffmpeg" or job["tester_port"] != "ffmpeg-tester":
        raise ValueError("Invalid native target identity")
    args = vcpkg_command(["install", job["package"], job["tester_port"], f"--triplet={job['triplet']}",
                          f"--overlay-ports={port}", f"--overlay-ports={ROOT / 'ports'}", *paths], env=env)
    if run is not None:
        run(args)
    else:
        subprocess.run(args, cwd=ROOT, env=environment(env), check=True)

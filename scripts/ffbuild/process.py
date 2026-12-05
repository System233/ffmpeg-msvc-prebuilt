"""Non-interactive subprocess execution for SDK and native contract validation."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path


# Never expose CI/model credentials or GitHub command files to a consumer
# executable or a candidate's CMake configuration.
PRIVATE_RUNNER_ENV = frozenset({"OPENAI_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN", "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STEP_SUMMARY", "GITHUB_STATE"})


def run_bounded(args, *, env=None, cwd=None, check=False, timeout=None):
    """Run a non-interactive command to completion; optional explicit cancellation."""
    args = [str(a) for a in args]
    env = dict(os.environ if env is None else env)
    env["MSBUILDDISABLENODEREUSE"] = "1"
    # Files, not pipes: an exited MSBuild child cannot keep communicate()
    # blocked by retaining a pipe handle. Disable node reuse as well.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        p = subprocess.Popen(args, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                             stdout=stdout, stderr=stderr,
                             start_new_session=(os.name != "nt"))
        expired = False
        try:
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            expired = True
            if sys.platform == "win32":
                try:
                    subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=10)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            else:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if p.poll() is None:
                p.kill()
            p.wait(timeout=10)
        stdout.seek(0)
        stderr.seek(0)
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        if expired:
            raise subprocess.TimeoutExpired(args, timeout, output=out, stderr=err)
        result = subprocess.CompletedProcess(args, p.returncode, out, err)
        if check:
            result.check_returncode()
        return result


def bounded(path: Path, limit: int) -> bytes:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > limit:
        raise ValueError("Audit input missing, unsafe or oversized: " + path.name)
    data = path.read_bytes()
    if len(data) > limit:
        raise ValueError("Oversized audit input")
    return data


def git_bytes(root: Path | None, *args: str, env: dict | None = None) -> bytes:
    """Exact Git object data; disable replacement objects and repository hooks."""
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root, env=env)


def git_text(root: Path | None, *args: str, env: dict | None = None) -> str:
    return git_bytes(root,*args,env=env).decode("utf-8").replace("\r\n","\n").replace("\r","\n").strip()

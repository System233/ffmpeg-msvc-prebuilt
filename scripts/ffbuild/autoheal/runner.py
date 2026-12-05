"""Pi session supervisor. Stream repair actions and collect a candidate for independent audit."""
from __future__ import annotations

import argparse
import hashlib
import time
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, IO
from ..process import git_text

from . import build as native
from .scope import check_worktree
from .trace import Trace


def configure_pi(directory: Path) -> list[str]:
    """Resolve the executable and non-secret model configuration."""
    from .api import endpoint_config
    url, model = endpoint_config(os.environ)
    if not any(name.upper()=="OPENAI_API_KEY" for name in os.environ.keys()):
        raise ValueError("Set OPENAI_API_KEY for Pi")
    directory.mkdir(parents=True, exist_ok=True)
    # No provider credentials/configuration file is needed: the trusted
    # Responses extension registers the provider in Pi's process memory.
    (directory / "models.json").unlink(missing_ok=True)
    package = os.environ.get("FFBUILD_PI_PACKAGE")
    if package:
        root = Path(package)
        meta = json.loads((root / "package.json").read_text(encoding="utf-8"))
        entry = meta["bin"]["pi"] if isinstance(meta["bin"], dict) else meta["bin"]
        executable = root / entry
        if not executable.is_file() or not shutil.which("node"):
            raise ValueError("Pinned Pi installation is incomplete")
        command = ["node", str(executable)]
    else:
        executable = shutil.which("pi")
        if not executable:
            raise ValueError("Pi executable is missing")
        command = [executable]
    os.environ["OPENAI_BASE_URL"] = url
    os.environ["OPENAI_MODEL"] = model
    os.environ["PI_CODING_AGENT_DIR"] = str(directory)
    os.environ["PI_CODING_AGENT_SESSION_DIR"] = str(directory / "sessions")
    return [*command, "--mode", "rpc", "--provider", "autoheal",
            "--model", model, "--no-extensions",
            "--extension", str(Path(__file__).with_name("extensions") / "responses.ts"),
            "--no-approve", "--offline",
            "--no-context-files", "--no-skills", "--no-prompt-templates",
            "--tools", "read,write,edit,powershell" if os.name == "nt" else "read,write,edit,bash"]


def _remove_credentials(*, keep_pi_key: bool = False) -> None:
    """Delete by name only; never fetch a credential's value."""
    from .trace import SENSITIVE
    for name in tuple(os.environ.keys()):
        if SENSITIVE.search(name) and not (keep_pi_key and name.upper()=="OPENAI_API_KEY"):
            del os.environ[name]


class PiSession:
    """One native Pi RPC process for the whole repair, including retry turns.

    Popen uses OS environment inheritance, not a Python copy of the key.
    Pi takes ownership of authentication once, and Python clears its own
    environment before launching any Git/native validation helper.
    """
    def __init__(self, directory: Path):
        self.directory=directory
        self.turn=0
        self.proc: subprocess.Popen[str] | None = None
        self.trace: Trace | None = None
        self.stderr: IO[str] | None = None

    def __enter__(self):
        # Actions command files are not secret values, but must not be
        # inherited by Agent tools. Restore them for the trusted supervisor.
        excluded={"GITHUB_ENV","GITHUB_OUTPUT","GITHUB_PATH","GITHUB_STEP_SUMMARY",
                  "GITHUB_STATE","ACTIONS_ID_TOKEN_REQUEST_URL"}
        saved={k:os.environ[k] for k in tuple(os.environ.keys()) if k.upper() in excluded}
        try:
            _remove_credentials(keep_pi_key=True)
            for name in saved:
                del os.environ[name]
            args=configure_pi(self.directory)
            self.trace=Trace(self.directory,resume=False)
            self.stderr=tempfile.TemporaryFile(mode="w+",encoding="utf-8",errors="replace")
            self.proc=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                stderr=self.stderr,encoding="utf-8",errors="replace",bufsize=1)
        except BaseException:
            if self.stderr is not None:
                self.stderr.close()
            if self.trace is not None:
                self.trace.__exit__(None,None,None)
            raise
        finally:
            _remove_credentials()
            os.environ.update(saved)
        return self

    def prompt(self,prompt: str) -> int:
        self.turn+=1
        trace=self.trace
        proc=self.proc
        if trace is None or proc is None or proc.stdin is None or proc.stdout is None:
            raise RuntimeError("Pi session is not active")
        trace.turn=self.turn
        trace.record("turn_start","Agent",f"Starting repair turn {self.turn}")
        command_id=f"repair-{self.turn}"
        completed=False
        settled=False
        accepted=False
        try:
            proc.stdin.write(json.dumps({"id":command_id,"type":"prompt","message":prompt})+"\n")
            proc.stdin.flush()
        except (BrokenPipeError,OSError):
            trace.record("protocol_error","Agent","Pi RPC input closed")
        else:
            for line in proc.stdout:
                try:
                    event=json.loads(line)
                except json.JSONDecodeError:
                    trace.record("protocol_error","Agent","Pi emitted a non-JSON event")
                    continue
                if not isinstance(event,dict):
                    continue
                kind=event.get("type")
                if kind=="response" and event.get("id")==command_id:
                    if not event.get("success") or (event.get("data") or {}).get("disposition")!="started":
                        trace.record("protocol_error","Agent","Pi rejected repair prompt")
                        break
                    accepted=True
                trace.consume(event)
                if kind=="agent_end":
                    completed=any(msg.get("role")=="assistant" and
                        msg.get("stopReason") in ("stop","toolUse")
                        for msg in event.get("messages",[])[-1:])
                if kind=="agent_settled":
                    settled=True
                    break
        success=accepted and completed and settled
        code=proc.poll()
        fields: dict[str, Any] = {"exit_code":code} if code is not None else {}
        trace.record("turn_end","Agent",f"Pi turn {'completed' if success else 'failed'}",
                     completed=success,**fields)
        return 0 if success else code or 1

    def __exit__(self, exc_type, exc, tb):
        proc=self.proc
        try:
            if proc is not None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except (OSError,BrokenPipeError):
                    pass
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                if proc.stdout is not None:
                    proc.stdout.close()
            if self.stderr is not None:
                self.stderr.seek(0)
                text=self.stderr.read()
                if text and self.trace is not None:
                    self.trace.record("pi_stderr","Pi stderr",text)
            if proc is not None and self.trace is not None:
                self.trace.record("session_end","Agent",f"Pi session exited ({proc.returncode})",
                                  exit_code=proc.returncode)
        finally:
            if self.stderr is not None:
                self.stderr.close()
            if self.trace is not None:
                self.trace.__exit__(exc_type,exc,tb)
        if exc_type is None and proc is not None and proc.returncode:
            raise RuntimeError(f"Pi RPC process exited with code {proc.returncode}")


def _declined(base: str) -> bool:
    report = Path("fix_report.md")
    if not report.is_file() or report.is_symlink() or report.stat().st_size > 65536:
        return False
    if not re.search(r"(?m)^Decision: no_safe_fix[ \t]*$", report.read_text(encoding="utf-8")):
        return False
    return git_text(None,"rev-parse", "HEAD") == base and not git_text(None,"status", "--porcelain", "--untracked-files=no")


def progress_identity(root: Path, directory: Path) -> str:
    """Progress means changed source, report, or native evidence, not more turns."""
    digest = hashlib.sha256()
    digest.update(git_text(root,"rev-parse","HEAD^{tree}").encode())
    digest.update(subprocess.check_output(["git","diff","--binary","HEAD","--","ffmpeg","patches"],cwd=root))
    paths = subprocess.check_output(["git","ls-files","--others","--exclude-standard","-z","--","ffmpeg","patches"],
                                    cwd=root).decode("utf-8").split("\0")
    files = [root/path for path in sorted(p for p in paths if p)]
    files += [root/"fix_report.md"]
    files += sorted((directory/"targets").glob("*/*/*/last-result.json"))
    # Include the most recent native diagnostic outcome, not timestamps or
    # growing agent transcripts. Repeating identical work is not progress.
    logs = sorted((directory/"pi/build-logs").glob("*/outcome.log"))
    if logs:
        files.append(logs[-1])
    for file in files:
        if file.is_file() and not file.is_symlink() and file.stat().st_size <= 16*1024*1024:
            digest.update(file.name.encode())
            digest.update(file.read_bytes())
    return digest.hexdigest()


def supervise(session: PiSession) -> int:
    """Let the Agent build and iterate; the standard PR CI owns final acceptance."""
    data = native.context()
    base = data["base_sha"]
    from .series import repair_feedback, candidate_report
    from .scope import authorization
    authorized = authorization(data)
    root = Path.cwd()
    if git_text(None,"rev-parse", "HEAD") != base or git_text(None,"status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Repair must start on the exact clean failed source")
    directory = native.runtime_dir()
    directory.mkdir(parents=True, exist_ok=True)
    for file in (directory/"targets").glob("*/*/*/last-result.json"):
        file.unlink()
    prompt = Path("scripts/ffbuild/autoheal/prompts/repair.md").read_text(encoding="utf-8")
    # No fixed repair-round cap: continue while the actual candidate or
    # native feedback changes, subject to no-progress and the runner budget.
    deadline = time.monotonic() + 5*60*60
    previous = None
    unchanged = 0
    while time.monotonic() < deadline:
        code = session.prompt(prompt)
        partial = False
        try:
            if code:
                raise ValueError("Previous Pi turn failed; continue the incident if possible")
            if _declined(base):
                if check_worktree(authorized, base, root, allow_empty=True):
                    raise ValueError("A declined repair cannot leave candidate changes")
                return 3
            candidate_report(Path("fix_report.md"))
            manifest,feedback = repair_feedback(root,data)
            unresolved = sorted(set(authorized)-set(feedback))
            print(f"[Repair] {len(manifest['commits'])} committed versions with current native feedback; "
                  f"{len(unresolved)} unresolved; full PR CI pending", flush=True)
            if not unresolved:
                return 0
            # A valid partial candidate is not a reason to stop investigating
            # other authorized failures while the Agent is making progress.
            prompt = ("Continue investigating unresolved versions: "+", ".join(unresolved)+
                      ". Preserve validated commits, finish feasible repairs, and explain genuine blockers in fix_report.md.")
            partial = True
        except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as exc:
            prompt = "Finish the authorized commit series and verify each completed version with current native feedback. " + str(exc)[-1000:]
            print("[Repair] " + prompt, flush=True)
        current = progress_identity(root,directory)
        unchanged = unchanged+1 if current == previous else 0
        previous = current
        if unchanged >= 2:
            print("[Repair] Stopping after repeated turns without candidate or native feedback progress",flush=True)
            if partial:
                return 0
            break
    return 6


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    with PiSession(native.runtime_dir() / "pi") as session:
        code = supervise(session)
    raise SystemExit(code)


if __name__ == "__main__":
    main()

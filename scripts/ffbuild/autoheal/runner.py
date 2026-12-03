"""Pi session supervisor. Stream repair actions and collect a candidate for independent audit."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import build as native
from .scope import check_worktree


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, encoding="utf-8").strip()


def configure_pi(directory: Path) -> tuple[list[str], dict]:
    from .api import api_config
    config = api_config()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "models.json").write_text(json.dumps({"providers": {"autoheal": {
        "baseUrl": config.base_url, "api": "openai-responses", "apiKey": "$OPENAI_API_KEY",
        "models": [{"id": config.model, "name": config.model}]
    }}}, indent=2), encoding="utf-8")
    # Use node directly with the npm bin entrypoint, avoiding cmd.exe quoting on Windows.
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
    env = dict(os.environ)
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                "GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STEP_SUMMARY", "GITHUB_STATE",
                "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
        env.pop(key, None)
    env["OPENAI_API_KEY"] = config.key
    env["OPENAI_MODEL"] = config.model
    env["PI_CODING_AGENT_DIR"] = str(directory)
    env["PI_CODING_AGENT_SESSION_DIR"] = str(directory / "sessions")
    return command, env


def public_progress(event: dict) -> str:
    """Show actions and outcomes, not private reasoning or arbitrary tool payloads."""
    kind = event.get("type")
    tool = event.get("toolName", "")
    if kind == "tool_execution_start" and tool in ("read", "write", "edit", "powershell", "bash"):
        args = event.get("args") or {}
        path = args.get("path", "")
        command = args.get("command", "")
        if isinstance(path, str) and re.fullmatch(r"(?:ffmpeg|patches|error_logs)/[A-Za-z0-9_./+-]+", path):
            return f"[Agent] {tool} {path}"
        if isinstance(command, str):
            match = re.fullmatch(r"python -m ffbuild autoheal (build|test|smoke|status)(?: [\x22\x27]?((?:ffmpeg\[all-(?:gpl|lgpl|nonfree)(?:,static)?\]:[a-z0-9-]+)))?[\x22\x27]?(?: --clean)?", command.strip())
            if match:
                return "[Agent] " + " ".join(part for part in match.groups() if part)
        return f"[Agent] {tool}"
    if kind == "tool_execution_end" and tool in ("read", "write", "edit", "powershell", "bash"):
        return f"[Agent] {tool}: {'failed' if event.get('isError') else 'completed'}"
    if kind == "agent_start":
        return "[Agent] Session started"
    if kind == "agent_end":
        return "[Agent] Turn completed"
    return ""


def build_progress(event: dict, active: dict[str, str]) -> str:
    """Expose bounded native build feedback from Pi's streamed tool results."""
    call = event.get("toolCallId")
    if not isinstance(call, str):
        return ""
    kind = event.get("type")
    if kind == "tool_execution_start":
        message = public_progress(event)
        if message.startswith(("[Agent] build ", "[Agent] test ", "[Agent] smoke ")):
            active[call] = ""
        return ""
    if call not in active or kind not in ("tool_execution_update", "tool_execution_end"):
        return ""
    result = event.get("partialResult") if kind == "tool_execution_update" else event.get("result")
    text = "\n".join(item.get("text", "") for item in (result or {}).get("content", [])
                     if isinstance(item, dict) and item.get("type") == "text")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    latest = "\n".join(lines[-4:])[-1200:]
    previous = active[call]
    active[call] = latest
    if kind == "tool_execution_end":
        active.pop(call, None)
    if not latest or previous == latest:
        return ""
    # Pi emits a cumulative tail; publish only the newly observed suffix.
    old_lines, new_lines = previous.splitlines(), latest.splitlines()
    overlap = next((n for n in range(min(len(old_lines), len(new_lines)), 0, -1)
                    if old_lines[-n:] == new_lines[:n]), 0)
    latest = "\n".join(new_lines[overlap:])
    # Prefix each line and neutralize Actions commands/control characters.
    return "\n".join("[Build] " + re.sub(r"[\x00-\x1f\x7f]", " ", line).replace("::", ": :")
                     for line in latest.splitlines())


def run_pi(command: list[str], env: dict, prompt: str, *, resume: bool) -> int:
    args = [*command, "--print", "--mode", "json", "--provider", "autoheal",
            "--model", env["OPENAI_MODEL"], "--no-extensions",
            "--extension", str(Path(__file__).with_name("extensions") / "responses.ts"),
            "--no-approve", "--offline",
            "--no-context-files", "--no-skills", "--no-prompt-templates",
            "--tools", "read,write,edit,powershell" if os.name == "nt" else "read,write,edit,bash", *(["--continue"] if resume else [])]
    directory = Path(env["PI_CODING_AGENT_DIR"])
    key = env["OPENAI_API_KEY"]
    completed = False
    active_builds = {}
    # Raw session data stays private. Public CI receives only safe action summaries.
    with (directory / "last-events.jsonl").open("w", encoding="utf-8") as raw, \
         (directory / "last-stderr.log").open("w", encoding="utf-8") as stderr, \
         (directory / "progress.log").open("a", encoding="utf-8") as progress, \
         subprocess.Popen(args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=stderr, encoding="utf-8", errors="replace", bufsize=1) as proc:
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            # An early Pi startup failure must still report stderr and exit status.
            pass
        for line in proc.stdout:
            raw.write(line.replace(key, "[redacted]"))
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            for message in (public_progress(event), build_progress(event, active_builds)):
                if message:
                    message = message.replace(key, "[redacted]")
                    print(message, flush=True)
                    progress.write(message + "\n")
                    progress.flush()
            if event.get("type") == "agent_end":
                completed = any(msg.get("role") == "assistant" and msg.get("stopReason") in ("stop", "toolUse")
                                for msg in event.get("messages", [])[-1:])
        code = proc.wait()
    stderr_path = directory / "last-stderr.log"
    stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace").replace(key, "[redacted]")
    stderr_path.write_text(stderr_text, encoding="utf-8")
    if code or not completed:
        # The failure tail is useful to operators; never publish transcripts.
        message = f"[Agent] Pi did not complete a turn (exit {code})"
        lines = [message]
        lines.extend("[Pi stderr] " + re.sub(r"[\x00-\x1f\x7f]", " ", line).replace("::", ": :")
                     for line in stderr_text[-4000:].splitlines()[-20:])
        with (directory / "progress.log").open("a", encoding="utf-8") as progress:
            for line in lines:
                print(line, flush=True)
                progress.write(line + "\n")
        return code or 1
    return 0


def _declined(base: str) -> bool:
    report = Path("fix_report.md")
    if not report.is_file() or report.is_symlink() or report.stat().st_size > 65536:
        return False
    if not re.search(r"(?m)^Decision: no_safe_fix[ \t]*$", report.read_text(encoding="utf-8")):
        return False
    return git("rev-parse", "HEAD") == base and not git("status", "--porcelain", "--untracked-files=no")


def supervise() -> int:
    """Let the Agent build and iterate; the standard PR CI owns final acceptance."""
    data = native.context()
    base, target = data["base_sha"], data["target_yaml"]
    root = Path.cwd()
    if git("rev-parse", "HEAD") != base or git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Repair must start on the exact clean failed source")
    directory = native.runtime_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "last-result.json").unlink(missing_ok=True)
    command, env = configure_pi(directory / "pi")
    prompt = Path("scripts/ffbuild/autoheal/prompts/repair.md").read_text(encoding="utf-8")
    # Bounded continuation handles incomplete turns, not a second build system.
    for turn in range(3):
        if run_pi(command, env, prompt, resume=bool(turn)):
            prompt = "The previous Pi turn failed. Continue the same incident if possible."
            continue
        try:
            if _declined(base):
                if check_worktree(target, base, root, allow_empty=True):
                    raise ValueError("A declined repair cannot leave candidate changes")
                return 3
            check_worktree(target, base, root)
            if git("rev-parse", "HEAD") != base:
                raise ValueError("Leave the candidate in the worktree; do not commit")
            from .repair import candidate_report
            candidate_report(Path("fix_report.md"))
            result = json.loads((directory / "last-result.json").read_text(encoding="utf-8"))
            if (result.get("tree") != native.candidate_tree(data) or
                    any(result.get(key) != "passed" for key in ("ffmpeg_build", "consumer_compile_link", "binary_inspection"))):
                raise ValueError("No successful representative native build recorded")
            print("[Repair] Candidate and local feedback ready; full PR CI is pending", flush=True)
            return 0
        except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as exc:
            prompt = "Finish the repair within scope and run a representative native build. " + str(exc)[-1000:]
            print("[Repair] " + prompt, flush=True)
    return 6


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    raise SystemExit(supervise())


if __name__ == "__main__":
    main()

"""Unprivileged repair worker; prepares and exports one source-bound candidate."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .scope import check_worktree


def _git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=True)
    return result.stdout.strip()


def prepare_workspace(workspace: dict) -> dict:
    """Generate all authorized baseline Ports and one shared dependency plan."""
    from . import build as native
    from .models import commit_sha, version_name
    from ..versions import generate_ports
    from ..release_trigger import snapshot
    from ..targets import ci_setting
    from ..recipe_plan import global_dependency_plan
    base = commit_sha(workspace["base_sha"])
    if not workspace["targets"] or _git("rev-parse","HEAD") != base:
        raise ValueError("Repair workspace requires its exact nonempty baseline")
    runtime = native.runtime_dir()
    runtime.mkdir(parents=True,exist_ok=True)
    (runtime/"ready.json").unlink(missing_ok=True)
    tag = ci_setting("VCPKG_TAG")
    ports = {}
    triplets = set()
    for version,data in sorted(workspace["targets"].items()):
        if version_name(version) != data["target_yaml"] or data["base_sha"] != base:
            raise ValueError("Target is not bound to the prepared workspace")
        source = data["source_snapshot"]
        if source.get("vcpkg_tag") != tag:
            raise ValueError("Failed source uses a different vcpkg version")
        if not data["triplets"] or not set(data["triplets"]) <= set(native.TRIPLETS):
            raise ValueError("Invalid repair triplets")
        triplets.update(data["triplets"])
        pin = snapshot({k:source[k] for k in ("ref","commit","sha512")}) if version == "master" else None
        ports[version], = generate_ports([version],master=pin,output=runtime/"ports")
    deps = global_dependency_plan(ports,runtime/"dependencies")
    seeds = [s for s in deps["seeds"] if s["triplet"] in triplets]
    if {s["triplet"] for s in seeds} != triplets:
        raise ValueError("Dependency plan does not cover the repair architectures")
    context_file = Path("agent_context.json")
    context_file.write_text(json.dumps(workspace,indent=2),encoding="utf-8")
    contract_file = runtime/"contract.json"
    contract_file.write_text(json.dumps({v:native.contract(port) for v,port in ports.items()},indent=2),encoding="utf-8")
    return {"base":base,"triplets":json.dumps(sorted(triplets)),
            "download_key":deps["download_key"],"download_prefix":deps["download_prefix"],
            "seeds":json.dumps(seeds,separators=(",",":")),
            "context_sha256":hashlib.sha256(context_file.read_bytes()).hexdigest(),
            "contract_sha256":hashlib.sha256(contract_file.read_bytes()).hexdigest()}


def require_ready(workspace: dict) -> None:
    from . import build as native
    if native.context() != workspace:
        raise ValueError("Prepared context differs from authenticated incident")
    if _git("rev-parse", "HEAD") != workspace["base_sha"] or _git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Prepared repair checkout is not the exact clean source")
    ready = json.loads((native.runtime_dir() / "ready.json").read_text(encoding="utf-8"))
    if ready != native.bindings():
        raise ValueError("Dependency environment was not prepared for this incident")


def redact(text: str) -> str:
    key = os.environ.get("OPENAI_API_KEY")
    return text.replace(key, "[redacted]") if key else text


def candidate_report(path: Path) -> str:
    """A human-readable report, not a validation or authorization protocol."""
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 65536:
        raise ValueError("Missing repair report")
    report = redact(path.read_text(encoding="utf-8")).strip()
    if not report or re.search(r"(?m)^Decision: no_safe_fix[ \t]*$", report):
        raise ValueError("Missing candidate repair report")
    return report


def step_summary(text: str) -> None:
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(text + "\n")


def repair(output: Path) -> bool:
    """Run one Agent for the prepared collection, export only validated commits."""
    from . import build as native
    from .projection import authorization
    from .series import export_repair
    workspace = native.context()
    require_ready(workspace)
    base = workspace["base_sha"]
    if output.exists() and any(output.iterdir()):
        raise ValueError("Repair output must be empty")
    env = {**os.environ, "FFBUILD_REPAIR_BASE":base}
    for key in ("GH_TOKEN","GITHUB_TOKEN","GH_ENTERPRISE_TOKEN","GITHUB_ENTERPRISE_TOKEN"):
        env.pop(key,None)
    # The Agent authors local commits; the independent writer owns all remote operations.
    for key,value in (("GIT_AUTHOR_NAME","ffmpeg-dev[bot]"),
                      ("GIT_AUTHOR_EMAIL","295689149+ffmpeg-dev[bot]@users.noreply.github.com"),
                      ("GIT_COMMITTER_NAME","ffmpeg-dev[bot]"),
                      ("GIT_COMMITTER_EMAIL","295689149+ffmpeg-dev[bot]@users.noreply.github.com")):
        env[key] = value
    result = subprocess.run([sys.executable,"-m","ffbuild.autoheal.runner"],env=env,check=False)
    report=Path("fix_report.md")
    if report.is_file() and not report.is_symlink() and report.stat().st_size<=65536:
        logs=native.runtime_dir()/"pi"
        logs.mkdir(parents=True,exist_ok=True)
        (logs/"repair-report.md").write_text(redact(report.read_text(encoding="utf-8")),encoding="utf-8")
    if result.returncode == 3:
        if _git("rev-parse","HEAD") != base or check_worktree(authorization(workspace),base,Path.cwd(),allow_empty=True):
            raise ValueError("Declined repair must leave the source unchanged")
        step_summary("## Repair\nNo safe fix proposed. See repair logs.")
        return False
    if result.returncode:
        raise RuntimeError(f"Agent ended without a candidate (exit {result.returncode})")
    if native.context() != workspace:
        raise ValueError("Prepared context changed during repair")
    record = export_repair(Path.cwd(),workspace,output)
    step_summary(f"## Repair\n\nCompleted {len(record['completed'])} versions; "
                 f"{len(record['unresolved'])} unresolved. Independent PR CI pending.")
    return True

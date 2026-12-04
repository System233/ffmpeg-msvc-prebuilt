"""Unprivileged repair worker; prepares and exports one source-bound candidate."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import github
from .models import validate_triage
from .scope import check_worktree


def _git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=True)
    return result.stdout.strip()


def repair_base(report: dict) -> str:
    """Use the authenticated merge checkout for PR build reproduction.

    The PR head is a delivery parent, not necessarily the tree that failed.
    Historical reports without merge evidence retain their old replay semantics.
    """
    from .models import commit_sha
    source = report["source"]
    pr = report.get("pr")
    if not pr:
        return commit_sha(source["head_sha"])
    head = commit_sha(pr["head_sha"])
    request = source.get("request") or {}
    if "pr_head" not in request and "pr_base" not in request:
        if source.get("run_name") == "Validate":
            raise ValueError("Missing authenticated PR merge checkout")
        return head
    if commit_sha(request["pr_head"]) != head or head != commit_sha(source["head_sha"]):
        raise ValueError("Failed build does not match the PR head")
    commit_sha(request["pr_base"])
    return commit_sha(request["repository_commit"])


def require_merge_checkout(report: dict, *, root: Path | None = None) -> None:
    """Authenticate the exact two parents of the recorded GitHub merge commit."""
    base = repair_base(report)
    request = report["source"].get("request") or {}
    if not report.get("pr") or "pr_base" not in request:
        return
    parents = _git("rev-list", "--parents", "-n", "1", base, cwd=root).split()
    if parents != [base, request["pr_base"], request["pr_head"]]:
        raise ValueError("Failed PR checkout is not the recorded merge of base and head")


def incident_context(report: dict, yaml: str) -> dict:
    from ..versions import TRIPLETS
    incident = validate_triage(report, yaml)
    source = report["source"]
    base = repair_base(report)
    triplets = sorted({job["triplet"] for job in incident.jobs})
    if not triplets or not set(triplets).issubset(TRIPLETS):
        raise ValueError("Invalid incident target architectures")
    logs = Path("error_logs")
    return {
        "target_yaml": incident.yaml, "base_sha": base,
        "workflow_run_id": source["run_id"], "run_attempt": source["run_attempt"],
        "signature": incident.signature,
        "failed_jobs": [job["job_id"] for job in incident.jobs],
        "triplets": triplets,
        "diagnostics": [{
            "job_id": job["job_id"], "variant_id": job["variant_id"],
            "triplet": job.get("triplet"), **{key: job[key] for key in ("recipe_hash", "abi_hash") if key in job},
            "artifact": job["artifact"], "log_directory": (logs / job["artifact"]).as_posix(),
            "failed_steps": job["failed_steps"], "phase": job.get("phase"),
            "classification": job.get("classification"), "signature": job.get("signature"),
            "repairable": job.get("repairable", True), "diagnostic": job.get("diagnostic", ""),
            "build_plan": job.get("build_plan", {}),
        } for job in incident.jobs],
        "source_snapshot": source.get("request", {}),
        "log_directory": str(logs),
        "constraints": "Modify only target YAML and newly-added target-exclusive source patches.",
    }


def prepare_context(report: dict, yaml: str) -> dict:
    data = incident_context(report, yaml)
    base = data["base_sha"]
    trusted = _git("rev-parse", "HEAD")
    _git("fetch", "origin", base)
    require_merge_checkout(report)
    # Check trusted tooling before changing the checkout.
    # Workflow code is from trusted main. An older/incompatible failed run must
    # be rebuilt with current tools, not execute different code with Agent secrets.
    if _git("diff", "--name-only", trusted, base, "--", "scripts", "ports", "triplets",
            "pyproject.toml", "requirements.txt", "vcpkg-configuration.json",
            ".agents/skills/ffmpeg-autoheal", ".agents/skills/ffmpeg-autoheal-audit", ".github/actions",
            ".github/workflows/build-release.yml", ".github/workflows/build-version.yml", ".github/ci.env"):
        raise ValueError("Failed source uses different build/repair tooling; rebuild with current main")
    _git("checkout", "--detach", base)
    if _git("rev-parse", "HEAD").lower() != base.lower():
        raise ValueError("Cannot reproduce failed source commit")
    if _git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Repair requires unmodified tracked repository files")
    for job in data["diagnostics"]:
        if job["artifact"]:
            try:
                github.download_artifact(data["workflow_run_id"], job["artifact"], Path(job["log_directory"]))
            except (OSError, RuntimeError) as exc:
                print(f"Warning: original diagnostic unavailable: {job['artifact']}: {exc}", flush=True)
    Path("agent_context.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    Path("failed_steps_hint.txt").write_text("\n".join(
        " / ".join(job["failed_steps"]) for job in data["diagnostics"]
    ), encoding="utf-8")
    return data


def prepare(report: dict, yaml: str) -> dict:
    """Generate the immutable baseline and reuse the original cache keys."""
    from . import build as native
    from ..versions import generate_ports, GENERATED_PORTS
    from ..port import ffmpeg_port_name
    data = prepare_context(report, yaml)
    runtime = native.runtime_dir()
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "ready.json").unlink(missing_ok=True)
    from ..release_trigger import snapshot
    from ..targets import ci_setting
    source = data["source_snapshot"]
    pin = snapshot({k: source[k] for k in ("ref", "commit", "sha512")}) if yaml == "master" else None
    download_deps = source.get("download_deps")
    if not isinstance(download_deps, str) or not re.fullmatch(r"[0-9a-f]{64}", download_deps):
        raise ValueError("Invalid original source download cache identity")
    tag = ci_setting("VCPKG_TAG")
    if source.get("vcpkg_tag") != tag:
        raise ValueError("Failed source uses a different vcpkg version")
    generate_ports([yaml], master=pin)
    seeds = []
    for triplet in data["triplets"]:
        prefix = f"ffbuild-seed-{tag}-{triplet}-"
        key = source.get("seed_keys", {}).get(triplet, "")
        if not key.startswith(prefix):
            key = prefix + "repair"
        seeds.append({"key": key, "prefix": prefix})
    contract = native.contract(GENERATED_PORTS / ffmpeg_port_name(yaml))
    contract_file = runtime / "contract.json"
    contract_file.write_text(json.dumps(contract, indent=2), encoding="utf-8")
    return {"base": data["base_sha"], "triplets": json.dumps(data["triplets"]),
            "download_deps": download_deps, "seeds": json.dumps(seeds, separators=(",", ":")),
            "context_sha256": hashlib.sha256(Path("agent_context.json").read_bytes()).hexdigest(),
            "contract_sha256": hashlib.sha256(contract_file.read_bytes()).hexdigest()}


def require_ready(data: dict) -> None:
    from . import build as native
    if native.context() != data:
        raise ValueError("Prepared context differs from authenticated incident")
    if _git("rev-parse", "HEAD") != data["base_sha"] or _git("status", "--porcelain", "--untracked-files=no"):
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


def repair(report: dict, yaml: str, output: Path) -> None:
    """Run the Agent, then export only its scoped diff. CI verifies it later."""
    from . import build as native
    incident = validate_triage(report, yaml)
    source = report["source"]
    data = incident_context(report, yaml)
    base = data["base_sha"]
    require_ready(data)
    output.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "FFBUILD_REPAIR_TARGET": incident.yaml, "FFBUILD_REPAIR_BASE": base}
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    result = subprocess.run([sys.executable, "-m", "ffbuild.autoheal.runner"], env=env, check=False)
    identity = {"schema": 3, "yaml": yaml, "run_id": source["run_id"],
                "run_attempt": source["run_attempt"], "base_sha": base}
    if result.returncode == 3:
        if _git("rev-parse", "HEAD") != base or check_worktree(yaml, base, Path.cwd(), allow_empty=True):
            raise ValueError("Declined repair must leave the source unchanged")
        text = redact(Path("fix_report.md").read_text(encoding="utf-8"))
        (output / "manifest.json").write_text(json.dumps(dict(identity, decision="no_safe_fix")), encoding="utf-8")
        (output / "repair-report.md").write_text(text, encoding="utf-8")
        step_summary("## Repair\nNo safe fix proposed. See the repair report.")
        return
    if result.returncode:
        raise RuntimeError(f"Agent ended without a candidate (exit {result.returncode})")
    paths = sorted(check_worktree(yaml, base, Path.cwd()))
    if _git("rev-parse", "HEAD") != base:
        raise ValueError("Agent must leave a worktree candidate")
    _git("add", "--", *paths)
    _git("diff", "--cached", "--check")
    tree = _git("write-tree")
    if _git("diff", "--name-only"):
        raise ValueError("Candidate has unstaged tracked changes")
    patch = subprocess.check_output(["git", "diff", "--cached", "--binary", "--full-index", "--no-ext-diff", base])
    key = os.environ.get("OPENAI_API_KEY")
    if not patch or (key and key.encode("utf-8") in patch):
        raise ValueError("Empty or credential-containing candidate")
    description = candidate_report(Path("fix_report.md"))
    # Local feedback is not independent verification. It is supplied to the
    # reviewer as supporting evidence, never used to authorize a merge.
    feedback = json.loads((native.runtime_dir() / "last-result.json").read_text(encoding="utf-8"))
    if feedback.get("tree") != tree:
        raise ValueError("Final candidate differs from the local build feedback")
    text = description + "\n\nFull independent PR CI: pending.\n"
    report_bytes = text.encode("utf-8")
    manifest = dict(identity, decision="candidate", tree=tree, paths=paths,
                    patch_sha256=hashlib.sha256(patch).hexdigest(),
                    report_sha256=hashlib.sha256(report_bytes).hexdigest(),
                    local_feedback=json.loads(redact(json.dumps(feedback))))
    (output / "repair.patch").write_bytes(patch)
    (output / "repair-report.md").write_bytes(report_bytes)
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"[Repair] Candidate ready: {len(paths)} changed files; independent PR CI pending.", flush=True)
    step_summary(f"## Repair: FFmpeg {yaml}\n\nCandidate exported; {len(paths)} changed files. Full PR CI pending.")

"""Unprivileged repair worker; prepares and verifies one source-bound candidate."""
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
from .ledger import native_validation_summary
from ..markdown import render_template
from .scope import check_worktree


def _git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=True)
    return result.stdout.strip()


def _changed(commit: str = "HEAD") -> list[tuple[str, str]]:
    rows = _git("diff-tree", "--no-commit-id", "--name-status", "-r", commit).splitlines()
    result = []
    for row in rows:
        parts = row.split("\t")
        if len(parts) != 2:
            raise ValueError("Rename / nonstandard file delta rejected")
        result.append((parts[0], parts[1]))
    return result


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
            "triplet": job.get("triplet"), "abi_hash": job["abi_hash"],
            "artifact": job["artifact"], "log_directory": (logs / job["artifact"]).as_posix(),
            "failed_steps": job["failed_steps"], "phase": job.get("phase"),
            "classification": job.get("classification"), "signature": job.get("signature"),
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
    # Check before changing any checkout. Verify never changes its trusted root.
    # Workflow code is from trusted main. An older/incompatible failed run must
    # be rebuilt with current tools, not execute different code with Agent secrets.
    if _git("diff", "--name-only", trusted, base, "--", "scripts", "ports", "triplets",
            "pyproject.toml", "requirements.txt", "vcpkg-configuration.json",
            ".agents/skills/ffmpeg-autoheal", ".agents/skills/ffmpeg-autoheal-audit", ".github/actions",
            ".github/workflows/build-release.yml", ".github/ci.env"):
        raise ValueError("Failed source uses different build/repair tooling; rebuild with current main")
    from ..versions import ROOT, verification_source_root
    candidate = verification_source_root()
    if candidate != ROOT:
        if candidate.exists():
            raise ValueError("Verification candidate directory already exists")
        candidate.parent.mkdir(parents=True, exist_ok=True)
        _git("worktree", "add", "--detach", str(candidate), base)
    else:
        _git("checkout", "--detach", base)
    location = {"cwd": candidate} if candidate != ROOT else {}
    if _git("rev-parse", "HEAD", **location).lower() != base.lower():
        raise ValueError("Cannot reproduce failed source commit")
    if _git("status", "--porcelain", "--untracked-files=no", **location):
        raise ValueError("Repair requires unmodified tracked repository files")
    for job in data["diagnostics"]:
        if job["artifact"]:
            github.download_artifact(data["workflow_run_id"], job["artifact"], Path(job["log_directory"]))
    Path("agent_context.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    Path("failed_steps_hint.txt").write_text("\n".join(
        " / ".join(job["failed_steps"]) for job in data["diagnostics"]
    ), encoding="utf-8")
    return data


def prepare(report: dict, yaml: str) -> dict:
    """Generate the exact Seed key and immutable baseline before restoring caches."""
    from . import build as native
    from ..versions import generate_ports, GENERATED_PORTS
    from ..port import ffmpeg_port_name
    data = prepare_context(report, yaml)
    runtime = native.runtime_dir()
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "ready.json").unlink(missing_ok=True)
    # Reproduce the original dependency Seed, including Master only if pinned.
    from ..release_trigger import snapshot
    source = data["source_snapshot"]
    seed_master = source.get("seed_master")
    pin = snapshot(seed_master) if yaml == "master" or seed_master is not None else None
    download_deps = source.get("download_deps")
    if not isinstance(download_deps, str) or not re.fullmatch(r"[0-9a-f]{64}", download_deps):
        raise ValueError("Invalid original source download cache identity")
    if source.get("vcpkg_tag") != os.environ["VCPKG_TAG"]:
        raise ValueError("Failed source uses a different vcpkg version")
    generate_ports(master=pin)
    contract = native.contract(GENERATED_PORTS / ffmpeg_port_name(yaml))
    contract_file = runtime / "contract.json"
    contract_file.write_text(json.dumps(contract, indent=2), encoding="utf-8")
    return {"base": data["base_sha"], "triplets": json.dumps(data["triplets"]),
            "download_deps": download_deps,
            "context_sha256": hashlib.sha256(Path("agent_context.json").read_bytes()).hexdigest(),
            "contract_sha256": hashlib.sha256(contract_file.read_bytes()).hexdigest()}


def require_ready(data: dict) -> None:
    from . import build as native
    if native.context() != data:
        raise ValueError("Prepared context differs from authenticated incident")
    from ..versions import ROOT, source_root
    candidate = source_root() if source_root() != ROOT else Path.cwd()
    if _git("rev-parse", "HEAD", cwd=candidate) != data["base_sha"] or _git("status", "--porcelain", "--untracked-files=no", cwd=candidate):
        raise ValueError("Prepared repair checkout is not the exact clean source")
    ready = json.loads((native.runtime_dir() / "ready.json").read_text(encoding="utf-8"))
    if ready != native.bindings():
        raise ValueError("Dependency environment was not prepared for this incident")


def redact(text: str) -> str:
    key = os.environ.get("OPENAI_API_KEY")
    return text.replace(key, "[redacted]") if key else text


def candidate_report(path: Path, target: str) -> dict[str, str]:
    """Validate only the public report contract, not the semantic checklist."""
    from ..messages import repair_title
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 65536:
        raise ValueError("Missing bounded fix_report.md")
    report = redact(path.read_text(encoding="utf-8"))
    result = {}
    fields = {"Decision": ("decision", 20), "Title": ("subject", 120),
              "Root cause": ("root_cause_hypothesis", 300), "Repair rationale": ("repair_rationale", 1200)}
    for label, (key, limit) in fields.items():
        values = re.findall(r"(?m)^" + re.escape(label) + r":[ \t]*([^\r\n]*)$", report)
        if len(values) != 1 or not values[0].strip() or len(values[0].strip()) > limit:
            raise ValueError(f"Report must include one bounded {label} field")
        result[key] = values[0].strip()
    if result.pop("decision") != "candidate":
        raise ValueError("Candidate report must declare Decision: candidate")
    if repair_title(target, result["subject"]) != result["subject"]:
        raise ValueError("Report title must be a valid target-specific fix commit subject")
    return result


def write_candidate(output: Path, manifest: dict, patch: bytes, report: dict, yaml: str) -> None:
    """Write a report based on the validation evidence supplied by its controller."""
    incident = validate_triage(report, yaml)
    source = report["source"]
    output.mkdir(parents=True, exist_ok=True)
    (output / "repair.patch").write_bytes(patch)
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    validation = "\n".join(f"- {line}" for line in native_validation_summary(manifest["validation"]))
    if origin := manifest.get("verification_origin"):
        validation = (f"Fresh Windows Verify Runner: run {origin['run_id']}, attempt {origin['run_attempt']}.\n\n" + validation)
    else:
        validation = "In-session supervisor results; isolated verification is pending.\n\n" + validation
    markdown = render_template("repair-report.md", target=incident.yaml, source_run=source.get("url", source["run_id"]),
                               failed_units="\n".join(f"- {job['triplet']} / {job['variant_id']}" for job in incident.jobs),
                               hypothesis=manifest["root_cause_hypothesis"], rationale=manifest["repair_rationale"],
                               changes="\n".join(f"- {path}" for path in manifest["paths"]),
                               validation=validation)
    (output / "repair-report.md").write_text(markdown + "\n", encoding="utf-8")


def repair(report: dict, yaml: str, output: Path) -> None:
    """Run the Pi session after preflight, then export only verified changes."""
    from . import build as native
    incident = validate_triage(report, yaml)
    source = report["source"]
    data = incident_context(report, yaml)
    base_sha = data["base_sha"]
    require_ready(data)
    env = {**os.environ, "FFBUILD_REPAIR_TARGET": incident.yaml, "FFBUILD_REPAIR_BASE": base_sha}
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    result = subprocess.run(
        [sys.executable, "-m", "ffbuild.autoheal.runner"], env=env, check=False,
    )
    if result.returncode == 3:
        if (_git("rev-parse", "HEAD").lower() != base_sha.lower() or
                _git("status", "--porcelain", "--untracked-files=no")):
            raise ValueError("Declined repair must leave the source unchanged")
        report_path = Path("fix_report.md")
        if not report_path.is_file() or report_path.is_symlink() or report_path.stat().st_size > 65536:
            raise ValueError("Missing safe-decline report")
        report_text = redact(report_path.read_text(encoding="utf-8", errors="replace"))
        if not re.search(r"(?m)^Decision: no_safe_fix[ \t]*$", report_text):
            raise ValueError("Missing explicit safe-decline decision")
        output.mkdir(parents=True, exist_ok=True)
        (output / "manifest.json").write_text(json.dumps({
            "schema": 1, "decision": "no_safe_fix", "yaml": yaml,
            "signature": incident.signature, "run_id": source["run_id"],
            "run_attempt": source["run_attempt"], "base_sha": base_sha,
        }, indent=2) + "\n", encoding="utf-8")
        (output / "repair-report.md").write_text(report_text, encoding="utf-8")
        print("Diagnosis completed without an authorized repair candidate.")
        return
    if result.returncode:
        reason = {5: "environment_failed"}.get(result.returncode, "agent_failed")
        raise RuntimeError(f"Pi repair ended without verified candidate: {reason}")
    paths = check_worktree(incident.yaml, base_sha, Path.cwd())
    changes = _changed()
    if (_git("status", "--porcelain", "--untracked-files=no") or
            _git("rev-list", "--count", f"{base_sha}..HEAD") != "1" or
            set(paths) != {path for _, path in changes}):
        raise ValueError("Supervisor must commit the complete verified candidate exactly once")
    evidence = json.loads((native.runtime_dir() / "verification.json").read_text(encoding="utf-8"))
    native.validate_evidence(evidence, data)
    if (evidence["candidate"] != _git("rev-parse", "HEAD")
            or evidence["tree"] != _git("rev-parse", "HEAD^{tree}")):
        raise ValueError("Verified candidate tree differs from the submitted commit")
    patch = subprocess.check_output(["git", "format-patch", "-1", "--stdout", "--binary"])
    if not patch or b"diff --git " not in patch:
        raise ValueError("Missing candidate Git patch")
    key = os.environ.get("OPENAI_API_KEY")
    if key and key.encode("utf-8") in patch:
        raise ValueError("Refusing to publish a patch containing the API key")
    for check in evidence["checks"]:
        check["reason"] = redact(check["reason"])
    paths = [path for _, path in changes]
    fields = candidate_report(Path("fix_report.md"), incident.yaml)
    if fields["subject"] != _git("show", "-s", "--format=%s", "HEAD"):
        raise ValueError("Report title differs from verified candidate commit")
    manifest = {
        "schema": 2, "yaml": incident.yaml, "signature": incident.signature,
        "run_id": source["run_id"], "run_attempt": source["run_attempt"],
        "base_sha": base_sha, "patch_sha256": hashlib.sha256(patch).hexdigest(),
        "paths": paths, **fields, "validation": evidence,
    }
    write_candidate(output, manifest, patch, report, yaml)


def verify_proposal(report: dict, yaml: str, proposal: Path, output: Path, *, inspect: bool = False) -> bool:
    """Fresh Runner gate: replay only the patch and regenerate native evidence.

    The input manifest and original validation claims are untrusted. A decline
    is a no-op. A candidate must build in this separately prepared checkout.
    """
    from .audit import candidate_identity, check_contract, check_source_patches, require_static_binding
    from . import build as native
    from ..versions import ROOT, source_root
    candidate = source_root() if source_root() != ROOT else Path.cwd()
    binding, manifest, patch = candidate_identity(report, yaml, proposal, require_independent=False)
    require_static_binding(binding)
    if patch is None:
        output.mkdir(parents=True, exist_ok=True)
        (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return False
    if inspect:
        return True
    data = incident_context(report, yaml)
    require_ready(data)
    plan = native.validate_plan({"checks": [{key: item[key] for key in ("spec", "jobs", "reason")}
                                               for item in manifest["validation"]["checks"]]}, data)
    # Replay a private copy of the exact authenticated input bytes, never the
    # Agent's working directory, generated ports, binaries, or dependency cache.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="ffbuild-verify-") as tmp:
        patch_path = Path(tmp) / "candidate.patch"
        patch_path.write_bytes(patch)
        _git("apply", "--index", "--check", str(patch_path), cwd=candidate)
        _git("apply", "--index", str(patch_path), cwd=candidate)
    base = binding["base_sha"]
    tree = _git("write-tree", cwd=candidate)
    paths = check_worktree(yaml, base, candidate)
    if tree != binding["candidate_tree"] or set(paths) != set(manifest["paths"]):
        raise ValueError("Proposal tree/scope differs from declared candidate")
    check_source_patches(candidate, paths)
    from .scope import _tree
    with tempfile.TemporaryDirectory(prefix="ffbuild-verify-baseline-") as tmp:
        before = Path(tmp) / "baseline"
        _tree(candidate, base, before)
        original, _ = check_contract(yaml, before, candidate, data)
        native.validate_evidence(manifest["validation"], data, configuration=original)
    checks = []
    for item in plan:
        result = native.build(item["spec"], clean=True)
        checks.append(dict(result, jobs=item["jobs"], reason=item["reason"]))
    if (_git("write-tree", cwd=candidate) != tree or _git("diff", "--name-only", cwd=candidate) or
            _git("rev-parse", "HEAD", cwd=candidate) != base or
            set(check_worktree(yaml, base, candidate)) != set(paths)):
        raise ValueError("Candidate changed during isolated verification")
    evidence = {"schema": 1, "candidate": manifest["validation"]["candidate"], "tree": tree, "checks": checks}
    native.validate_evidence(evidence, data)
    origin = {"kind": "isolated_runner", "run_id": int(os.environ["GITHUB_RUN_ID"]),
              "run_attempt": int(os.environ["GITHUB_RUN_ATTEMPT"])}
    verified = dict(manifest, validation=evidence, verification_origin=origin)
    write_candidate(output, verified, patch, report, yaml)
    return True

"""Transport an Agent-authored, version-scoped linear commit series for review."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from tempfile import TemporaryDirectory
from pathlib import Path

from .models import commit_sha
from .scope import check_series, check_worktree

MAX_BUNDLE = 16 * 1024 * 1024
MAX_MANIFEST = 256 * 1024
MAX_REPAIR = 8 * 1024 * 1024


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root, text=True, encoding="utf-8").strip()


def file_digest(path: Path, limit: int) -> str:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > limit:
        raise ValueError("Missing, unsafe or oversized candidate file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def binding(root: Path, base: str, head: str, authorized: dict[str, bool]) -> dict:
    commits = check_series(base, head, authorized, root)
    return {"schema":1, "base":commit_sha(base), "head":commit_sha(head),
            "tree":commits[-1]["tree"], "commits":commits}


def _write_bundle(root: Path, manifest: dict, output: Path) -> dict:
    output = output.resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("Candidate output must be empty")
    output.mkdir(parents=True, exist_ok=True)
    bundle = output/"candidate.bundle"
    base, head = manifest["base"], manifest["head"]
    if git(root,"rev-parse","HEAD") != head:
        raise ValueError("Candidate head moved before export")
    git(root,"bundle","create",str(bundle),f"{base}..HEAD")
    if git(root,"bundle","list-heads",str(bundle)).splitlines() != [f"{head} HEAD"]:
        raise ValueError("Candidate bundle must contain only its exact HEAD")
    manifest["bundle_sha256"] = file_digest(bundle,MAX_BUNDLE)
    (output/"series.json").write_text(json.dumps(manifest,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    return manifest


def candidate(root: Path, base: str, authorized: dict[str,bool]) -> dict:
    if git(root,"status","--porcelain","--untracked-files=no"):
        raise ValueError("Commit the complete candidate before export")
    head = commit_sha(git(root,"rev-parse","HEAD"))
    manifest = binding(root,base,head,authorized)
    check_worktree(authorized,base,root)
    return manifest


def export(root: Path, base: str, authorized: dict[str, bool], output: Path) -> dict:
    """Export Git objects, not a squash patch or auditor-authored commit message."""
    return _write_bundle(root,candidate(root,base,authorized),output)


def repair_feedback(root: Path, workspace: dict) -> tuple[dict,dict]:
    """Recheck every completed commit against the final pinned version recipe."""
    from . import build as native
    from .projection import authorization
    authorized = authorization(workspace)
    manifest = candidate(root,workspace["base_sha"],authorized)
    completed = {}
    for entry in manifest["commits"]:
        version = entry["target"]
        completed[version] = native.successful_feedback(version,workspace)
    if git(root,"rev-parse","HEAD") != manifest["head"] or git(root,"status","--porcelain","--untracked-files=no"):
        raise ValueError("Candidate moved while checking native feedback")
    check_worktree(authorized,workspace["base_sha"],root)
    return manifest,completed


def export_repair(root: Path, workspace: dict, output: Path) -> dict:
    """Package completed Agent-authored commits and version-local feedback.

    No missing version is represented as a passing candidate. The final PR
    matrix remains independent of these untrusted local build results.
    """
    from .repair import candidate_report, redact
    manifest,feedback = repair_feedback(root,workspace)
    description = candidate_report(root/"fix_report.md")
    # No credential is provisioned to the Repair Runner. Reject recognizable
    # credential material without fetching or comparing any real secret.
    contents = git(root,"diff","--binary","--full-index",manifest["base"],manifest["head"])
    messages = git(root,"log","--format=%B",f"{manifest['base']}..{manifest['head']}")
    from .trace import TOKEN, PEM, URL_AUTH, BEARER
    if any(pattern.search(contents) or pattern.search(messages)
           for pattern in (TOKEN, PEM, URL_AUTH, BEARER)):
        raise ValueError("Candidate contains recognizable credential material")
    collection = workspace["collection_sha256"]
    if not isinstance(collection,str) or len(collection)!=64 or any(c not in "0123456789abcdef" for c in collection):
        raise ValueError("Missing trusted collection binding")
    output = output.resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("Candidate output must be empty")
    output.parent.mkdir(parents=True,exist_ok=True)
    # Do not leave a partially valid bundle if evidence serialization fails.
    with TemporaryDirectory(prefix=".repair-candidate-",dir=output.parent) as temp:
        stage = Path(temp)/"candidate"
        _write_bundle(root,manifest,stage)
        report = stage/"repair-report.md"
        report.write_text(description+"\n\nFull independent PR CI: pending.\n",encoding="utf-8")
        record = {"schema":1,"collection_sha256":collection,
                  "series_sha256":file_digest(stage/"series.json",MAX_MANIFEST),
                  "report_sha256":file_digest(report,128*1024),
                  "completed":json.loads(redact(json.dumps(feedback))),
                  "unresolved":sorted(set(workspace["targets"])-set(feedback))}
        text = json.dumps(record,indent=2,ensure_ascii=False)+"\n"
        if len(text.encode("utf-8")) > MAX_REPAIR:
            raise ValueError("Repair feedback exceeds artifact budget")
        (stage/"repair.json").write_text(text,encoding="utf-8")
        if output.exists():
            output.rmdir()
        stage.rename(output)
    return record


def replay(root: Path, base: str, authorized: dict[str, bool], candidate: Path) -> dict:
    """Import inert Git objects into a trusted repository and rederive the binding.

    No checkout, hook, candidate command, or remote write is performed.
    Authorization comes from the trusted caller, never the candidate manifest.
    """
    manifest_file = candidate/"series.json"
    file_digest(manifest_file, MAX_MANIFEST)
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if (not isinstance(manifest,dict) or manifest.get("schema") != 1
            or manifest.get("base") != commit_sha(base)):
        raise ValueError("Candidate series differs from its authorized base")
    head = commit_sha(manifest["head"])
    bundle = (candidate/"candidate.bundle").absolute()
    if file_digest(bundle, MAX_BUNDLE) != manifest.get("bundle_sha256"):
        raise ValueError("Candidate bundle digest differs")
    if git(root, "bundle", "list-heads", str(bundle)).splitlines() != [f"{head} HEAD"]:
        raise ValueError("Candidate bundle contains unexpected refs")
    git(root, "bundle", "verify", str(bundle))
    git(root, "fetch", "--no-tags", "--no-write-fetch-head", str(bundle), "HEAD")
    actual = binding(root, base, head, authorized)
    actual["bundle_sha256"] = manifest["bundle_sha256"]
    if actual != manifest:
        raise ValueError("Replayed commit sequence differs from candidate binding")
    return actual


def replay_repair(root: Path, workspace: dict, directory: Path) -> tuple[dict,dict]:
    """Independently bind the entire collected candidate without executing it."""
    if {p.name for p in directory.iterdir()} != {"repair.json","repair-report.md","series.json","candidate.bundle"}:
        raise ValueError("Unexpected repair artifact contents")
    file = directory/"repair.json"
    file_digest(file,MAX_REPAIR)
    record = json.loads(file.read_text(encoding="utf-8"))
    expected = {"schema":1,"collection_sha256":workspace["collection_sha256"],
                "series_sha256":file_digest(directory/"series.json",MAX_MANIFEST),
                "report_sha256":file_digest(directory/"repair-report.md",128*1024)}
    if (not isinstance(record,dict) or set(record) != {*expected,"completed","unresolved"}
            or any(record.get(k)!=v for k,v in expected.items())):
        raise ValueError("Repair artifact differs from its collection or series binding")
    from .projection import authorization
    authorized = authorization(workspace)
    manifest = replay(root,workspace["base_sha"],authorized,directory)
    completed = {entry["target"] for entry in manifest["commits"]}
    if (not isinstance(record["completed"],dict) or set(record["completed"]) != completed
            or record["unresolved"] != sorted(set(authorized)-completed)):
        raise ValueError("Repair feedback differs from the committed version set")
    for version,feedback in record["completed"].items():
        if (not isinstance(feedback,list) or not feedback or
                any(r.get("yaml") != version or any(r.get(k)!="passed" for k in
                    ("ffmpeg_build","consumer_compile_link","binary_inspection")) for r in feedback)):
            raise ValueError("Incomplete representative feedback")
    return manifest,record

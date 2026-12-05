"""Publish verified release assets, then record them in the local data checkout."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from urllib.parse import quote
from pathlib import Path

from .identity import record_release_tag, date_suffix, file_sha256, PACKAGE_FORMAT_VERSION
from .state import PublishedState
from .process import git_text
from . import catalog, github
from .distribution import prepare_batch, verify_distribution


def _run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), cwd=cwd, check=True, text=True)


def _stable_release_order(release: dict) -> tuple[tuple[int, ...], str, int, str]:
    """Order public stable releases by FFmpeg version, then same-version batch."""
    tag = release.get("tag_name")
    if not isinstance(tag, str):
        raise ValueError("Release has no tag")
    match = re.fullmatch(r"ffmpeg-(\d+(?:\.\d+){1,2})(?:-(\d{6})(?:R([2-9]|[1-9][0-9]+))?|-r([1-9][0-9]*))?", tag)
    if not match:
        raise ValueError(f"Release is not a stable version tag: {tag}")
    version = tuple(int(part) for part in match[1].split("."))
    version = version + (0,) * (3 - len(version))
    day = match[2] or "000000"
    revision = int(match[3] or match[4] or 0)
    return version, day, revision, tag


def _reconcile_latest_release(tag: str, *, snapshot: bool) -> str | None:
    """Make GitHub's Latest marker follow the highest published stable FFmpeg version."""
    repo = os.environ["GITHUB_REPOSITORY"]
    releases = github.list_releases()
    stable = []
    for release in releases:
        if not isinstance(release, dict) or type(release.get("id")) is not int:
            raise ValueError("Malformed GitHub Release while selecting Latest")
        if release.get("draft") is not False or release.get("prerelease") is not False:
            continue
        try:
            order = _stable_release_order(release)
        except ValueError:
            # Old snapshot/dev tags are never eligible for Latest.
            continue
        stable.append((order, release))
    if not stable:
        if snapshot:
            return None  # a snapshot-only repository has no eligible Latest
        raise ValueError("No published stable FFmpeg Release is available for Latest")
    winner = max(stable, key=lambda item: item[0])[1]
    result = github.write_release(f"repos/{repo}/releases/{winner['id']}", "PATCH",
                            {"make_latest": "true"})
    if (result.get("id") != winner["id"] or result.get("tag_name") != winner["tag_name"]
            or result.get("draft") is not False or result.get("prerelease") is not False):
        raise ValueError("GitHub did not confirm the selected stable Latest Release")
    if snapshot and winner["tag_name"] == tag:
        raise ValueError("A snapshot was incorrectly selected as Latest")
    return winner["tag_name"]


def _staging_marker(batch: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", batch):
        raise ValueError("Invalid verified release batch identity")
    return f"<!-- ffbuild-staging-batch:{batch} -->"


def _create_draft(tag: str, title: str, notes: str, *, snapshot: bool,
                  target_commitish: str | None = None, batch: str | None = None) -> dict:
    """Create a transient upload session, never a build placeholder."""
    repo = os.environ["GITHUB_REPOSITORY"]
    snapshot_tag = tag.startswith("ffmpeg-master-") or "-g" in tag or "-dev-" in tag
    if snapshot != snapshot_tag:
        raise ValueError("Snapshot tag and prerelease state must agree")
    fields = {"tag_name": tag, "name": title, "body": notes,
              "draft": True, "prerelease": bool(snapshot)}
    if target_commitish is None:
        # Legacy callers must use a pre-existing tag.
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/git/ref/tags/{quote(tag, safe='')}"],
            capture_output=True, text=True, check=True,
        )
        if json.loads(result.stdout).get("ref") != f"refs/tags/{tag}":
            raise ValueError(f"Release requires an existing verified tag: {tag}")
    else:
        if not re.fullmatch(r"[0-9a-f]{40}", target_commitish) or batch is None:
            raise ValueError("Staging requires the verified source and batch")
        fields["target_commitish"] = target_commitish
        fields["body"] = notes + "\n\n" + _staging_marker(batch)
    if snapshot:
        fields["make_latest"] = "false"
    release = github.write_release(f"repos/{repo}/releases", "POST", fields)
    return github.verify_release_identity(release, tag, snapshot=snapshot, draft=True)


def _owned_staging(release: dict, *, commit: str | None, batch: str) -> bool:
    body = release.get("body")
    return (commit is not None and release.get("draft") is True and release.get("target_commitish") == commit
            and isinstance(body, str) and body.endswith(_staging_marker(batch)))


def _discard_staging(release_id: int, tag: str, *, snapshot: bool) -> None:
    """Rollback only an unpublished upload session, never a public release/tag."""
    current = github.release_by_id(release_id, tag, snapshot=snapshot)
    if not current["draft"]:
        # The publish request may have succeeded despite a lost response.
        return
    github.delete_release(release_id)


def _publish_draft(release_id: int, tag: str, *, snapshot: bool, notes: str | None = None) -> None:
    repo = os.environ["GITHUB_REPOSITORY"]
    fields: dict = {"draft": False, "prerelease": bool(snapshot)}
    if notes is not None:
        fields["body"] = notes
    if snapshot:
        fields["make_latest"] = "false"
    result = github.write_release(f"repos/{repo}/releases/{release_id}", "PATCH", fields)
    github.verify_release_identity(result, tag, release_id=release_id, snapshot=snapshot, draft=False)


def _download_urls(assets: dict[str, dict], expected: set[str]) -> dict[str, str]:
    if set(assets) != expected:
        raise ValueError("Download URL asset set differs from verified release")
    return {name:catalog.validate_asset_url(info.get("browser_download_url"))
            for name,info in assets.items()}


def _confirm_asset(tag: str, file: Path, existing: dict, *, verified: dict | None = None) -> None:
    """Never trust an existing same-name release archive without equality."""
    size = file.stat().st_size if verified is None else verified["size"]
    if size != existing.get("size"):
        raise ValueError(f"Immutable Release asset has different size: {file.name}")
    digest = existing.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"Missing or invalid Release asset digest: {file.name}")
    expected = "sha256:" + file_sha256(file) if verified is None else verified["digest"]
    if digest != expected:
        raise ValueError(f"Immutable Release asset content differs: {file.name}")


def _release_assets(tag: str, files: list[Path], *, upstream_version: str,
                    snapshot: bool = False,
                    records: list[dict] | None = None,
                    target_commitish: str | None = None, batch: str | None = None,
                    write_tag: Callable[[], None] | None = None) -> dict[str, str]:
    """Upload one fully verified batch, then publish its tag and Release."""
    if not files:
        raise ValueError("A Release must contain at least one ZIP")
    wanted = {path.name for path in files}
    if len(wanted) != len(files):
        raise ValueError("Duplicate local asset filename")
    for file in files:
        if not file.is_file() or file.name in {".", ".."} or "/" in file.name or "\\" in file.name:
            raise ValueError("Invalid Release asset")
    # Callers with records have already checked these exact local archives.
    verified = ({asset["file"]: asset for record in records for asset in record["assets"].values()}
                if records is not None else
                {file.name: {"size": file.stat().st_size, "digest": "sha256:" + file_sha256(file)} for file in files})
    if set(verified) != wanted:
        raise ValueError("Verified release asset set differs from local files")
    for file in files:
        if file.stat().st_size != verified[file.name]["size"]:
            raise ValueError(f"Verified release asset size changed: {file.name}")

    if (target_commitish is None) != (batch is None):
        raise ValueError("Staging requires the verified source and batch")
    if write_tag is not None and batch is None:
        raise ValueError("A deferred publication tag requires a verified batch")

    release = github.release_by_tag(tag)
    owned_id = None
    attempted_create = False
    title = notes = ""
    if release is None or batch is not None:
        from .messages import release_message
        title, notes = release_message(tag, upstream_version, snapshot=snapshot, records=records,
            repo=os.environ.get("GITHUB_REPOSITORY", ""), run_id=os.environ.get("GITHUB_RUN_ID", ""),
            attempt=os.environ.get("GITHUB_RUN_ATTEMPT", ""))
    try:
        if release is None:
            attempted_create = True
            release = _create_draft(tag, title, notes, snapshot=snapshot,
                                    **({"target_commitish":target_commitish,"batch":batch}
                                       if batch is not None else {}))
            owned_id = release["id"]
        else:
            release = github.release_by_id(release["id"], tag, snapshot=snapshot)
            # A staging session may only be resumed by its exact batch.
            owned = batch is not None and _owned_staging(release, commit=target_commitish, batch=batch)
            if write_tag is not None and not owned:
                raise ValueError("Release exists without the expected verified tag")
            if batch is not None and release["draft"] and not owned:
                raise ValueError("Draft belongs to a different publication batch")
            if owned:
                owned_id = release["id"]

        existing = github.release_asset_list(release["id"])
        # Public releases are immutable. Verify every existing collision before upload.
        if set(existing) - wanted or (not release["draft"] and set(existing) != wanted):
            raise ValueError(f"Immutable dated Release already exists with different assets: {tag}")
        for file in files:
            if file.name in existing:
                _confirm_asset(tag, file, existing[file.name], verified=verified[file.name])
        for file in files:
            if file.name not in existing:
                github.upload_release_asset(release["id"], file)
        if release["draft"]:
            final = github.release_asset_list(release["id"])
            if set(final) != wanted:
                raise ValueError(f"Release upload is incomplete: {tag}")
            for file in files:
                _confirm_asset(tag, file, final[file.name], verified=verified[file.name])
            final_urls = _download_urls(final, wanted)
            from .messages import release_message
            final_title, final_notes = release_message(
                tag, upstream_version, snapshot=snapshot, records=records,
                asset_urls=final_urls, repo=os.environ.get("GITHUB_REPOSITORY", ""),
                run_id=os.environ.get("GITHUB_RUN_ID", ""),
                attempt=os.environ.get("GITHUB_RUN_ATTEMPT", ""),
            )
            if final_title != title and title:
                raise ValueError("Release title changed while finalizing the verified download matrix")
            # Validate URLs and final release notes before the irreversible tag write.
            if write_tag is not None:
                write_tag()
            _publish_draft(release["id"], tag, snapshot=snapshot, notes=final_notes)
        public = github.release_by_id(release["id"], tag, snapshot=snapshot, draft=False)
        final = github.release_asset_list(public["id"])
        urls = _download_urls(final, wanted)
        for file in files:
            _confirm_asset(tag, file, final[file.name], verified=verified[file.name])
        if records is not None:
            _reconcile_latest_release(tag, snapshot=snapshot)
        return urls
    except BaseException:
        # A failed POST may still have created the staging session. Recover its
        # ID only when its exact batch marker proves ownership.
        try:
            if owned_id is None and attempted_create and batch is not None:
                found = github.release_by_tag(tag)
                if found is not None and _owned_staging(found, commit=target_commitish, batch=batch):
                    owned_id = found["id"]
            if owned_id is not None:
                _discard_staging(owned_id, tag, snapshot=snapshot)
        except Exception as cleanup_error:
            # Do not mask the publishing failure. A retry can reclaim an exact
            # batch marker, but a public release must never be deleted.
            print(f"WARNING: staging cleanup failed for {tag}: {cleanup_error}", flush=True)
        raise


def _push_data(checkout: Path) -> None:
    from .data_git import commit_catalog
    commit_catalog(checkout, "ffbuild: index content-addressed releases")


def _fetch_reused(record: dict, directory: Path) -> None:
    source_tag = record_release_tag(record)
    for asset in record["assets"].values():
        name = asset["file"]
        if Path(name).name != name:
            raise ValueError("Invalid reused asset filename")
        path = directory / name
        if not path.exists():
            _run("gh", "release", "download", source_tag, "--repo",
                 os.environ["GITHUB_REPOSITORY"], "--pattern", name, "--dir", str(directory))
    verify_distribution(record, directory, reused=True)


def authorize_publication(plan: dict | None, groups: dict[str,list[dict]],
                          data_dir: Path) -> tuple[dict | None,str]:
    """Check production authority and configured matrix before remote writes."""
    production = os.environ.get("FFBUILD_PUBLISH") == "true"
    if plan is not None and plan.get("request") is not None and not production:
        raise ValueError("CI publication requires explicit production authorization")
    if not production:
        return None, ""
    from .identity import commit_sha
    from .identity import public_version
    request = plan.get("request") if plan is not None else None
    try:
        caller = github.workflow_path(os.environ)
        authorized = github.production_context(os.environ,caller=caller)
        automatic = github.automatic_commit(os.environ,caller=caller)
    except ValueError as exc:
        raise ValueError("Publication differs from verified production request") from exc
    if (plan is None or not authorized or
            (caller == github.MASTER_WORKFLOW and (not request or request.get("yaml")!="master")) or
            not request or request.get("production") is not True or
            request.get("yaml") != os.environ.get("FFBUILD_PUBLISH_VERSION") or
            request.get("date") != os.environ.get("FFBUILD_PUBLISH_DATE") or
            commit_sha(request.get("repository_commit")) != commit_sha(os.environ.get("GITHUB_SHA")) or
            len(groups) != 1):
        raise ValueError("Publication differs from verified production request")
    group = next(iter(groups.values()))
    from .targets import build_requests, TargetRequest
    expected_rows, blocked = build_requests(version=request["yaml"],
        snapshot={k: request[k] for k in ("ref", "commit", "sha512")} if request["yaml"] == "master" else None,
        release_date=request["date"])
    if blocked:
        raise ValueError("Production target set contains blocked variants")
    expected_slots = {(r["triplet"], r["linkage"], r["license"]) for r in expected_rows}
    if ({(r["triplet"], r["linkage"], r["license"]) for r in group} != expected_slots or
            len(group) != len(expected_slots)) or any(public_version(r) != request["yaml"] or
            r.get("publication_date", r["release_date"]) != request["date"] for r in group):
        raise ValueError("Production requires the complete configured target matrix")
    expected = {(row["triplet"],row["package"]):row for row in expected_rows}
    actual = {(row["triplet"],row["package"]):
              {key:row[key] for key in TargetRequest.__required_keys__}
              for row in plan["required"]}
    if len(actual) != len(plan["required"]) or actual != expected:
        raise ValueError("Production target recipe differs from current authorized declarations")
    if not (data_dir / "index.json").is_file():
        raise ValueError("Production requires release catalog index.json")
    return request, automatic


def publish(*, artifacts_dir: Path, data_dir: Path,
            expected_plan: Path | None = None, dry_run: bool = False) -> list[str]:
    artifacts_dir = artifacts_dir.resolve()
    plan = (json.loads(expected_plan.read_text(encoding="utf-8"))
            if expected_plan is not None else None)
    groups,reused = prepare_batch(artifacts_dir,plan)
    if dry_run:
        return sorted(groups)
    if not groups:
        return []

    request, automatic = authorize_publication(plan,groups,data_dir)
    production = request is not None
    if not (data_dir / ".git").exists():
        raise FileNotFoundError("An authenticated local data branch checkout is required")
    if not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        raise RuntimeError("GitHub token is required for release publication")

    # Preflight the data index before any upload; a date cannot silently
    # replace a previously published logical slot with another ABI.
    for group in groups.values():
        if not production:
            catalog.preflight(data_dir, group, require_complete=False)
        else:
            catalog.manifest(data_dir)
            catalog.release_from_records(group)
    if expected_plan is None:
        raise ValueError("A complete native build plan is required for dated publication")
    # Plan-time data is not enough: retention or concurrent publication may
    # have changed the current data checkout before the publisher acquired its lock.
    current_state = PublishedState(directory=data_dir)
    for source, _ in reused:
        current = current_state.find_build(source)
        if current != source:
            raise ValueError("Reusable variant changed or disappeared from current data")
    with tempfile.TemporaryDirectory(prefix="ffbuild-reuse-") as scratch:
        reused_dir = Path(scratch)
        for source, target in reused:
            _fetch_reused(source, reused_dir)
        publication_options = {}
        if request is not None:
            from .release_trigger import publication_tag_candidate, write_publication_tag, automatic_publication_allowed
            group = next(iter(groups.values()))
            _, _, batch_record = catalog.release_from_records(group)
            # Content identity binds every published slot, SHA256, ABI and source.
            batch = hashlib.sha256(json.dumps(batch_record, sort_keys=True,
                separators=(",", ":")).encode("utf-8")).hexdigest()
            commit = request["repository_commit"]
            if git_text(None,"rev-parse", "HEAD") != commit:
                raise ValueError("Publication checkout differs from verified build")
            if not automatic_publication_allowed(request["yaml"], automatic):
                print(f"Skipping publication of superseded automatic version: {request['yaml']}")
                return []
            tag, exists = publication_tag_candidate(request["yaml"], request["date"], commit, batch)
            for record in group:
                record["publication_tag"] = tag
            catalog.preflight(data_dir, group)
            publication_options = {"target_commitish": commit, "batch": batch}
            if not exists:
                publication_options["write_tag"] = lambda: write_publication_tag(
                    tag, commit, batch, release_record=batch_record)
            groups = {tag: group}
        # Never record success before GitHub accepted all release assets.
        urls_by_tag = {}
        for tag, group in sorted(groups.items()):
            paths: list[Path] = []
            for record in group:
                directory = reused_dir if any(record is target for _, target in reused) else artifacts_dir
                paths.extend(directory / asset["file"] for asset in record["assets"].values())
            first = group[0]
            urls_by_tag[tag] = _release_assets(tag, sorted(paths), upstream_version=first["version"],
                            snapshot=first.get("channel") == "master" or "-g" in str(first.get("ffmpeg_ref", "")),
                            records=group, **publication_options)
        for tag, group in groups.items():
            if not isinstance(urls_by_tag[tag], dict):
                raise ValueError("Missing verified release download URLs")
            catalog.register_release(data_dir, group, urls=urls_by_tag[tag])
    _push_data(data_dir)
    return sorted(groups)

def recover_index(tag: str, data_dir: Path) -> None:
    """Recover a published Release's exact catalog row without a compiler or CI ZIPs."""
    from .identity import parse_tag
    from .identity import commit_sha
    version, day = parse_tag(tag)
    if os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("Index recovery is restricted to main")
    if not (data_dir / ".git").exists() or not (data_dir / "index.json").is_file():
        raise ValueError("Recovery requires an authenticated Data checkout")
    ref = f"refs/tags/{tag}"
    git_text(None,"fetch", "--no-tags", "origin", f"{ref}:{ref}")
    annotation = json.loads(git_text(None,"for-each-ref", "--format=%(contents)", ref))
    if not isinstance(annotation, dict) or set(annotation) != {"batch", "repository_commit", "release"}:
        raise ValueError("Tag does not contain a recoverable verified batch")
    commit = commit_sha(annotation["repository_commit"])
    if git_text(None,"rev-parse", ref + "^{commit}") != commit:
        raise ValueError("Tag commit differs from publication evidence")
    subprocess.run(["git", "merge-base", "--is-ancestor", commit, "origin/main"], check=True)
    batch_record = annotation["release"]
    if (hashlib.sha256(json.dumps(batch_record, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            != annotation["batch"]):
        raise ValueError("Invalid immutable publication batch")
    stem = f"ffmpeg-{version}-{date_suffix(day)}"
    if batch_record["tag"] != stem or batch_record["date"] != day:
        raise ValueError("Recovery tag and batch date/version differ")
    kind, key = ("master", int(day[:4])) if version == "master" else ("releases", version)
    release = dict(batch_record, tag=tag)
    rows = catalog.expanded(kind, key, release)
    # Recover against the immutable tag's source configuration, not the
    # current CI matrix (which may have changed since publication).
    from .targets import load_targets, parse_ci_env
    declared = parse_ci_env(git_text(None,"show", f"{commit}:.github/ci.env"))
    targets = load_targets(environ=declared)
    wanted = {(t.triplet, "static" if "static" in t.roots else "shared",
               "gpl" if "all-gpl" in t.roots else "lgpl") for t in targets}
    if len(rows) != len(wanted) or {(r["triplet"],r["linkage"],r["license"]) for r in rows} != wanted:
        raise ValueError("Incomplete recovery matrix")
    if any(r.get("package_format") != PACKAGE_FORMAT_VERSION for r in rows):
        raise ValueError("Unsupported archive format")
    for r in rows:
        r["expected_variants"] = len(rows)
    _, _, regenerated = catalog.release_from_records(rows)
    if regenerated != release:
        raise ValueError("Recovered batch is not canonical")
    catalog.preflight(data_dir, rows)
    remote = github.release_by_tag(tag)
    if (remote is None or remote.get("tag_name") != tag or remote.get("draft") is not False
            or remote.get("prerelease") is not (version == "master")):
        raise ValueError("Only an existing public Release can be recovered")
    expected = {a["file"]:a for r in rows for a in r["assets"].values()}
    found = github.release_asset_list(remote["id"])
    if set(found) != set(expected):
        raise ValueError("Remote asset set differs from verified batch")
    for name, a in expected.items():
        info = found[name]
        if info.get("size") != a["size"]:
            raise ValueError("Recovery asset size mismatch")
        digest = info.get("digest")
        if not isinstance(digest, str) or not digest.startswith("sha256:"):
            with tempfile.TemporaryDirectory(prefix="ffbuild-recovery-") as scratch:
                _run("gh", "release", "download", tag, "--repo", os.environ["GITHUB_REPOSITORY"],
                     "--pattern", name, "--dir", scratch)
                downloaded = Path(scratch) / name
                if not downloaded.is_file() or downloaded.stat().st_size != a["size"]:
                    raise ValueError("Recovery asset missing or truncated")
                digest = "sha256:" + file_sha256(downloaded)
        if digest != a["digest"]:
            raise ValueError("Recovery asset digest mismatch")
    catalog.register_release(data_dir, rows, urls=_download_urls(found, set(expected)))
    _push_data(data_dir)

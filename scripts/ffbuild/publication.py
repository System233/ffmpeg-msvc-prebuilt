"""Publish verified release assets, then record them in the local data checkout."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import zipfile
from collections.abc import Callable
from urllib.parse import quote
from pathlib import Path

import yaml

from .identity import record_release_tag, archive_name, variant_name, date_suffix, audit_name, expected_asset_kinds
from .store import release_index
from .symbols import verify_symbols, verify_debug_layout
from . import catalog
from .license_policy import POLICY_VERSION, scoped_compatibility
from .compliance import _ffmpeg_license, resolve_port_license, dependency_scopes, declared_root_hosts, manifest_host_edges, verify_system_archive_members, distribution_evidence, PUBLIC_COPYRIGHT, PUBLIC_SPDX, PACKAGE_FORMAT_VERSION


def _run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), cwd=cwd, check=True, text=True)


def _release_api(tag: str) -> dict | None:
    """Fetch the authoritative REST release, distinguishing 404 from failures."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo or repo.count("/") != 1:
        raise ValueError("GITHUB_REPOSITORY is required for verified publication")
    response = subprocess.run(
        ["gh", "api", f"repos/{repo}/releases/tags/{tag}"],
        capture_output=True, text=True,
    )
    if response.returncode:
        if "HTTP 404" in response.stderr:
            # Authenticated release listing also includes unpublished drafts.
            listed = subprocess.run(
                ["gh", "api", "--paginate", "--slurp",
                 f"repos/{repo}/releases?per_page=100"],
                capture_output=True, text=True, check=True,
            )
            pages = json.loads(listed.stdout)
            if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
                raise ValueError("Invalid GitHub Release listing")
            matches = [release for page in pages for release in page
                       if release.get("tag_name") == tag]
            if len(matches) > 1 or any(type(release.get("id")) is not int for release in matches):
                raise ValueError(f"Ambiguous or invalid GitHub Release: {tag}")
            return matches[0] if matches else None
        raise RuntimeError(f"Could not inspect GitHub Release {tag}: {response.stderr[-800:]}")
    parsed = json.loads(response.stdout)
    if not isinstance(parsed, dict) or type(parsed.get("id")) is not int:
        raise ValueError("Invalid GitHub Release response")
    return parsed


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
    listed = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"],
        capture_output=True, text=True, check=True,
    )
    pages = json.loads(listed.stdout)
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise ValueError("Invalid GitHub Release listing while selecting Latest")
    stable = []
    for release in (item for page in pages for item in page):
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
    result = _release_write(f"repos/{repo}/releases/{winner['id']}", "PATCH",
                            {"make_latest": "true"})
    if (result.get("id") != winner["id"] or result.get("tag_name") != winner["tag_name"]
            or result.get("draft") is not False or result.get("prerelease") is not False):
        raise ValueError("GitHub did not confirm the selected stable Latest Release")
    if snapshot and winner["tag_name"] == tag:
        raise ValueError("A snapshot was incorrectly selected as Latest")
    return winner["tag_name"]


def _release_write(endpoint: str, method: str, fields: dict) -> dict:
    """Use the REST response directly, including the identity of a new draft."""
    result = subprocess.run(
        ["gh", "api", endpoint, "--method", method, "--input", "-"],
        input=json.dumps(fields), capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def _verify_release_identity(release: dict, tag: str, *, release_id: int | None = None,
                             snapshot: bool, draft: bool | None = None) -> dict:
    if (not isinstance(release, dict) or type(release.get("id")) is not int
            or release["id"] <= 0 or release.get("tag_name") != tag
            or (release_id is not None and release["id"] != release_id)
            or release.get("prerelease") is not snapshot
            or type(release.get("draft")) is not bool
            or (draft is not None and release["draft"] is not draft)):
        raise ValueError(f"Release identity or state differs: {tag}")
    return release


def _release_by_id(release_id: int, tag: str, *, snapshot: bool,
                   draft: bool | None = None) -> dict:
    repo = os.environ["GITHUB_REPOSITORY"]
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/releases/{release_id}"],
        capture_output=True, text=True, check=True,
    )
    return _verify_release_identity(json.loads(result.stdout), tag, release_id=release_id,
                                    snapshot=snapshot, draft=draft)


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
    release = _release_write(f"repos/{repo}/releases", "POST", fields)
    return _verify_release_identity(release, tag, snapshot=snapshot, draft=True)


def _owned_staging(release: dict, *, commit: str, batch: str) -> bool:
    body = release.get("body")
    return (release.get("draft") is True and release.get("target_commitish") == commit
            and isinstance(body, str) and body.endswith(_staging_marker(batch)))


def _discard_staging(release_id: int, tag: str, *, snapshot: bool) -> None:
    """Rollback only an unpublished upload session, never a public release/tag."""
    current = _release_by_id(release_id, tag, snapshot=snapshot)
    if not current["draft"]:
        # The publish request may have succeeded despite a lost response.
        return
    repo = os.environ["GITHUB_REPOSITORY"]
    subprocess.run(["gh", "api", f"repos/{repo}/releases/{release_id}",
                    "--method", "DELETE"], capture_output=True, text=True, check=True)


def _upload_release_asset(release_id: int, file: Path) -> None:
    # Address the authenticated upload by immutable Release ID, not its
    # unpublished tag. gh streams the binary file through its HTTP client.
    repo = os.environ["GITHUB_REPOSITORY"]
    endpoint = f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={quote(file.name, safe='')}"
    subprocess.run(["gh", "api", endpoint, "--method", "POST",
                    "--header", "Content-Type: application/zip", "--input", str(file)],
                   capture_output=True, text=True, check=True)


def _publish_draft(release_id: int, tag: str, *, snapshot: bool, notes: str | None = None) -> None:
    repo = os.environ["GITHUB_REPOSITORY"]
    fields = {"draft": False, "prerelease": bool(snapshot)}
    if notes is not None:
        fields["body"] = notes
    if snapshot:
        fields["make_latest"] = "false"
    result = _release_write(f"repos/{repo}/releases/{release_id}", "PATCH", fields)
    _verify_release_identity(result, tag, release_id=release_id, snapshot=snapshot, draft=False)


def _release_asset_list(release_id: int) -> dict[str, dict]:
    repo = os.environ["GITHUB_REPOSITORY"]
    indexed: dict[str, dict] = {}
    for page in range(1, 101):
        response = subprocess.run(
            ["gh", "api", f"repos/{repo}/releases/{release_id}/assets"
             f"?per_page=100&page={page}"],
            capture_output=True, text=True, check=True,
        )
        batch = json.loads(response.stdout)
        if not isinstance(batch, list):
            raise ValueError("Malformed GitHub Release asset list")
        for asset in batch:
            if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
                raise ValueError("Malformed GitHub Release asset")
            name = asset["name"]
            if name in indexed:
                raise ValueError(f"Duplicate remote asset name: {name}")
            indexed[name] = asset
        if len(batch) < 100:
            return indexed
    raise ValueError("GitHub Release asset pagination limit exceeded")


def _download_urls(assets: dict[str, dict], expected: set[str]) -> dict[str, str]:
    if set(assets) != expected:
        raise ValueError("Download URL asset set differs from verified release")
    urls = {name: info.get("browser_download_url") for name, info in assets.items()}
    for url in urls.values():
        catalog.validate_asset_url(url)
    return urls


def _confirm_asset(tag: str, file: Path, existing: dict, *, verified: dict | None = None) -> None:
    """Never trust an existing same-name release archive without equality."""
    size = file.stat().st_size if verified is None else verified["size"]
    if size != existing.get("size"):
        raise ValueError(f"Immutable Release asset has different size: {file.name}")
    digest = existing.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"Missing or invalid Release asset digest: {file.name}")
    expected = "sha256:" + _digest(file) if verified is None else verified["digest"]
    if digest != expected:
        raise ValueError(f"Immutable Release asset content differs: {file.name}")


def _release_assets(tag: str, files: list[Path], *, upstream_version: str,
                    snapshot: bool = False, strict_batch: bool = False,
                    records: list[dict] | None = None,
                    target_commitish: str | None = None, batch: str | None = None,
                    write_tag: Callable[[], None] | None = None) -> dict[str, str] | None:
    """Upload one fully verified batch, then publish its tag and Release."""
    flags = ["--prerelease", "--latest=false"] if snapshot else []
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
                {file.name: {"size": file.stat().st_size, "digest": "sha256:" + _digest(file)} for file in files})
    if set(verified) != wanted:
        raise ValueError("Verified release asset set differs from local files")
    for file in files:
        if file.stat().st_size != verified[file.name]["size"]:
            raise ValueError(f"Verified release asset size changed: {file.name}")

    if (target_commitish is None) != (batch is None):
        raise ValueError("Staging requires the verified source and batch")
    if write_tag is not None and (not strict_batch or batch is None):
        raise ValueError("A deferred publication tag requires a verified batch")
    if batch is not None and not strict_batch:
        raise ValueError("Staging requires strict batch verification")

    release = _release_api(tag)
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
            if strict_batch:
                attempted_create = True
                if batch is not None:
                    release = _create_draft(tag, title, notes, snapshot=snapshot,
                                            target_commitish=target_commitish, batch=batch)
                else:
                    release = _create_draft(tag, title, notes, snapshot=snapshot)
                owned_id = release["id"]
            else:
                _run("gh", "release", "create", tag, "--title", title, "--notes", notes, *flags)
                release = _release_api(tag)
                if release is None:
                    raise RuntimeError("Created GitHub Release could not be verified")
        elif strict_batch:
            release = _release_by_id(release["id"], tag, snapshot=snapshot)
            # A tag-less staging session can only belong to the exact batch.
            # Never overwrite or delete a foreign draft/public release.
            owned = batch is not None and _owned_staging(release, commit=target_commitish, batch=batch)
            if write_tag is not None and not owned:
                raise ValueError("Release exists without the expected verified tag")
            if owned:
                owned_id = release["id"]

        existing = _release_asset_list(release["id"])
        # Public releases are immutable. Verify every existing collision before upload.
        if strict_batch and (set(existing) - wanted or (not release["draft"] and set(existing) != wanted)):
            raise ValueError(f"Immutable dated Release already exists with different assets: {tag}")
        for file in files:
            if file.name in existing:
                _confirm_asset(tag, file, existing[file.name], verified=verified[file.name])
        for file in files:
            if file.name not in existing:
                if strict_batch:
                    _upload_release_asset(release["id"], file)
                else:
                    _run("gh", "release", "upload", tag, str(file))
        if strict_batch and release["draft"]:
            final = _release_asset_list(release["id"])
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
            if release["draft"]:
                _publish_draft(release["id"], tag, snapshot=snapshot, notes=final_notes)
            else:
                _release_write(f"repos/{repo}/releases/{release['id']}", "PATCH",
                               {"body": final_notes, "prerelease": bool(snapshot)})
        elif snapshot and not strict_batch:
            _run("gh", "release", "edit", tag, *flags)
        if strict_batch:
            public = _release_by_id(release["id"], tag, snapshot=snapshot, draft=False)
            final = _release_asset_list(public["id"])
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
                found = _release_api(tag)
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


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _verify_public_members(public: zipfile.ZipFile, record: dict, *, kind: str) -> set[str]:
    path = Path(public.filename)
    summary = record["compliance"]
    public_names = set(public.namelist())
    if len(public_names) != len(public.namelist()):
        raise ValueError(f"Duplicate ZIP members: {path.name}")
    if len({name.casefold() for name in public_names}) != len(public_names):
        raise ValueError("Case-insensitive ZIP member collision")
    static_members = {"ffmpeg.exe", "ffprobe.exe", "ffplay.exe", "LICENSE.txt", PUBLIC_COPYRIGHT, PUBLIC_SPDX}
    allowed_roots = {"bin", "lib", "include", "share"} | ({"debug"} if kind == "debug" else set())
    for name in public_names:
        parts = name.lower().split("/")
        if record["linkage"] == "static":
            if name not in static_members:
                raise ValueError(f"Unexpected public archive member: {name}")
        elif name != "LICENSE.txt" and parts[0] not in allowed_roots:
            raise ValueError(f"Unexpected public archive member: {name}")
        if (name.startswith("/") or "\\" in name or ":" in name or any(part in ("", ".", "..") for part in parts) or
                parts[0] in ("licenses", "metadata") or
                (parts[0] == "share" and (len(parts) < 3 or parts[1] != "ffmpeg")) or
                parts[-1] in ("control", "build_info", "vcpkg_abi_info.txt", "vcpkg.spdx.json")):
            raise ValueError(f"Unexpected public archive member: {name}")
    for name in public_names - {"LICENSE.txt", PUBLIC_COPYRIGHT, PUBLIC_SPDX}:
        lower = name.lower()
        if kind == "binary" and (lower.endswith(".pdb") or lower.startswith("debug/")):
            raise ValueError(f"Debug payload in Binary: {name}")
        if kind == "debug" and not (
            (lower.startswith("bin/") and lower.endswith(".pdb")) or
            (lower.startswith("debug/bin/") and lower.endswith((".dll", ".pdb", ".exe"))) or
            (lower.startswith("debug/lib/") and lower.endswith((".lib", ".def", ".pc")))
        ):
            raise ValueError(f"Unexpected Debug add-on payload: {name}")
    for name in ("LICENSE.txt", PUBLIC_COPYRIGHT, PUBLIC_SPDX):
        if name not in public_names:
            raise ValueError(f"Missing distribution license file {name}: {path.name}")
    for name, field in ((PUBLIC_SPDX, "spdx_sha256"), (PUBLIC_COPYRIGHT, "copyright_sha256")):
        if hashlib.sha256(public.read(name)).hexdigest() != summary.get(field):
            raise ValueError(f"Compliance metadata hash differs for {name}: {path.name}")
    return public_names


def _verify_compliance_archive(path: Path, record: dict, audit_file: Path, *, producer_commit: str | None = None) -> bool:
    """Revalidate original installed evidence and reproduce public license files."""
    summary = record["compliance"]
    if not audit_file.is_file() or _digest(audit_file) != summary.get("audit_sha256"):
        raise ValueError("Missing or invalid internal license audit archive")
    with zipfile.ZipFile(path) as public, zipfile.ZipFile(audit_file) as archive:
        names = set(archive.namelist())
        if len(names) != len(archive.namelist()):
            raise ValueError(f"Duplicate ZIP members: {audit_file.name}")
        public_names = _verify_public_members(public, record, kind="binary")
        provenance = json.loads(archive.read("metadata/BUILD_PROVENANCE.json"))
        if os.environ.get("FFBUILD_PUBLISH") == "true" and (
                provenance.get("ci_commit") != (producer_commit or os.environ.get("GITHUB_SHA")) or
                provenance.get("ci_repository") != os.environ.get("GITHUB_REPOSITORY") or
                not re.fullmatch(r"[0-9a-f]{40}", str(provenance.get("ci_commit", "")))):
            raise ValueError("Fresh artifact source recipes differ from the production build commit")
        if provenance.get("assets") != record["assets"]:
            raise ValueError("Audit evidence does not bind the distribution assets")
        if not record.get("recipe_hash") and record.get("abi_hash") and hashlib.sha256(archive.read("native/share/ffmpeg/vcpkg_abi_info.txt")).hexdigest() != record["abi_hash"]:
            raise ValueError("Audit native ABI input differs")
        for field in ("recipe_hash", "abi_hash", "validation_hash", "triplet", "features", "variant_id", "package_spec"):
            if field in record and provenance.get(field) != record[field]:
                raise ValueError(f"Archive provenance differs on {field}: {path.name}")
        if record.get("release_date") and provenance.get("release_date") != record["release_date"]:
            raise ValueError(f"Archive provenance differs on release_date: {path.name}")
        if record.get("source_commit") and provenance.get("source", {}).get("upstream_ref") != record["source_commit"]:
            raise ValueError(f"Archive provenance differs on source commit: {path.name}")
        if "source_pin" in record:
            from .identity import source_pin_key
            source = provenance.get("source", {})
            actual = {"repository":source.get("upstream_repository"),
                      "ref":source.get("upstream_ref"), "sha512":source.get("source_sha512")}
            if source_pin_key(record["source_pin"]) != source_pin_key(actual):
                raise ValueError("Archive provenance differs from exact source pin")
        installed = provenance.get("installed_packages", [])
        if len(installed) != summary["package_count"]:
            raise ValueError(f"Installed package evidence count differs: {path.name}")
        declared = [{key: item[key] for key in (
            "name", "triplet", "version", "port_revision", "abi", "scope", "license_expression", "license_source", "compatibility")}
            for item in installed]
        if declared != summary["packages"]:
            raise ValueError(f"Installed package evidence differs: {path.name}")
        if summary.get("license_policy") != POLICY_VERSION or provenance.get("license_policy") != POLICY_VERSION:
            raise ValueError("License policy version differs; repackaging required")
        main_expression, primary = _ffmpeg_license(public.read("LICENSE.txt"), record["license"])
        if main_expression != summary.get("ffmpeg_license") or main_expression != provenance.get("ffmpeg_license"):
            raise ValueError("FFmpeg GNU license differs from compatibility report")
        required = {primary}
        if primary == "COPYING.LGPLv3":
            required.add("COPYING.GPLv3")
        if any(f"LICENSES/ffmpeg/upstream/{name}" not in names for name in required):
            raise ValueError("Missing upstream GNU terms in archive")
        edges = {(p["name"], p["triplet"]): {tuple(edge.split(":", 1)) for edge in p["dependency_keys"]}
                 for p in installed}
        if len(edges) != len(installed):
            raise ValueError("Duplicate installed package identity")
        root_job = {"version": record["version"], "features": record["features"],
                    "yaml": "master" if record.get("channel") == "master" else record["version"]}
        root_hosts = declared_root_hosts(root_job)
        # Archived root flags cannot be used to relabel a target as a tool.
        if root_hosts != set(provenance["declared_root_hosts"]):
            raise ValueError("FFmpeg recipe host flags differ from provenance")
        documents = {(p["name"], p["triplet"]): json.loads(archive.read(
            f"LICENSES/{p['name']}-{p['triplet']}/vcpkg.spdx.json")) for p in installed}
        host_edges = manifest_host_edges(provenance["verified_role_manifests"], documents,
                                         {(p["name"], p["triplet"]): set(p["features"]) for p in installed})
        scopes = dependency_scopes(edges, ("ffmpeg", record["triplet"]), root_hosts, host_edges)
        if set(scopes) != set(edges):
            raise ValueError("Unreachable packages in compliance graph")
        for package in installed:
            base = f"LICENSES/{package['name']}-{package['triplet']}/"
            for filename, field in (("copyright", "copyright_sha256"),
                                    ("vcpkg.spdx.json", "original_spdx_sha256")):
                name = base + filename
                if name not in names or hashlib.sha256(archive.read(name)).hexdigest() != package[field]:
                    raise ValueError(f"Missing or invalid per-Port evidence {name}: {path.name}")
            key = (package["name"], package["triplet"])
            copyright = archive.read(base + "copyright")
            original = documents[key]
            declaration = None
            if key == ("ffmpeg", record["triplet"]):
                expression, source = main_expression, "ffmpeg-copyright"
                if copyright != public.read("LICENSE.txt"):
                    raise ValueError("FFmpeg license evidence differs")
            else:
                expression, source, declaration = resolve_port_license(
                    original, ":".join(key), package["version"], package["port_revision"], copyright)
            scope = "system-dependency" if source == "external-system" else scopes[key]
            if package["scope"] != scope:
                raise ValueError("Dependency scope differs from archived graph")
            if declaration != package.get("license_declaration"):
                raise ValueError("Supplemental license declaration differs")
            if (expression, source) != (package["license_expression"], package["license_source"]):
                raise ValueError("License expression differs from archived original evidence")
            decision = scoped_compatibility(expression, main_expression, ":".join(key),
                name=key[0], version=package["version"], port_revision=package["port_revision"],
                copyright_sha256=hashlib.sha256(copyright).hexdigest(), linkage=record["linkage"],
                build_only=scope == "build-only", system_dependency=scope == "system-dependency")
            if decision != package["compatibility"]:
                raise ValueError("License compatibility result differs")
        system_dependency = any(package["scope"] == "system-dependency" for package in installed)
        verify_system_archive_members(public_names, system_dependency=system_dependency)
        for name, expected in distribution_evidence(archive.read, provenance).items():
            if public.read(name) != expected:
                raise ValueError(f"Public license evidence differs from original audit: {name}")

        return system_dependency



def _validate_dated_record(record: dict) -> None:
    if not record.get("release_date"):
        raise ValueError("Native dated release metadata is required")
    field = "recipe_hash" if "recipe_hash" in record else "abi_hash"
    identity = record.get(field)
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise ValueError("Release requires a full build identity")
    if "revision" in record or record.get("channel") not in ("master", "release"):
        raise ValueError("Invalid dated release identity")
    if record.get("license") not in ("gpl", "lgpl") or record.get("port") != "ffmpeg":
        raise ValueError("Invalid native package or license")
    expected = variant_name(record["version"], 0, record["triplet"],
                            record["linkage"], record["license"], **{field: identity})
    if expected != record.get("variant_id"):
        raise ValueError("Dated record disagrees with native variant identity")
    if record.get("arch") != record["triplet"].split("-")[0]:
        raise ValueError("Dated record disagrees with architecture")
    date_suffix(record["release_date"])
    if record.get("publication_date"):
        date_suffix(record["publication_date"])
        if record["publication_date"] < record["release_date"]:
            raise ValueError("Publication date predates archive date")
    if record["channel"] == "master":
        if not re.fullmatch(r"[0-9a-f]{40}", record.get("source_commit", "")):
            raise ValueError("Master requires the full pinned upstream commit")
    elif not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", record["version"]):
        raise ValueError("Tagged release requires a numeric upstream version")


def _verify_distribution(record: dict, directory: Path, *, reused: bool = False, producer_commit: str | None = None) -> None:
    # Fresh artifacts always need the full CI evidence. Previously published
    # assets are trusted only by the current-format Data index and exact bytes.
    if int(record.get("package_format", 0)) != PACKAGE_FORMAT_VERSION or (not reused and not record.get("compliance")):
        raise ValueError("Missing required license evidence")
    if record.get("release_date"):
        _validate_dated_record(record)
    expected = expected_asset_kinds(record["linkage"], PACKAGE_FORMAT_VERSION)
    if set(record["assets"]) != expected:
        raise ValueError("Unexpected distribution asset types")
    for kind, asset in record["assets"].items():
        if record.get("release_date") and asset["file"] != archive_name(record, kind=kind):
            raise ValueError(f"Invalid dated archive name: {asset['file']}")
        if Path(asset["file"]).name != asset["file"]:
            raise ValueError("Invalid asset filename")
        path = directory / asset["file"]
        if not path.is_file() or path.stat().st_size != asset["size"] or "sha256:" + _digest(path) != asset["digest"]:
            raise ValueError(f"Distribution asset digest or size mismatch: {asset['file']}")
    if reused:
        return
    system_dependency = _verify_compliance_archive(directory / record["assets"]["binary"]["file"],
                                                  record, directory / audit_name(record), producer_commit=producer_commit)
    if record["linkage"] == "shared":
        with zipfile.ZipFile(directory / record["assets"]["binary"]["file"]) as binary, \
                zipfile.ZipFile(directory / record["assets"]["debug"]["file"]) as debug:
            debug_names = _verify_public_members(debug, record, kind="debug")
            verify_system_archive_members(debug_names, system_dependency=system_dependency)
            shared = {n.casefold() for n in binary.namelist()}.intersection(n.casefold() for n in debug.namelist())
            evidence = {"LICENSE.txt", PUBLIC_COPYRIGHT, PUBLIC_SPDX}
            if shared != {n.casefold() for n in evidence} or any(binary.read(n) != debug.read(n) for n in evidence):
                raise ValueError("Binary/Debug overlap or inconsistent compliance files")
            verify_debug_layout(binary.namelist(), debug.namelist())
            verify_symbols(binary.namelist(), debug.namelist(), binary.read, debug.read)


def _check_reuse(job: dict, record: dict) -> None:
    for field in ("version", "triplet", "linkage", "license", "recipe_hash" if "recipe_hash" in job else "abi_hash"):
        if job[field] != record.get(field):
            raise ValueError(f"Reuse record differs from planned {field}")
    if job.get("validation_hash") != record.get("validation_hash"):
        raise ValueError("Reuse record differs from planned validation identity")
    if job.get("source_pin") != record.get("source_pin"):
        raise ValueError("Reuse record differs from exact source pin")
    _validate_dated_record(record)
    if int(record.get("package_format", 0)) != PACKAGE_FORMAT_VERSION:
        raise ValueError("Cannot reuse an undated or outdated distribution")
    if record["channel"] != ("master" if job.get("yaml") == "master" else "release"):
        raise ValueError("Reuse record differs from planned channel")
    if job.get("source_ref") and job["source_ref"] != record.get("source_commit"):
        raise ValueError("Reuse record differs from planned source commit")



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
    _verify_distribution(record, directory, reused=True)


def _promoted_commit(job: dict, promotion: dict, record: dict, directory: Path) -> str:
    """Bind every original byte and the producer commit before archive validation."""
    from .acceptance import target_identity, sha256
    from .autoheal.models import commit_sha
    evidence = promotion["worker"]["record"]
    if (evidence["target"] != target_identity(job) or evidence["variant"] != job["id"]):
        raise ValueError("Promoted worker identity differs from plan")
    source_date = promotion["worker"]["release_date"]
    if source_date != record["release_date"] or source_date > job["release_date"]:
        raise ValueError("Promoted artifact date differs from publication request")
    files = {job["id"]+".var.yaml", job["id"]+".audit.zip",
             *(a["file"] for a in record["assets"].values())}
    if (set(evidence["files"]) != files or any(
            Path(name).name != name or not (directory/name).is_file()
            or (directory/name).is_symlink() or sha256(directory/name) != evidence["files"][name]
            for name in files)):
        raise ValueError("Promoted worker payload differs from evidence")
    return commit_sha(evidence["repository_commit"])


def publish(*, artifacts_dir: Path, data_dir: Path,
            expected_plan: Path | None = None, dry_run: bool = False) -> list[str]:
    artifacts_dir = artifacts_dir.resolve()
    plan = None
    promoted = {}
    if expected_plan is not None:
        from .planner import require_coverage
        plan = json.loads(expected_plan.read_text(encoding="utf-8"))
        require_coverage(plan)
        promoted = {entry["job"]["id"]: entry for entry in plan.get("reuse", []) if "worker" in entry}
    records = {}
    for metadata in sorted(artifacts_dir.glob("*.var.yaml")):
        record = yaml.safe_load(metadata.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or not record.get("variant_id"):
            raise ValueError(f"Invalid FFmpeg variant: {metadata}")
        if record.get("license") == "nonfree":
            raise ValueError("Nonfree FFmpeg artifacts must never be redistributed")
        if not record.get("release_date") or not (record.get("recipe_hash") or record.get("abi_hash")):
            raise ValueError("Native dated release metadata is required")
        if record.get("abi_hash"):
            abi = record["abi_hash"]
            if (not isinstance(abi, str) or len(abi) != 64
                    or any(c not in "0123456789abcdef" for c in abi)):
                raise ValueError(f"Invalid native vcpkg ABI: {metadata}")
        if record["variant_id"] in records:
            raise ValueError(f"Duplicate FFmpeg variant: {record['variant_id']}")
        if record.get("release_date") and record.get("publication_date"):
            raise ValueError("Fresh artifact cannot claim a reuse publication date")
        promotion = promoted.get(record["variant_id"])
        if promotion is None:
            _verify_distribution(record, artifacts_dir)
        else:
            producer = _promoted_commit(promotion["job"], promotion, record, artifacts_dir)
            _verify_distribution(record, artifacts_dir, producer_commit=producer)
        records[record["variant_id"]] = record

    reused = []
    if expected_plan is not None:
        planned = [*plan["jobs"], *(entry["job"] for entry in promoted.values())]
        missing = {job["id"] for job in planned} - records.keys()
        if missing:
            raise RuntimeError(f"Missing planned variants: {sorted(missing)}" if records
                               else "Missing all planned build artifacts")
        for job in planned:
            promotion = promoted.get(job["id"])
            source_date = promotion["worker"]["release_date"] if promotion else job["release_date"]
            for field in ("version", "recipe_hash", "abi_hash", "validation_hash", "source_pin", "port"):
                if job.get(field) and job[field] != records[job["id"]].get(field):
                    raise ValueError(f"Build Plan and artifact disagree on {field}: {job['id']}")
            record = records[job["id"]]
            if source_date != record.get("release_date"):
                raise ValueError("Build Plan and artifact disagree on original build date")
            if promotion:
                # Already validated against the producer record and exact
                # original payload before opening the compliance archive.
                record["publication_date"] = job["release_date"]
            for field in ("triplet", "features", "license", "linkage"):
                if field in job and job[field] != record.get(field):
                    raise ValueError(f"Build Plan and artifact disagree on {field}: {job['id']}")
            if job.get("recipe_abi") != record.get("recipe_abi"):
                raise ValueError("Build Plan and artifact disagree on Master recipe ABI")
            if job.get("package") and job["package"] != record.get("package_spec"):
                raise ValueError(f"Build Plan and artifact disagree on package spec: {job['id']}")
            if job.get("release_date"):
                if record.get("channel") != ("master" if job.get("yaml") == "master" else "release"):
                    raise ValueError("Build Plan and artifact disagree on channel")
                if job.get("source_ref") and job["source_ref"] != record.get("source_commit"):
                    raise ValueError("Build Plan and artifact disagree on source commit")
                if job.get("expected_variants") != record.get("expected_variants"):
                    raise ValueError("Build Plan and artifact disagree on matrix size")

        if set(records) - {job["id"] for job in planned}:
            raise ValueError("Unplanned build artifacts")
        for entry in plan.get("reuse", []):
            if "worker" in entry:
                continue
            job, source = entry["job"], entry["record"]
            _check_reuse(job, source)
            # Original archive name/date and SHA remain unchanged.
            target = dict(release_index(source), publication_date=job["release_date"],
                          expected_variants=job.get("expected_variants", 0))
            if "recipe_abi" in job:
                target["recipe_abi"] = job["recipe_abi"]
            reused.append((source, target))

    groups: dict[str, list[dict]] = {}
    for record in [*records.values(), *(target for _, target in reused)]:
        record.pop("publication_tag", None)
        tag = record_release_tag(record)
        groups.setdefault(tag, []).append(record)
    for tag, group in groups.items():
        slots = {(r["triplet"], r["linkage"], r["license"]) for r in group}
        if len(slots) != len(group):
            raise ValueError(f"Duplicate public variant slot in {tag}")
        if len({(r["version"], r.get("source_commit")) for r in group}) != 1:
            raise ValueError(f"Different FFmpeg source snapshots in {tag}")
        expected = {r.get("expected_variants", 0) for r in group}
        if not dry_run and expected_plan is not None and expected != {len(group)}:
            raise ValueError(f"Incomplete dated release matrix: {tag}")

    if dry_run:
        if expected_plan is None and not groups:
            raise ValueError("No packaged variants to validate")
        return sorted(groups)
    if not groups:
        return []

    production = os.environ.get("FFBUILD_PUBLISH") == "true"
    if expected_plan is not None and plan.get("request") is not None and not production:
        raise ValueError("CI publication requires explicit production authorization")
    if production:
        from .autoheal.models import commit_sha
        from .release_trigger import snapshot
        from .identity import public_version
        request = plan.get("request") if expected_plan is not None else None
        event_name = os.environ.get("GITHUB_EVENT_NAME")
        # Reusable version workflows inherit the Build All caller's event.
        # Only its source-bound automatic mode may publish a main push.
        automatic_push = (event_name == "push" and
                          os.environ.get("GITHUB_WORKFLOW") == "Build All" and
                          os.environ.get("FFBUILD_AUTOMATIC", "") == os.environ.get("GITHUB_SHA"))
        if (os.environ.get("GITHUB_REF") != "refs/heads/main" or
                (event_name not in ("workflow_dispatch", "schedule") and not automatic_push) or
                not request or request.get("production") is not True or
                request.get("yaml") != os.environ.get("FFBUILD_PUBLISH_VERSION") or
                request.get("date") != os.environ.get("FFBUILD_PUBLISH_DATE") or
                commit_sha(request.get("repository_commit")) != commit_sha(os.environ.get("GITHUB_SHA")) or
                len(groups) != 1):
            raise ValueError("Publication differs from verified production request")
        group = next(iter(groups.values()))
        from .targets import build_requests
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
        if request["yaml"] == "master":
            pin = snapshot({k: request[k] for k in ("ref", "commit", "sha512")})
            if any(r.get("source_commit") != pin["commit"] for r in group):
                raise ValueError("Master source differs from verified plan")
        if not (data_dir / "index.json").is_file():
            raise ValueError("Production requires release catalog index.json")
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
    from .state import PublishedState
    current_state = PublishedState(directory=data_dir)
    for source, _ in reused:
        field = "recipe_hash" if "recipe_hash" in source else "abi_hash"
        lookup = current_state.find_recipe if field == "recipe_hash" else current_state.find_abi
        options = {"channel": source["channel"], "source_commit": source.get("source_commit")}
        if field == "recipe_hash":
            options["validation_hash"] = source.get("validation_hash")
            options["source_pin"] = source.get("source_pin")
        current = lookup(source["version"], source["triplet"], source[field], **options)
        if current != source:
            raise ValueError("Reusable variant changed or disappeared from current data")
    with tempfile.TemporaryDirectory(prefix="ffbuild-reuse-") as scratch:
        reused_dir = Path(scratch)
        for source, target in reused:
            _fetch_reused(source, reused_dir)
        publication_options = {}
        if production:
            from .release_trigger import publication_tag_candidate, write_publication_tag, git, automatic_publication_allowed
            group = next(iter(groups.values()))
            _, _, batch_record = catalog.release_from_records(group)
            # Content identity binds every published slot, SHA256, ABI and source.
            batch = hashlib.sha256(json.dumps(batch_record, sort_keys=True,
                separators=(",", ":")).encode("utf-8")).hexdigest()
            commit = request["repository_commit"]
            if git("rev-parse", "HEAD") != commit:
                raise ValueError("Publication checkout differs from verified build")
            if not automatic_publication_allowed(request["yaml"], os.environ.get("FFBUILD_AUTOMATIC", "")):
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
            paths = []
            for record in group:
                directory = reused_dir if any(record is target for _, target in reused) else artifacts_dir
                paths.extend(directory / asset["file"] for asset in record["assets"].values())
            first = group[0]
            urls_by_tag[tag] = _release_assets(tag, sorted(paths), upstream_version=first["version"],
                            snapshot=first.get("channel") == "master" or "-g" in str(first.get("ffmpeg_ref", "")),
                            strict_batch=True, records=group, **publication_options)
        for tag, group in groups.items():
            if not isinstance(urls_by_tag[tag], dict):
                raise ValueError("Missing verified release download URLs")
            catalog.register_release(data_dir, group, urls=urls_by_tag[tag])
    _push_data(data_dir)
    return sorted(groups)

def recover_index(tag: str, data_dir: Path) -> None:
    """Recover a published Release's exact catalog row without a compiler or CI ZIPs."""
    from .release_trigger import parse_tag, git
    from .autoheal.models import commit_sha
    version, day = parse_tag(tag)
    if os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("Index recovery is restricted to main")
    if not (data_dir / ".git").exists() or not (data_dir / "index.json").is_file():
        raise ValueError("Recovery requires an authenticated Data checkout")
    ref = f"refs/tags/{tag}"
    git("fetch", "--no-tags", "origin", f"{ref}:{ref}")
    annotation = json.loads(git("for-each-ref", "--format=%(contents)", ref))
    if not isinstance(annotation, dict) or set(annotation) != {"batch", "repository_commit", "release"}:
        raise ValueError("Tag does not contain a recoverable verified batch")
    commit = commit_sha(annotation["repository_commit"])
    if git("rev-parse", ref + "^{commit}") != commit:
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
    declared = parse_ci_env(git("show", f"{commit}:.github/ci.env"))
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
    remote = _release_api(tag)
    if (remote is None or remote.get("tag_name") != tag or remote.get("draft") is not False
            or remote.get("prerelease") is not (version == "master")):
        raise ValueError("Only an existing public Release can be recovered")
    expected = {a["file"]:a for r in rows for a in r["assets"].values()}
    found = _release_asset_list(remote["id"])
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
                digest = "sha256:" + _digest(downloaded)
        if digest != a["digest"]:
            raise ValueError("Recovery asset digest mismatch")
    catalog.register_release(data_dir, rows, urls=_download_urls(found, set(expected)))
    _push_data(data_dir)

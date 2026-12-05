"""User-facing GitHub Markdown; machine identities remain separate."""
from __future__ import annotations

import re

from .identity import normalize_version
from .markdown import render_template
from .identity import version_name, commit_sha, UPSTREAM_URL, LICENSES
from .native_platform import PE_MACHINE

def release_message(tag: str, version: str, *, snapshot: bool = False,
                    records: list[dict] | None = None, asset_urls: dict[str, str] | None = None,
                    repo: str = "", run_id: str = "", attempt: str = "") -> tuple[str, str]:
    from .release_trigger import parse_tag
    version = normalize_version(version)
    title = f"FFmpeg {version} (MSVC Prebuilt)"
    if snapshot:
        title = f"FFmpeg Master (MSVC Prebuilt)"
    try:
        _, day = parse_tag(tag)
    except ValueError:
        day = ""
    if day:
        rev = re.search(r"R[0-9]+$", tag)
        title += " — " + day + (" " + rev[0] if rev else "")
    downloads = ""
    if records:
        arch_order = tuple(t.removesuffix("-windows") for t in PE_MACHINE)
        licenses_order = LICENSES
        architectures = sorted({r["triplet"].removesuffix("-windows") for r in records},
                               key=arch_order.index)
        licenses = sorted({r["license"] for r in records}, key=licenses_order.index)
        slots = {(r["triplet"].removesuffix("-windows"), r["license"], r["linkage"]): r
                 for r in records}
        labels = {"binary": "Download", "debug": "Download", "develop": "Download"}

        def cell(record: dict | None, kind: str) -> str:
            if record is None or kind not in record.get("assets", {}):
                return "—"
            asset = record["assets"][kind]
            filename = asset["file"]
            url = (asset_urls or {}).get(filename)
            if asset_urls is not None and not url:
                raise ValueError(f"Missing verified Release URL for {filename}")
            if not url:
                return "Pending"
            size = asset.get("size")
            if type(size) is int and size > 0:
                readable = (f"{size} B" if size < 1024 else
                            f"{size / 1024:.1f} KiB" if size < 1048576 else
                            f"{size / 1048576:.1f} MiB")
                label = labels[kind] + f" ({readable})"
            else:
                label = labels[kind]
            return f"[{label}]({url})"

        lines = ["", "## Downloads", "",
                 "| Architecture | License | Static | Shared | Debug Add-on | Develop |",
                 "| --- | --- | --- | --- | --- | --- |"]
        for arch in architectures:
            for license_ in licenses:
                static = slots.get((arch, license_, "static"))
                shared = slots.get((arch, license_, "shared"))
                if static is None and shared is None:
                    continue
                lines.append("| " + " | ".join((
                    arch.upper(), license_.upper(),
                    cell(static, "binary"), cell(shared, "binary"),
                    cell(shared, "debug"), cell(shared, "develop"),
                )) + " |")
        downloads = "\n".join(lines + [
            "", "License notices and an SPDX SBOM are included in each archive.",
            "", "## Source and build", "",
        ])
    if snapshot:
        source = (records or [{}])[0].get("source_commit")
        if source:
            source = commit_sha(source)
            source_line = f"**Source:** [FFmpeg {version}]({UPSTREAM_URL}/commit/{source}) ({source[:12]})"
        else:
            source_line = f"**Source:** FFmpeg {version} (Master snapshot)"
    else:
        source_line = f"**Source:** [FFmpeg n{version}]({UPSTREAM_URL}/tree/n{version})"
    build = ""
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) and re.fullmatch(r"[1-9][0-9]*", run_id):
        url = f"https://github.com/{repo}/actions/runs/{run_id}"
        if re.fullmatch(r"[1-9][0-9]*", attempt):
            url += f"/attempts/{attempt}"
        build = f"\n**Build:** [GitHub Actions]({url})"
    return title, render_template("release.md", downloads=downloads, source=source_line, build=build)


def proposal_message(version: str, parent: str, paths: list[str]) -> str:
    version_name(version)
    if parent != "base":
        version_name(parent)
    return render_template("proposal-pr.md", version=version, parent=parent,
                           changes="\n".join(f"- `{path}`" for path in paths),
                           verification="## Verification\n\nSee the PR Checks tab for the current full MSVC build matrix.")


def repair_title(version: str, subject: str) -> str:
    """Validate the repair Agent's title; never invent a fallback."""
    version_name(version)
    prefix = f"fix({version}): "
    if (not isinstance(subject, str) or not subject.startswith(prefix)
            or len(subject) > 120 or subject != subject.strip()
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .,/_()+:\-]*", subject[len(prefix):])
            or subject[len(prefix):].lower() in {"repair failed msvc build", "fix build", "fix compilation error", "repair build", "fix msvc build"}):
        raise ValueError("Agent must provide a concrete repair title for the target version")
    return subject

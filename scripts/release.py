"""Publish a complete version matrix and update the public Data index."""
import argparse
import json
import os
import re
import shutil
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from package import asset_names, file_hash
from plan import LTS, digest, number, published, settings


def run(*args, cwd=None):
    subprocess.run(args, cwd=cwd, check=True)


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def validate_pr_plan(receipt, run_id, pr, base, head, version, pin):
    """Require the complete original PR plan and the tree approved for merge."""
    from pr import recipe_identity
    plan = receipt["plan"]
    if (receipt["run"] != str(run_id) or receipt["pr"] != pr or receipt["base"] != base
            or receipt["head"] != head or receipt["tree"] != git("rev-parse", head + "^{tree}")
            or not re.fullmatch(r"[0-9a-f]{40}", receipt["commit"])
            or plan["version"] != version or plan["pin"] != pin
            or date.fromisoformat(receipt["date"]).isoformat() != receipt["date"]):
        raise ValueError("Validated build plan does not match the accepted PR")
    identity = recipe_identity(head, version)
    rows = plan["targets"]
    if (plan["jobs"] != rows or any(row.get("reuse") is not None for row in rows)
            or len(rows) != len(identity)
            or {row["slot"]: row["recipe_hash"] for row in rows} != identity):
        raise ValueError("PR publication requires every freshly built target")
    if pin and (plan["source"]["ref"] != pin["ref"] or plan["source"]["sha512"] != pin["sha512"]):
        raise ValueError("Validated Master source pin differs")


def collect(plan, artifacts, day, output, repository, *, build=None):
    expected = {f"{triplet}-{linkage}-{mode}"
                for triplet in settings()["TRIPLETS"].split()
                for linkage in settings()["LINKAGES"].split()
                for mode in settings()["LICENSES"].split()}
    if len(plan["targets"]) != len(expected) or {r["slot"] for r in plan["targets"]} != expected:
        raise ValueError("Release requires the complete public target matrix")
    output.mkdir(parents=True, exist_ok=True)
    variants = {}
    for row in plan["targets"]:
        slot = row["slot"]
        folder = artifacts / f"{plan['version']}-{slot}"
        reuse = row.get("reuse")
        if build is not None:
            if reuse is not None or json.loads((folder / "build.json").read_text(encoding="utf-8")) != build:
                raise ValueError(f"Artifact was not built from the validated PR checkout: {slot}")
        variant = dict(reuse) if reuse else json.loads((folder / "variant.json").read_text(encoding="utf-8"))
        if (variant["format"] != 1 or variant["recipe_hash"] != row["recipe_hash"]
                or variant["source_pin"] != plan["source"]):
            raise ValueError(f"Wrong artifact identity: {slot}")
        if not reuse and variant["date"] != day:
            raise ValueError(f"Wrong build date: {slot}")
        kinds = asset_names(plan["version"], slot, variant["date"])
        if set(variant) & {"binary", "debug", "develop"} != set(kinds):
            raise ValueError(f"Wrong distribution asset set: {slot}")
        for kind, name in kinds.items():
            asset = variant[kind]
            if asset["file"] != name:
                raise ValueError(f"Wrong asset filename: {slot}")
            if reuse:
                prefix = f"https://github.com/{repository}/releases/download/"
                url = asset["url"]
                if not url.startswith(prefix) or not url.endswith("/" + name):
                    raise ValueError("Published asset belongs to a different repository")
                tag = url[len(prefix):].split("/")[0]
                run("gh", "release", "download", tag, "--repo", repository,
                    "--pattern", name, "--dir", str(output))
                path = output / name
            else:
                path = folder / name
            if path.stat().st_size != asset["size"] or file_hash(path) != asset["sha256"]:
                raise ValueError(f"Corrupt asset: {name}")
            if not reuse:
                shutil.copyfile(path, output / name)
        variants[slot] = variant
    return variants


def register(data, version, release):
    snapshot = version == "master"
    kind, key = ("master", int(release["date"][:4])) if snapshot else ("releases", version)
    path = data / kind / f"{key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    shard = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
        "year" if snapshot else "version": key,
        "lts": not snapshot and ".".join(version.split(".")[:2]) in LTS, "releases": []}
    shard["releases"].insert(0, release)
    header = [f"  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)},"
              for k, v in shard.items() if k != "releases"]
    rows = ["    " + json.dumps(r, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            for r in shard["releases"]]
    path.write_text("{\n" + "\n".join(header) + '\n  "releases": [\n' + ",\n".join(rows) + "\n  ]\n}\n", encoding="utf-8")
    index_path = data / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    index[kind] = sorted(set(index[kind]) | {key}, key=(None if snapshot else number), reverse=True)
    index_path.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")


def push_data(data, tag):
    run("git", "add", "-A", cwd=data)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=data).returncode:
        run("git", "commit", "-m", f"Release {tag}", cwd=data)
        run("git", "push", "origin", "HEAD:data", cwd=data)


def release_by_tag(repository, tag):
    response = subprocess.run(["gh", "api", f"repos/{repository}/releases/tags/{tag}"],
                              capture_output=True, text=True)
    if not response.returncode:
        return json.loads(response.stdout)
    if "HTTP 404" not in response.stderr:
        raise RuntimeError(response.stderr)
    return None


def verify_assets(response, release, draft=False):
    expected = {asset["file"]: asset for variant in release["variants"].values()
                for kind, asset in variant.items() if kind in ("binary", "debug")}
    if (response["draft"] != draft or response["tag_name"] != release["tag"]
            or response["prerelease"] != ("version" in release)):
        raise ValueError("Release state or identity differs")
    actual = {asset["name"]: asset for asset in response["assets"]}
    if set(expected) != set(actual):
        raise ValueError("Release assets differ")
    for name, remote in actual.items():
        asset = expected[name]
        if remote["size"] != asset["size"] or remote.get("digest") != "sha256:" + asset["sha256"]:
            raise ValueError(f"Published asset digest mismatch: {name}")
        if not draft and remote["browser_download_url"] != asset["url"]:
            raise ValueError(f"Published asset URL mismatch: {name}")


def verify_remote(repository, release):
    response = release_by_tag(repository, release["tag"])
    if response is None:
        raise ValueError("Release not found")
    verify_assets(response, release)


def release_title(release):
    name = "FFmpeg Master" if "version" in release else f"FFmpeg {release['tag'].split('-')[1]}"
    revision = re.search(r"R\d+$", release["tag"])
    return f"{name} (MSVC Prebuilt) — {release['date']}" + (f" {revision[0]}" if revision else "")


def retention_fields(version, day, now, previous):
    """Choose a snapshot's lifetime once, at publication (UTC)."""
    if version != "master":
        return {}
    day = date.fromisoformat(day)
    def quarter(d):
        return d.year, (d.month - 1) // 3
    days = [date.fromisoformat(r["date"]) for r in previous]
    if not any(quarter(d) == quarter(day) for d in days):
        return {}
    elif not any((d.year, d.month) == (day.year, day.month) for d in days):
        lifetime = 365
    elif not any(d.isocalendar()[:2] == day.isocalendar()[:2] for d in days):
        lifetime = 30
    else:
        lifetime = 7
    expires = now.astimezone(timezone.utc).replace(microsecond=0) + timedelta(days=lifetime)
    return {"expires_at": expires.isoformat().replace("+00:00", "Z")}


def retention_notes(release):
    expires = release.get("expires_at")
    if expires is None:
        return "This release is retained permanently and is not subject to automatic cleanup."
    return (f"This snapshot is scheduled for automatic deletion after **{expires}** (UTC). "
            "The Release and its downloadable assets will be removed; the Git tag will be preserved.")


def release_notes(release, source, repository, *, build_run=None):
    variants = release["variants"]
    lines = ["Prebuilt FFmpeg binaries for Windows, built with MSVC and vcpkg.",
             "", "## Retention", "", retention_notes(release),
             "", "## Downloads", "",
             "| Architecture | Shared LGPL | Shared GPL | Static LGPL | Static GPL |",
             "| --- | --- | --- | --- | --- |"]
    for arch in ("x64", "arm64", "x86", "arm"):
        cells = []
        for linkage in ("shared", "static"):
            for mode in ("lgpl", "gpl"):
                variant = variants[f"{arch}-windows-{linkage}-{mode}"]
                cells.append(" · ".join(f"[{kind.title()}]({variant[kind]['url']})"
                                        for kind in ("binary", "debug") if kind in variant))
        lines.append("| " + " | ".join([arch.upper(), *cells]) + " |")
    upstream = "https://github.com/" + source["repository"]
    ref = source["ref"]
    source_link = (f"[FFmpeg {release['version']}]({upstream}/commit/{ref}) ({ref[:12]})"
                   if "version" in release else f"[FFmpeg {ref}]({upstream}/tree/{ref})")
    lines.extend(["", "**Binary:** Includes executables (Shared also includes DLLs, headers and import libraries).",
                  "**Debug:** Adds debug libraries and PDBs to the matching Binary. Extract both archives into the same directory.",
                  "", "License notices and an SPDX SBOM are included in each archive.",
                  "", "## Source and build", "", "**Source:** " + source_link])
    if build_run or os.environ.get("GITHUB_RUN_ID"):
        run_id = build_run or os.environ["GITHUB_RUN_ID"]
        url = f"https://github.com/{repository}/actions/runs/{run_id}"
        lines.append(f"**Build:** [GitHub Actions]({url})")
    return "\n".join(lines)


def upload_release(repository, release, output, notes, latest, *, commit=None):
    tag = release["tag"]
    if release_by_tag(repository, tag) is not None:
        raise ValueError(f"Release already exists: {tag}")
    fields = {"tag_name": tag, "name": release_title(release), "body": notes,
              "target_commitish": commit or os.environ["GITHUB_SHA"], "draft": True,
              "prerelease": "version" in release}
    response = json.loads(subprocess.check_output(
        ["gh", "api", "--method", "POST", f"repos/{repository}/releases", "--input", "-"],
        input=json.dumps(fields), text=True))
    endpoint = f"repos/{repository}/releases/{response['id']}"
    try:
        names = [asset["file"] for variant in release["variants"].values()
                 for kind, asset in variant.items() if kind in ("binary", "debug")]
        run("gh", "release", "upload", tag, "--repo", repository,
            *map(str, (output / name for name in names)))
        verify_assets(json.loads(subprocess.check_output(["gh", "api", endpoint], text=True)), release, draft=True)
        run("gh", "api", "--method", "PATCH", endpoint, "-F", "draft=false",
            "-f", f"make_latest={'true' if latest else 'false'}")
    except Exception:
        # Only discard the draft created by this invocation, never an earlier release.
        current = json.loads(subprocess.check_output(["gh", "api", endpoint], text=True))
        if current["draft"]:
            run("gh", "api", "--method", "DELETE", endpoint)
        raise


def release_record(plan, variants, day, tag, repository):
    release = {"tag": tag, "date": day, "variants": {}}
    if plan["version"] == "master":
        release.update(version=plan["pin"]["version"], commit=plan["pin"]["ref"])
    for slot, variant in variants.items():
        assets = {kind: {**variant[kind], "url":
                  f"https://github.com/{repository}/releases/download/{tag}/{variant[kind]['file']}"}
                  for kind in ("binary", "debug") if kind in variant}
        release["variants"][slot] = {**variant, **assets}
    return release


def publication_tag(plan, variants, day, repository, data):
    base = f"ffmpeg-{plan['version']}-{day[2:].replace('-', '')}"
    tags = {release["tag"] for release in published(data, plan["version"])}
    if plan["version"] == "master":
        # Expired Releases are removed from Data, but their Git tags remain.
        refs = git("ls-remote", "--tags", "--refs", "origin", f"refs/tags/{base}", f"refs/tags/{base}R*")
        tags.update(line.split()[1].removeprefix("refs/tags/") for line in refs.splitlines())
    revision = 1
    while True:
        tag = base if revision == 1 else base + "R" + str(revision)
        if tag not in tags:
            return release_record(plan, variants, day, tag, repository)
        revision += 1


def publish(plan, artifacts, day, data, output, *, commit=None, build=None, build_run=None):
    repository = os.environ["GITHUB_REPOSITORY"]
    version = plan["version"]
    variants = collect(plan, artifacts, day, output, repository, build=build)
    commit = commit or os.environ["GITHUB_SHA"]
    if git("rev-parse", "HEAD") != commit:
        raise ValueError("Publication checkout differs from build checkout")
    release = publication_tag(plan, variants, day, repository, data)
    release.update(retention_fields(version, day, datetime.now(timezone.utc),
                                    published(data, version) if version == "master" else []))
    tag = release["tag"]
    notes = release_notes(release, plan["source"], repository, build_run=build_run)
    index = json.loads((data / "index.json").read_text(encoding="utf-8"))
    latest = version != "master" and number(version) >= max(map(number, index["releases"]), default=(0, 0, 0))
    # All matrix archives were checked before creating any tag or release.
    annotation = {"repository_commit": commit, "release": release, "batch": digest(release)}
    run("gh", "auth", "setup-git")
    run("git", "tag", "-a", tag, commit, "-m", json.dumps(annotation, separators=(",", ":")))
    run("git", "push", "origin", "refs/tags/" + tag)
    upload_release(repository, release, output, notes, latest, commit=commit)
    register(data, version, release)
    push_data(data, tag)


def publish_validated(receipt, artifacts, data, output, event):
    """Publish the accepted PR artifacts at the exact merged commit, without rebuilding."""
    from generate import recipe
    from pr import series_hash
    source_run = event["workflow_run"]
    repository = os.environ["GITHUB_REPOSITORY"]
    commit = git("rev-parse", "HEAD")
    if (source_run["name"] != "Validate" or source_run["event"] != "pull_request"
            or source_run["conclusion"] != "success" or source_run["head_repository"]["full_name"] != repository
            or receipt["run"] != str(source_run["id"])
            or not any(item["number"] == receipt["pr"] and item["head"]["sha"] == receipt["head"]
                       and item["base"]["sha"] == receipt["base"] for item in source_run["pull_requests"])
            or series_hash(receipt["base"], commit) != series_hash(receipt["base"], receipt["head"])
            or git("rev-parse", "HEAD^{tree}") != receipt["tree"]):
        raise ValueError("Merged checkout differs from the validated PR build")
    run("git", "merge-base", "--is-ancestor", commit, "origin/main")
    plan, day = receipt["plan"], receipt["date"]
    config, pin = recipe(plan["version"])["source"], plan["pin"]
    expected = {"repository": config["repo"],
                "ref": pin["ref"] if pin else config["ref"].replace("${VERSION}", plan["version"]),
                "sha512": pin["sha512"] if pin else config["sha512"]}
    if plan["source"] != expected:
        raise ValueError("Publication source differs from the merged recipe")
    build = {key: receipt[key] for key in ("run", "commit", "tree")}
    publish(plan, artifacts, day, data, output, commit=commit, build=build,
            build_run=source_run["id"])


def recover(tag, data):
    run("git", "fetch", "origin", f"refs/tags/{tag}:refs/tags/{tag}")
    annotation = json.loads(git("for-each-ref", "--format=%(contents)", f"refs/tags/{tag}"))
    release = annotation["release"]
    if annotation["batch"] != digest(release) or git("rev-parse", tag + "^{commit}") != annotation["repository_commit"]:
        raise ValueError("Invalid release annotation")
    if release["tag"] != tag:
        raise ValueError("Tag and release annotation differ")
    verify_remote(os.environ["GITHUB_REPOSITORY"], release)
    version = re.fullmatch(r"ffmpeg-(master|\d+\.\d+(?:\.\d+)?)-\d{6}(?:R\d+)?", tag)[1]
    if any(item["tag"] == tag for item in published(data, version)):
        raise ValueError(f"Release already registered: {tag}")
    register(data, version, release)
    push_data(data, tag)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--artifacts", type=Path, default=Path("artifacts"))
    parser.add_argument("--date")
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--output", type=Path, default=Path("publication"))
    parser.add_argument("--recover")
    parser.add_argument("--validated-plan", type=Path, help="Publish a merged PR's original build receipt")
    args = parser.parse_args()
    if os.environ.get("GITHUB_REF") != "refs/heads/main":
        parser.error("Publication and recovery are only permitted on main")
    if args.recover:
        recover(args.recover, args.data)
    elif args.validated_plan:
        if os.environ.get("GITHUB_EVENT_NAME") != "workflow_run":
            parser.error("PR publication requires the Validate workflow event")
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        publish_validated(json.loads(args.validated_plan.read_text(encoding="utf-8")),
                          args.artifacts, args.data, args.output, event)
    else:
        publish(json.loads(args.plan.read_text(encoding="utf-8")), args.artifacts, args.date, args.data, args.output)

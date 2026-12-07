"""Discover stable FFmpeg releases and prepare version recipe proposals."""
import argparse
import hashlib
import itertools
import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path

import yaml

from generate import ROOT, number, recipe, versions
from plan import LTS, maintained, published, settings
from pr import audit_reference, branch_pulls, proposal_version

UPSTREAM = "https://github.com/FFmpeg/FFmpeg"


def git(*args, cwd=ROOT):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


def discover(tags, local):
    known = {}
    for name in local:
        n = number(name)
        known[n[:2]] = max(n, known.get(n[:2], n))
    majors = {n[0] for n in known}
    eligible = []
    for name in tags:
        n = number(name)
        family = ".".join(name.split(".")[:2])
        if n[0] > max(majors, default=0) or (n[0] in majors and (
                family in LTS or n[:2] in known or n[:2] > max(f for f in known if f[0] == n[0]))):
            eligible.append(name)
    return [name for name in maintained([*local, *eligible]) if name not in local]


def delta(base, desired):
    result = {key: None for key in base.keys() - desired.keys()}
    for key, value in desired.items():
        if key not in base or base[key] != value:
            result[key] = delta(base[key], value) if isinstance(base.get(key), dict) and isinstance(value, dict) else value
    return result


def predecessor(version, data):
    matrix = settings()
    slots = {f"{a}-{b}-{c}" for a, b, c in itertools.product(matrix["TRIPLETS"].split(),
                                                             matrix["LINKAGES"].split(), matrix["LICENSES"].split())}
    for name in sorted(versions(), key=number, reverse=True):
        if number(name)[:2] != number(version)[:2] or number(name) >= number(version):
            continue
        for release in published(data, name):
            if set(release["variants"]) == slots and all(
                not v.get("note") and (v.get("recipe_hash") or v.get("abi")) for v in release["variants"].values()):
                return name, release["tag"]
    return None


def proposal(version, checksum, data):
    family = ".".join(version.split(".")[:2])
    directory = ROOT / "ffmpeg"
    path = directory / f"{version}.yaml"
    docs = {}
    if version != family and not (directory / f"{family}.yaml").exists():
        docs[family] = {"extends": "base", "patches": []}
    declaration = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {
        "extends": family if version != family else "base"}
    if not path.exists() and version != family and (directory / f"{family}.yaml").exists():
        old = predecessor(version, data)
        if old:
            name, tag = old
            git("fetch", "--no-tags", "origin", f"refs/tags/{tag}:refs/tags/{tag}")
            commit = git("rev-parse", tag + "^{commit}")
            git("merge-base", "--is-ancestor", commit, "HEAD")
            with tempfile.TemporaryDirectory() as temp:
                historical = Path(temp)
                for file in git("ls-tree", "-r", "--name-only", commit, "ffmpeg").splitlines():
                    if file.endswith(".yaml"):
                        (historical / Path(file).name).write_text(git("show", f"{commit}:{file}"), encoding="utf-8")
                desired = recipe(name, historical)
                for patch in desired.get("patches", []):
                    previous = subprocess.check_output(["git", "show", f"{commit}:patches/{patch}"], cwd=ROOT)
                    current = ROOT / "patches" / patch
                    if not current.is_file() or current.read_bytes().replace(b"\r\n", b"\n") != previous.replace(b"\r\n", b"\n"):
                        raise ValueError(f"Published patch has changed: {patch}")
                parent = recipe(family)
                for cfg in (desired, parent):
                    cfg.pop("source", None)
                    cfg.pop("extends", None)
                declaration = {"extends": family, **delta(parent, desired)}
    declaration["source"] = {"method": "git", "repo": "ffmpeg/ffmpeg", "ref": "n${VERSION}", "sha512": checksum}
    docs[version] = declaration
    return docs


def checksum(version):
    h = hashlib.sha512()
    with urllib.request.urlopen(f"{UPSTREAM}/archive/refs/tags/n{version}.tar.gz", timeout=120) as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def apply(version, supplied, data):
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version):
        raise ValueError(f"Invalid version: {version}")
    if version in versions():
        return
    git("ls-remote", "--exit-code", "--tags", UPSTREAM, f"refs/tags/n{version}")
    branch = f"auto/ffmpeg-{version}"
    if branch_pulls(branch):
        print(f"Version proposal already exists: {branch}")
        return
    remote = git("ls-remote", "--heads", "origin", branch)
    if remote:
        git("fetch", "--no-tags", "origin", branch)
        orphan = git("rev-parse", "FETCH_HEAD")
        if orphan != remote.split()[0]:
            raise ValueError("Proposal branch changed during recovery")
        parent = git("merge-base", "HEAD", orphan)
        proposal_version(parent, orphan, version)
        if audit_reference(parent, orphan, version):
            raise ValueError("Existing repaired branch requires its reviewed delivery")
    value = supplied or checksum(version)
    if not re.fullmatch(r"[0-9a-f]{128}", value):
        raise ValueError("Invalid SHA512")
    docs = proposal(version, value, data)
    original = git("rev-parse", "HEAD")
    git("switch", "-c", branch)
    try:
        for name, document in docs.items():
            path = ROOT / "ffmpeg" / f"{name}.yaml"
            path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
            git("add", str(path))
        git("commit", "-m", f"feat(ffmpeg): add {version} build spec")
        subprocess.run(["gh", "auth", "setup-git"], check=True)
        if remote:
            git("push", f"--force-with-lease=refs/heads/{branch}:{orphan}", "origin", branch)
        else:
            git("push", "-u", "origin", branch)
        label = f"version:{version}"
        subprocess.run(["gh", "label", "create", label, "--color", "1d76db", "--force"], check=True)
        body = (f"Add support for [FFmpeg n{version}]({UPSTREAM}/tree/n{version}).\n\n"
                f"**Configuration:** inherits `{docs[version]['extends']}`.\n\n"
                "## Changes\n" + "\n".join(f"- `ffmpeg/{name}.yaml`" for name in docs)
                + "\n\n## Validation\nSee PR checks for the full MSVC build matrix.")
        subprocess.run(["gh", "pr", "create", "--base", "main", "--head", branch, "--label", label,
                        "--title", f"Build FFmpeg {version}", "--body", body], check=True)
    finally:
        git("switch", "--detach", original)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version")
    parser.add_argument("--sha512", default="")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--data", type=Path, default=ROOT / "data")
    args = parser.parse_args()
    tags = [m[1] for line in git("ls-remote", "--tags", UPSTREAM).splitlines()
            if (m := re.search(r"\trefs/tags/n(\d+\.\d+(?:\.\d+)?)$", line))]
    selected = [args.version] if args.version else discover(tags, versions())
    print("New versions:", selected)
    if args.apply:
        for version in selected:
            apply(version, args.sha512, args.data)

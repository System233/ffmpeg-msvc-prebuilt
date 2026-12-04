"""Discover upstream FFmpeg tags and propose new version specifications."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import urllib.request
from pathlib import Path

import yaml

from .versions import ROOT, versions, has_source, maintained_versions


UPSTREAM = "https://github.com/FFmpeg/FFmpeg.git"
_TAG = re.compile(r"refs/tags/n(\d+)\.(\d+)(?:\.(\d+))?(?:\^\{\})?$")


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                          text=True, check=True)


def select_new_versions(tags: set[tuple[int, int, int]], local: list[str]) -> list[str]:
    """Advance maintained release lines, never backfill missing historical tags."""
    def format_tag(version):
        a, b, c = version
        return f"{a}.{b}.{c}" if c else f"{a}.{b}"

    known = {}
    for name in local:
        number = tuple(map(int, name.split(".")))
        number += (0,) * (3 - len(number))
        family = number[:2]
        known[family] = max(known.get(family, number), number)
    majors = {family[0] for family in known}
    newest_major = max(majors, default=0)
    # A new minor of an existing major can supersede its old Latest.
    # Do not introduce an absent older major; within a supported major, an
    # LTS line remains independently eligible even if its minor is older.
    from .identity import is_lts
    eligible = {v for v in tags if ((v[0] in majors and is_lts(format_tag(v))) or v[0] > newest_major or
        (v[0] in majors and (v[:2] in known or
         v[:2] > max(f for f in known if f[0] == v[0]))))}
    candidates = {format_tag(v) for v in eligible | set(known.values())}
    existing = {format_tag(v) for v in known.values()}
    return [v for v in maintained_versions(list(candidates)) if v not in existing]


def discover() -> list[str]:
    """Discover only new stable releases, never historical gaps."""
    output = _git("ls-remote", "--tags", UPSTREAM).stdout
    tags: set[tuple[int, int, int]] = set()
    for line in output.splitlines():
        if "\t" not in line:
            continue
        match = _TAG.fullmatch(line.split("\t", 1)[1])
        if match:
            number = tuple(int(x or 0) for x in match.groups())
            if number[0] >= 3:
                tags.add(number)
    return select_new_versions(tags, [v for v in versions() if has_source(v)])


def _eligible_publications(name: str, data: Path) -> list[dict]:
    from . import catalog
    from .release_trigger import parse_tag
    from .targets import load_targets, parse_package
    expected = set()
    for target in load_targets():
        _, roots = parse_package(target.package)
        license_ = next(x.removeprefix("all-") for x in roots if x.startswith("all-"))
        expected.add(f"{target.triplet}-{'static' if 'static' in roots else 'shared'}-{license_}")
    result = []
    for release in catalog.load_shard(data,"releases",name)["releases"]:
        if (set(release["variants"]) != expected or any(
                v.get("note") or not (v.get("recipe_hash") or v.get("abi"))
                for v in release["variants"].values())):
            continue
        try:
            if parse_tag(release["tag"]) != (name,release["date"]):
                continue
        except ValueError:
            continue
        result.append(release)
    return result


def published_predecessor(version: str, *, data: Path) -> tuple[str,str] | None:
    """Choose the latest fully published and unflagged patch in the same series."""
    from . import catalog
    from .identity import release_order
    requested = tuple(map(int,version.split(".")))
    requested += (0,)*(3-len(requested))
    candidates = []
    for name in catalog.manifest(data)["releases"]:
        number = tuple(map(int,name.split(".")))
        number += (0,)*(3-len(number))
        if number[:2] != requested[:2] or number >= requested:
            continue
        valid = _eligible_publications(name,data)
        if valid:
            latest = max(valid,key=lambda r:release_order(r["date"],r["tag"]))
            candidates.append((number,name,latest["tag"]))
    if not candidates:
        return None
    _,name,tag = max(candidates)
    return name,tag


def _recipe_delta(base: dict, desired: dict) -> dict:
    """Materialize a snapshot delta, never an extends chain to an older patch."""
    result = {}
    for key in sorted(base.keys()-desired.keys()):
        result[key] = None
    for key,value in desired.items():
        if key not in base:
            result[key] = value
        elif base[key] != value:
            if isinstance(base[key],dict) and isinstance(value,dict):
                result[key] = _recipe_delta(base[key],value)
            else:
                result[key] = value
    return result


def inherited_recipe(version: str, predecessor: tuple[str,str], base: str,
                     *, source_root: Path, data: Path) -> dict:
    """Read the exact published recipe at its Git tag; reject changed patch bytes."""
    import tempfile
    from . import catalog
    from .autoheal.scope import _tree
    from .autoheal.models import commit_sha
    from .spec import read_spec
    name,tag = predecessor
    version_number = tuple(map(int,version.split(".")))
    old_number = tuple(map(int,name.split(".")))
    if old_number[:2] != version_number[:2] or old_number >= version_number:
        raise ValueError("Inheritance must stay within the same older release family")
    # A branch's commit message cannot invent a publication record.
    if name not in catalog.manifest(data)["releases"] or not any(
            r["tag"] == tag for r in _eligible_publications(name,data)):
        raise ValueError("Inherited recipe is not an eligible published release")
    base = commit_sha(base)
    commit = commit_sha(_git("rev-parse",f"refs/tags/{tag}^{{commit}}").stdout.strip())
    _git("merge-base","--is-ancestor",commit,base)
    with tempfile.TemporaryDirectory(prefix="ffbuild-inherit-") as temp:
        published=Path(temp)/"published"
        _tree(ROOT,commit,published)
        cfg,_=read_spec(name,directory=published/"ffmpeg")
        if not cfg.get("source",{}).get("sha512"):
            raise ValueError("Published predecessor lacks a pinned source")
        for patch in cfg.get("patches",[]):
            if not isinstance(patch,str) or not re.fullmatch(r"[0-9]+\.x/[A-Za-z0-9._-]+\.patch",patch):
                raise ValueError("Unsafe published patch reference")
            current=source_root/"patches"/patch
            original=published/"patches"/patch
            if (not current.is_file() or current.is_symlink() or
                    not original.is_file() or current.read_bytes()!=original.read_bytes()):
                raise ValueError("Published predecessor patch differs from current repository: "+patch)
        cfg.pop("source",None)
        cfg.pop("extends",None)
        return cfg


def _source_sha512(version: str) -> str:
    uri = f"https://github.com/FFmpeg/FFmpeg/archive/refs/tags/n{version}.tar.gz"
    hasher = hashlib.sha512()
    with urllib.request.urlopen(uri, timeout=120) as response:
        while data := response.read(1024 * 256):
            hasher.update(data)
    return hasher.hexdigest()


def _proposal_documents(version: str, checksum: str, *, source_root: Path | None = None,
                        inherited: dict | None = None) -> dict[str, dict]:
    """Compute proposal data with the exact family-relative published recipe delta."""
    from .spec import read_spec, load_recipe
    root = source_root or ROOT
    def read(name):
        file=root/"ffmpeg"/f"{name}.yaml"
        return load_recipe(file) if file.is_file() else None
    family = ".".join(version.split(".")[:2])
    old = read(version)
    docs = {}
    if version != family and read(family) is None:
        docs[family] = {"extends":"base","patches":[]}
    if old is not None:
        source = old.get("source") or {}
        if source.get("ref") and source.get("sha512"):
            raise ValueError("Source-backed version already exists")
        declaration = dict(old)
    else:
        declaration = {"extends":family if version != family else "base"}
    if inherited is not None:
        if version == family or old is not None or read(family) is None:
            raise ValueError("Published inheritance is only for a new patch in an existing family")
        parent,_=read_spec(family,directory=root/"ffmpeg")
        parent.pop("source",None)
        parent.pop("extends",None)
        declaration = {"extends":family,**_recipe_delta(parent,inherited)}
    declaration["source"] = {"method":"git","repo":"ffmpeg/ffmpeg",
                             "ref":"n"+chr(36)+"{VERSION}","sha512":checksum}
    docs[version] = declaration
    return docs


def _create_proposal(version: str, branch: str, label: str, docs: dict[str, dict]) -> None:
    from .messages import proposal_message
    body = proposal_message(version, docs[version].get("extends", "base"),
                            [f"ffmpeg/{name}.yaml" for name in docs])
    subprocess.run(["gh", "pr", "create", "--base", "main", "--head", branch,
                    "--title", f"Build FFmpeg {version}", "--label", label,
                    "--body", body], cwd=ROOT, check=True)


def proposal_source(version: str, message: str) -> tuple[str,str] | None:
    """Authenticate the scanner's narrow commit-message contract."""
    subject = f"feat(ffmpeg): propose {version} build spec"
    lines = message.rstrip().splitlines()
    if lines == [subject]:
        return None
    if (len(lines) != 3 or lines[0] != subject or lines[1] != ""
            or not lines[2].startswith("Recipe-Source: ")):
        raise ValueError("Unexpected orphan proposal commit")
    from .release_trigger import parse_tag
    tag = lines[2].removeprefix("Recipe-Source: ")
    name, _ = parse_tag(tag)
    if name.split(".")[:2] != version.split(".")[:2] or tuple(map(int,name.split("."))) >= tuple(map(int,version.split("."))):
        raise ValueError("Invalid published predecessor")
    return name,tag


def _recover_proposal(version: str, branch: str, remote: str, original: str, checksum: str) -> dict:
    from .autoheal import github
    from .autoheal.models import commit_sha
    from .autoheal.scope import check_pr
    fields = remote.split()
    if len(fields) != 2 or fields[1] != f"refs/heads/{branch}":
        raise ValueError("Invalid orphan branch reference")
    sha = commit_sha(fields[0])
    detail = github.api(f"repos/{github.repository()}/commits/{sha}?per_page=100")
    if (detail.get("author") or {}).get("login") != "ffmpeg-dev[bot]" or (detail.get("committer") or {}).get("login") != "ffmpeg-dev[bot]":
        raise ValueError("Orphan proposal is not authenticated Bot work")
    inherited = proposal_source(version,(detail.get("commit") or {}).get("message",""))
    parents = detail.get("parents") or []
    if len(parents) != 1:
        raise ValueError("Orphan proposal must be one commit")
    parent = commit_sha(parents[0]["sha"])
    _git("fetch", "origin", sha)
    _git("merge-base", "--is-ancestor", parent, original)
    import tempfile
    from .autoheal.scope import _tree
    with tempfile.TemporaryDirectory(prefix="ffbuild-proposal-") as temp:
        source=Path(temp)/"base"
        _tree(ROOT,parent,source)
        recipe=inherited_recipe(version,inherited,parent,source_root=source,data=ROOT/"data") if inherited else None
        docs=_proposal_documents(version,checksum,source_root=source,inherited=recipe)
    paths = check_pr({version:True}, original, sha, ROOT)
    if set(paths) != {f"ffmpeg/{v}.yaml" for v in docs}:
        raise ValueError("Orphan proposal changed unexpected files")
    for name, expected in docs.items():
        if yaml.safe_load(_git("show", f"{sha}:ffmpeg/{name}.yaml").stdout) != expected:
            raise ValueError("Orphan proposal content differs from expected source")
    return docs


def apply_versions(new: list[str], *, sha512: str = "") -> None:
    """Isolate proposal failures; recover a verified pushed branch without overwriting it."""
    if not os.environ.get("GH_TOKEN"):
        raise RuntimeError("GH_TOKEN is required to create upstream version pull requests")
    subprocess.run(["gh", "auth", "setup-git"], cwd=ROOT, check=True)
    original = _git("rev-parse", "HEAD").stdout.strip()
    from .release_trigger import ensure_label
    from .autoheal import github
    from .spec import read_spec
    from .autoheal.scope import check_pr
    errors = []
    for version in new:
        try:
            if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version):
                raise ValueError(f"Invalid FFmpeg release: {version}")
            if (ROOT / "ffmpeg" / f"{version}.yaml").exists():
                source = read_spec(version, directory=ROOT / "ffmpeg")[0].get("source") or {}
                if source.get("ref") and source.get("sha512"):
                    continue
            probe = subprocess.run(["git", "ls-remote", "--exit-code", "--tags",
                                    UPSTREAM, f"refs/tags/n{version}"],
                                   capture_output=True, text=True)
            if probe.returncode or not probe.stdout.strip():
                raise ValueError(f"Upstream FFmpeg tag does not exist: n{version}")
            branch = f"auto/ffmpeg-{version}"
            owner = github.repository().split("/", 1)[0]
            existing = github.api(f"repos/{github.repository()}/pulls?head={owner}:{branch}&state=all")
            if not isinstance(existing, list):
                raise ValueError("Invalid existing proposal listing")
            if existing:
                # A manually closed proposal is a decision, not an invitation
                # to create it again every day. Never overwrite its branch.
                print(f"Already proposed: {version}")
                continue
            remote = _git("ls-remote", "origin", f"refs/heads/{branch}").stdout.strip()
            checksum = sha512 or _source_sha512(version)
            if not re.fullmatch(r"[0-9a-f]{128}", checksum):
                raise ValueError("Invalid source checksum")
            if remote:
                docs = _recover_proposal(version, branch, remote, original, checksum)
                _create_proposal(version, branch, ensure_label(version), docs)
                continue
            predecessor = published_predecessor(version,data=ROOT/"data")
            recipe = inherited_recipe(version,predecessor,original,source_root=ROOT,data=ROOT/"data") if predecessor else None
            docs = _proposal_documents(version, checksum, inherited=recipe)
            label = ensure_label(version)
            _git("switch", "-c", branch)
            try:
                for name, declaration in docs.items():
                    path = ROOT / "ffmpeg" / f"{name}.yaml"
                    path.write_text(yaml.safe_dump(declaration, sort_keys=False), encoding="utf-8")
                    _git("add", f"ffmpeg/{name}.yaml")
                message = ["-m", f"feat(ffmpeg): propose {version} build spec"]
                if predecessor:
                    message.extend(["-m","Recipe-Source: "+predecessor[1]])
                _git("commit", *message)
                check_pr({version:True}, original, _git("rev-parse", "HEAD").stdout.strip(), ROOT)
                _git("push", "-u", "origin", branch)
                _create_proposal(version, branch, label, docs)
            finally:
                _git("switch", "--detach", original)
        except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            errors.append(f"{version}: {exc}")
            print(f"::error::{version}: {exc}")
    if errors:
        raise ValueError("Version proposal failures: " + "; ".join(errors))


def main(argv: list[str] | None = None) -> None:
    """CI-only mutation adapter; `ffbuild scan` is intentionally read-only."""
    import argparse
    import json

    parser = argparse.ArgumentParser(prog="python -m ffbuild.updates")
    parser.add_argument("--version", default="")
    parser.add_argument("--sha512", default="")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    found = [args.version] if args.version else discover()
    print(json.dumps(found))
    if args.apply:
        apply_versions(found, sha512=args.sha512)


if __name__ == "__main__":
    main()

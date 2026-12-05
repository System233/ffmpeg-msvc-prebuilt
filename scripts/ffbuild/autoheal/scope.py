"""Independent, final-stage file and FFmpeg patch-ownership checks."""
from __future__ import annotations

import re
from pathlib import Path
import subprocess
from ..process import bounded, git_bytes

import yaml as pyyaml

from ..identity import version_name, commit_sha, UPSTREAM_REPOSITORY


MAX_PATCH = 512 * 1024


def authorization(workspace: dict) -> dict[str,bool]:
    return {v:t["allow_new"] for v,t in workspace["targets"].items()}


def check_source_patches(after: Path, paths: list[str]) -> None:
    """Parse newly added upstream patches without applying or executing them."""
    for relative in paths:
        if not relative.startswith("patches/"):
            continue
        patch = after / relative
        text = bounded(patch, MAX_PATCH).decode("utf-8")
        if re.search(r"(?m)^(?:GIT binary patch|Binary files .* differ|(?:new file|deleted file|old|new) mode (?!100644$))", text):
            raise ValueError("Unsafe binary or non-regular upstream patch")
        # Git's parser handles both plain unified diffs and git-format patches.
        result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "apply",
                                 "--numstat", "-z", str(patch.resolve())],
                                cwd=after, capture_output=True, check=True)
        entries = result.stdout.split(b"\0")
        if not entries or entries[-1] != b"" or len(entries) < 2:
            raise ValueError("Source patch contains no textual changes")
        for entry in entries[:-1]:
            fields = entry.decode("utf-8").split("\t", 2)
            if len(fields) != 3 or not fields[0].isdigit() or not fields[1].isdigit():
                raise ValueError("Unexpected source patch change")
            path = fields[2]
            if (not path or "\\" in path or ":" in path or any(ord(c) < 32 for c in path)
                    or any(part.lower() in ("", ".", "..", ".git") for part in path.split("/"))):
                raise ValueError("Unsafe upstream patch path")


def _patch_list(document: object) -> set[str]:
    if not isinstance(document, dict):
        raise ValueError("Invalid FFmpeg version YAML")
    patches = document.get("patches", [])
    if not isinstance(patches, list) or any(not isinstance(p, str) for p in patches):
        raise ValueError("Invalid version patch list")
    return set(patches)


def source_delta(root: Path, base: str, head: str) -> bytes:
    return git_bytes(root,"diff","--binary","--full-index","--no-renames",
                "--no-ext-diff","--no-color",base,head)


def _delta(root: Path, *args: str) -> list[tuple[str, str]]:
    fields = git_bytes(root, "diff", "--name-status", "-z", "--no-renames", *args).decode("utf-8").split("\0")
    if fields[-1] != "" or len(fields[:-1]) % 2:
        raise ValueError("Unexpected Git delta")
    return list(zip(fields[0:-1:2], fields[1:-1:2]))


def _tree(root: Path, revision: str, dest: Path) -> None:
    """Read Git blobs without executing anything in the candidate revision."""
    import io
    import zipfile
    dest.mkdir()
    archive = git_bytes(root, "archive", "--format=zip", revision, "ffmpeg", "patches")
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        for info in z.infolist():
            name = info.filename
            if "\\" in name or ":" in name or name.startswith("/") or ".." in name.split("/"):
                raise ValueError("Unsafe candidate archive path")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Symlink in version configuration tree")
        z.extractall(dest)


def version_recipe_changed(target: str, base: str, head: str, root: Path) -> bool:
    """Compare resolved version declarations and the bytes of their referenced patches."""
    import tempfile
    from ..identity import commit_sha
    from ..spec import read_spec
    target = version_name(target)
    base, head = commit_sha(base), commit_sha(head)
    if base == head:
        return False
    with tempfile.TemporaryDirectory(prefix="ffbuild-recipe-") as tmp:
        before, after = Path(tmp) / "before", Path(tmp) / "after"
        _tree(root, base, before)
        _tree(root, head, after)
        if not (before / "ffmpeg" / f"{target}.yaml").is_file():
            return True
        old, _ = read_spec(target, directory=before / "ffmpeg")
        new, _ = read_spec(target, directory=after / "ffmpeg")
        if old != new:
            return True
        for name in old.get("patches", []):
            if not re.fullmatch(r"[0-9]+\.x/[A-Za-z0-9._-]+\.patch", name):
                raise ValueError("Invalid version patch reference")
            if (before / "patches" / name).read_bytes() != (after / "patches" / name).read_bytes():
                return True
    return False


def _rules(authorized: dict[str, bool], changed: list[tuple[str, str]], before: Path,
           after: Path) -> list[str]:
    """One scope gate for an authorized version set, including shared new patches."""
    from ..spec import read_spec, load_recipe
    if not authorized or any(version_name(v) != v or type(new) is not bool for v,new in authorized.items()):
        raise ValueError("Invalid authorized version set")
    targets = {f"ffmpeg/{v}.yaml":v for v in authorized}
    new_targets = {v for v in authorized if not (before/"ffmpeg"/f"{v}.yaml").is_file()}
    if any(not authorized[v] for v in new_targets):
        raise ValueError("Repair cannot create a different version")
    if not changed:
        raise ValueError("Empty automatic version change set")
    families = {f"ffmpeg/{'.'.join(v.split('.')[:2])}.yaml" for v in new_targets
                if len(v.split(".")) == 3}
    paths = []
    new_patches = []
    for status, path in changed:
        if path in paths or not isinstance(path,str) or "\\" in path or ".." in path.split("/"):
            raise ValueError(f"Unsafe or duplicate change: {path}")
        paths.append(path)
        if status not in ("A", "M"):
            raise ValueError(f"Disallowed change kind {status}: {path}")
        if path in targets and status == ("A" if targets[path] in new_targets else "M"):
            pass
        elif path in families and status == "A":
            if (before/path).exists() or load_recipe(after/path) != {"extends":"base", "patches":[]}:
                raise ValueError("New family must be an empty, previously nonexistent template")
        elif re.fullmatch(r"patches/[0-9]+\.x/[A-Za-z0-9._-]+\.patch", path) and status == "A":
            if (before/path).exists():
                raise ValueError(f"Existing patch cannot be changed: {path}")
            new_patches.append(path.removeprefix("patches/"))
        else:
            raise ValueError(f"Out of scope: {path}")
        file = after/path
        if (not file.is_file() or file.is_symlink() or
                any(parent.is_symlink() for parent in file.parents if after in parent.parents)):
            raise ValueError(f"Expected regular file: {path}")
    if not set(targets) <= set(paths):
        raise ValueError("Automatic change must include every authorized target YAML")
    references = {}
    original_references = {}
    for target in authorized:
        target_path = f"ffmpeg/{target}.yaml"
        references[target] = _patch_list(load_recipe(after/target_path))
        if target not in new_targets:
            original_references[target] = _patch_list(load_recipe(before/target_path))
            old_source = read_spec(target,directory=before/"ffmpeg")[0].get("source") or {}
            new_source = read_spec(target,directory=after/"ffmpeg")[0].get("source") or {}
            if old_source != new_source and not (authorized[target] and target != "master" and
                    not (old_source.get("ref") and old_source.get("sha512"))):
                raise ValueError("Existing source identity must not change")
        cfg, _ = read_spec(target,directory=after/"ffmpeg")
        if target != "master":
            source = cfg.get("source",{})
            if (source.get("method") != "git" or source.get("repo") != UPSTREAM_REPOSITORY
                    or source.get("ref") not in ("n${VERSION}", "n"+target)
                    or not re.fullmatch("[0-9a-f]{128}",str(source.get("sha512","")))):
                raise ValueError("Target must retain a pinned upstream FFmpeg stable source")
        for name in cfg.get("patches",[]):
            if not isinstance(name,str) or not re.fullmatch(r"[0-9]+\.x/[A-Za-z0-9._-]+\.patch",name):
                raise ValueError(f"Unsafe target patch reference: {name}")
            file = after/"patches"/name
            if not file.is_file() or file.is_symlink():
                raise ValueError(f"Missing target patch: {name}")
    for name in new_patches:
        owners = [v for v in authorized if name in references[v] and name not in original_references.get(v,set())]
        if not owners:
            raise ValueError(f"New patch is not directly referenced by target: {name}")
        if not any(v == "master" or name.split("/")[0] == v.split(".")[0]+".x" for v in owners):
            raise ValueError(f"Patch outside target major family: {name}")
    # Compare resolved declarations of every non-authorized historical version,
    # including inheritance provenance and references to newly added files.
    for file in sorted((before/"ffmpeg").glob("*.yaml")):
        other = file.stem
        if other in authorized or other == "base":
            continue
        old, old_files = read_spec(other,directory=before/"ffmpeg")
        new, new_files = read_spec(other,directory=after/"ffmpeg")
        if old != new or [p.name for p in old_files] != [p.name for p in new_files]:
            raise ValueError(f"Target change affects existing version: {other}")
        if set(new_patches).intersection(new.get("patches",[])):
            raise ValueError(f"New patch is referenced by another version: {other}")
    return paths


def _regular_git_modes(root: Path, *args: str) -> None:
    # Reject type and executable-bit changes even if the file name is allowed.
    fields = git_bytes(root, "diff", "--raw", "-z", "--no-renames", *args).decode("utf-8").split("\0")
    for header in fields[:-1:2]:
        columns = header.split()
        if len(columns) != 5 or columns[1] != "100644":
            raise ValueError("Only non-executable regular files may be changed")


def verify_pr_merge(root: Path, base: str, head: str, merge: str,
                    authorized: dict[str,bool]) -> list[str]:
    base,head,merge = map(commit_sha,(base,head,merge))
    parents = git_bytes(root,"rev-list","--parents","-n","1",merge).decode().split()
    if parents != [merge,base,head]:
        raise ValueError("PR merge commit does not match the recorded base and head")
    if git_bytes(root,"merge-tree","--write-tree",base,head).strip() != git_bytes(root,"rev-parse",merge+"^{tree}").strip():
        raise ValueError("PR merge tree does not match the recorded base and head")
    check_pr(authorized,base,head,root)
    return check_pr(authorized,base,merge,root)


def check_pr(authorized: dict[str,bool], base: str, head: str, root: Path) -> list[str]:
    import tempfile
    from ..identity import commit_sha
    base, head = commit_sha(base), commit_sha(head)
    merge_base = git_bytes(root, "merge-base", base, head).decode().strip()
    delta = _delta(root, merge_base, head)
    _regular_git_modes(root, merge_base, head)
    with tempfile.TemporaryDirectory(prefix="ffbuild-scope-") as temp:
        before, after = Path(temp) / "before", Path(temp) / "after"
        _tree(root, merge_base, before)
        _tree(root, head, after)
        return _rules(authorized, delta, before, after)


def check_worktree(authorized: dict[str,bool], base: str, root: Path, *,
                   allow_empty: bool = False) -> list[str]:
    """Check current candidate, including uncommitted and newly created files."""
    import tempfile
    from ..identity import commit_sha
    base = commit_sha(base)
    delta = dict((path, status) for status, path in _delta(root, base))
    staged = _delta(root, "--cached", base)
    _regular_git_modes(root, "--cached", base)
    _regular_git_modes(root, base)
    # A staged change must not hide behind a worktree reversal.
    for status, path in staged:
        if path not in delta:
            raise ValueError(f"Staged change hidden by worktree: {path}")
    runtime_files = {"agent_context.json", "fix_report.md"}
    runtime_dirs = set()
    for path in git_bytes(root, "ls-files", "--others", "--exclude-standard", "-z").decode("utf-8").split("\0"):
        if not path or path in runtime_files or path.split("/")[0] in runtime_dirs:
            continue
        delta[path] = "A"
    if allow_empty and not delta and not staged:
        return []
    def subset(changes):
        paths = {p for _,p in changes}
        return {v:new for v,new in authorized.items() if f"ffmpeg/{v}.yaml" in paths}
    with tempfile.TemporaryDirectory(prefix="ffbuild-scope-") as temp:
        before = Path(temp) / "before"
        _tree(root, base, before)
        if staged:
            staged_tree = git_bytes(root, "write-tree").decode().strip()
            staged_snapshot = Path(temp) / "staged"
            _tree(root, staged_tree, staged_snapshot)
            _rules(subset(staged), staged, before, staged_snapshot)
        changes = [(status,path) for path,status in sorted(delta.items())]
        return _rules(subset(changes), changes, before, root)


def check_series(base: str, head: str, authorized: dict[str, bool], root: Path) -> list[dict]:
    """Check one Agent-authored commit per authorized version, without executing it.

    Each commit has an independent scope and preserves every other existing
    recipe. A newly introduced patch can therefore be referenced by later
    authorized commits, but cannot be edited or introduced without an owner.
    A completed subset of authorized versions is a valid candidate.
    """
    import hashlib
    import tempfile
    from ..identity import commit_sha
    from ..spec import read_spec, load_recipe, validate_repair_declaration

    base, head = commit_sha(base), commit_sha(head)
    if (not authorized or any(type(allow_new) is not bool for allow_new in authorized.values())
            or any(version_name(v) != v for v in authorized)):
        raise ValueError("Missing authorized version set")
    # Bound the number of commits, reject empty histories and merge commits.
    commits = git_bytes(root, "rev-list", "--reverse", f"--max-count={len(authorized)+1}",
                   f"{base}..{head}").decode().splitlines()
    if not commits or len(commits) > len(authorized):
        raise ValueError("Expected at most one final commit per authorized version")
    parent = base
    used = set()
    result = []
    with tempfile.TemporaryDirectory(prefix="ffbuild-series-") as temp:
        scratch = Path(temp)
        before = scratch/"base"
        _tree(root, base, before)
        for index, commit in enumerate(commits):
            commit = commit_sha(commit)
            parents = git_bytes(root,"rev-list","--parents","-n","1",commit).decode().split()
            if parents != [commit,parent]:
                raise ValueError("Candidate history must be linear and descend from the exact base")
            changed = _delta(root,parent,commit)
            _regular_git_modes(root,parent,commit)
            paths = {path for _,path in changed}
            candidates = [v for v in authorized if f"ffmpeg/{v}.yaml" in paths]
            if len(candidates) != 1:
                raise ValueError("Each commit must change exactly one authorized version YAML")
            target = candidates[0]
            if target in used:
                raise ValueError(f"Duplicate version commit: {target}")
            after = scratch/str(index)
            _tree(root,commit,after)
            validated = _rules({target:authorized[target]},changed,before,after)
            document = load_recipe(after/"ffmpeg"/f"{target}.yaml")
            validate_repair_declaration(document)
            check_source_patches(after,validated)
            source = (read_spec(target,directory=before/"ffmpeg")[0].get("source") or {}
                      if (before/"ffmpeg"/f"{target}.yaml").is_file() else {})
            is_new = target != "master" and (authorized[target] or not (source.get("ref") and source.get("sha512")))
            message = git_bytes(root,"show","-s","--format=%B",commit).decode("utf-8").rstrip()
            subject = message.splitlines()[0] if message else ""
            prefix = f"feat(ffmpeg): add {target}" if is_new else f"fix({target}): "
            if (len(subject) > 120 or len(message.encode("utf-8")) > 16384
                    or not subject.startswith(prefix)
                    or (not is_new and not subject[len(prefix):].strip())
                    or (is_new and subject != prefix and not subject[len(prefix):].startswith(" "))
                    or any(ord(c)<32 and c not in "\n\t" for c in message)):
                raise ValueError(f"Invalid final commit message for {target}")
            if not is_new:
                from ..messages import repair_title
                repair_title(target, subject)
            patch = source_delta(root,parent,commit)
            result.append({"target":target,"commit":commit,"parent":parent,
                           "tree":commit_sha(git_bytes(root,"rev-parse",f"{commit}^{{tree}}").decode().strip()),
                           "delta_sha256":hashlib.sha256(patch).hexdigest(),
                           "paths":sorted(validated),"subject":subject})
            used.add(target)
            parent, before = commit, after
    if parent != head:
        raise ValueError("Candidate series does not end at the bound head")
    return result

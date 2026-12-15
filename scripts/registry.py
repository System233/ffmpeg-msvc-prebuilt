"""Generate the vcpkg Git registry from published shared SDKs."""
import argparse
import json
import re
import subprocess
from pathlib import Path

ARCHITECTURES = ("x86", "x64", "arm", "arm64")
LICENSES = ("lgpl", "gpl")
TEMPLATE = Path(__file__).parent / "cmake/prebuilt-portfile.cmake"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def dump(value):
    return json.dumps(value, indent=2) + "\n"


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def version_key(version):
    return tuple(map(int, version.split(".")))


def release_key(release):
    revision = re.search(r"R(\d+)$", release["tag"])
    return release["date"], int(revision[1]) if revision else 1


def eligible(data):
    for version in sorted(read(data / "index.json")["releases"], key=version_key):
        shard = read(data / "releases" / f"{version}.json")
        for release in sorted(shard["releases"], key=release_key):
            variants = release["variants"]
            if all(
                (variant := variants.get(f"{arch}-windows-shared-{license}", {})).get("format") == 1
                and not variant.get("note") and "binary" in variant and "debug" in variant
                for arch in ARCHITECTURES for license in LICENSES
            ):
                yield version, release


def port_files(version, revision, release, template):
    manifest = {
        "name": "ffmpeg", "version": version, "port-version": revision,
        "description": "Prebuilt FFmpeg SDK for MSVC (LGPL by default; GPL with gpl feature)",
        "homepage": "https://ffmpeg.org",
        # Both release profiles use --enable-version3; the selected archive
        # contains the precise copyright and dependency SBOM.
        "license": "LGPL-3.0-or-later OR GPL-3.0-or-later",
        "supports": "windows & !uwp & !static & (x86 | x64 | arm | arm64)",
        "features": {
            "gpl": {"description": "Use the GPL build"},
            "debug": {"description": "Install native Debug libraries and PDBs"},
            **{module: {"description": f"Included {module} component"}
               for module in ("avcodec", "avformat", "avfilter", "avdevice",
                              "swresample", "swscale", "ffmpeg", "ffprobe", "ffplay")},
            "version3": {"description": "Included GNU license version 3 support"},
        },
    }
    lines = [f"# Release: {release['tag']}"]
    for arch in ARCHITECTURES:
        for license in LICENSES:
            variant = release["variants"][f"{arch}-windows-shared-{license}"]
            for kind in ("binary", "debug"):
                asset = variant[kind]
                for field in ("url", "file", "sha256"):
                    value = asset[field]
                    if any(c in value for c in ('"', "\n", "\r", ";", "$", "\\")):
                        raise ValueError(f"Invalid asset {field}: {value}")
                    lines.append(f'set({arch}_{license}_{kind}_{field} "{value}")')
    return {"vcpkg.json": dump(manifest), "portfile.cmake": template,
            "assets.cmake": "\n".join(lines) + "\n"}


def sync(data, registry):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(registry), *args], text=True).strip()

    def tree_files(tree):
        return {name: git("show", f"{tree}:{name}") + "\n"
                for name in ("vcpkg.json", "portfile.cmake", "assets.cmake")}

    def install(files):
        for name, content in files.items():
            write(registry / "ports/ffmpeg" / name, content)

    if git("status", "--porcelain"):
        raise ValueError("Registry checkout must be clean")
    database = registry / "versions/f-/ffmpeg.json"
    mapping = registry / "releases.json"
    versions = read(database)["versions"] if database.exists() else []
    catalog = read(mapping) if mapping.exists() else {"releases": {}}
    tags = catalog["releases"]
    template = TEMPLATE.read_text(encoding="utf-8")
    records = list(eligible(data))
    if not records:
        raise ValueError("No eligible shared SDK releases")
    changed = False
    for version, release in records:
        tag = release["tag"]
        old = tags.get(tag)
        if old is not None:
            previous = next(row for row in versions
                            if (row["version"], row["port-version"]) ==
                            (old["version"], old["port-version"]))
            files = port_files(version, old["port-version"], release, template)
            if tree_files(previous["git-tree"]) == files:
                continue
        revision = max((row["port-version"] for row in versions
                        if row["version"] == version), default=-1) + 1
        install(port_files(version, revision, release, template))
        git("add", "ports/ffmpeg")
        tree = git("write-tree", "--prefix=ports/ffmpeg/")
        # Commit each port tree so old versions remain reachable after restoring
        # the current baseline port. The branch is pushed only after sync.
        git("commit", "-m", f"ffmpeg {version}#{revision} ({tag})")
        versions.insert(0, {"version": version, "port-version": revision, "git-tree": tree})
        tags[tag] = {"version": version, "port-version": revision}
        changed = True
    if not changed:
        return False
    # Records are ordered by upstream version and then release date/revision.
    version, latest = records[-1]
    selected = tags[latest["tag"]]
    row = next(row for row in versions
               if (row["version"], row["port-version"]) ==
               (version, selected["port-version"]))
    install(tree_files(row["git-tree"]))
    write(database, dump({"versions": versions}))
    write(registry / "versions/baseline.json", dump({"default": {
        "ffmpeg": {"baseline": version, "port-version": selected["port-version"]}
    }}))
    git("add", "ports", "versions")
    git("commit", "-m", "Update registry versions")
    # A fixed initial baseline works with the moving reference. Store it in a
    # later commit rather than attempting a self-referential commit hash.
    if "baseline" not in catalog:
        catalog["baseline"] = git("rev-parse", "HEAD")
    write(mapping, dump(catalog))
    git("add", "releases.json")
    git("commit", "-m", "Update release integration index")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--registry", type=Path, default=Path("registry"))
    args = parser.parse_args()
    sync(args.data, args.registry)

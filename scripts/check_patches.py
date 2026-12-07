"""Verify the ordered FFmpeg patches without building dependencies or FFmpeg."""
import argparse
import hashlib
import json
import os
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from generate import generate, recipe, versions
from plan import automatic_master_pin


def source_entry(version):
    source = recipe(version)["source"]
    pin = automatic_master_pin() if version == "master" else None
    return {"version": version, "pin": pin, "source": {
        "repository": source["repo"],
        "ref": pin["ref"] if pin else source["ref"].replace("${VERSION}", version),
        "sha512": pin["sha512"] if pin else source["sha512"],
    }}


def check(entry, failures):
    version, source, pin = entry["version"], entry["source"], entry["pin"]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        port = generate(version, root, pin)
        archive = root / "source.tar.gz"
        url = f"https://github.com/{source['repository']}/archive/{source['ref']}.tar.gz"
        with urllib.request.urlopen(url, timeout=120) as response, archive.open("wb") as stream:
            while block := response.read(1024 * 1024):
                stream.write(block)
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha512").hexdigest() != source["sha512"]:
                raise ValueError(f"{version}: upstream source checksum mismatch")
        with tarfile.open(archive) as stream:
            stream.extractall(root / "source", filter="data")
        source_dir, = (root / "source").iterdir()
        logs = []
        for patch in sorted((port / "patches").iterdir()):
            result = subprocess.run(
                ["git", "-c", "core.longpaths=true", "-c", "core.autocrlf=false",
                 "-c", "core.filemode=true", "--work-tree=.", "--git-dir=.git",
                 "apply", str(patch), "--ignore-whitespace", "--whitespace=nowarn", "--verbose"],
                cwd=source_dir, env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
            logs.append(f"Applying {patch.name}\n{result.stdout}")
            if result.returncode:
                folder = failures / version
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "source.json").write_text(json.dumps(source), encoding="utf-8")
                if pin:
                    (folder / "pin.json").write_text(json.dumps(pin), encoding="utf-8")
                (folder / "failure.json").write_text(json.dumps({
                    "version": version, "patch": patch.name}), encoding="utf-8")
                (folder / "patch.log").write_text("\n".join(logs), encoding="utf-8")
                print(f"{version}: {patch.name} failed\n{result.stdout}", flush=True)
                return False
        print(f"{version}: {len(logs)} patches applied", flush=True)
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("versions", nargs="*")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--failures", type=Path, required=True)
    args = parser.parse_args()
    if bool(args.versions) == bool(args.plan):
        parser.error("Specify versions or --plan")
    names = [*versions(), "master"] if args.versions == ["all"] else args.versions
    if not set(names) <= set(versions()) | {"master"}:
        parser.error("Unknown source-backed version")
    entries = json.loads(args.plan.read_text(encoding="utf-8")) if args.plan else (
        source_entry(name) for name in names)
    passed, failed = [], False
    for entry in entries:
        if (args.plan and not entry["jobs"]) or check(entry, args.failures):
            passed.append(entry)
        else:
            failed = True
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            if args.plan:
                stream.write("matrix=" + json.dumps(passed, separators=(",", ":")) + "\n")
            stream.write(f"patch_failure={str(failed).lower()}\n")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())

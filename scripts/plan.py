"""Select the versions and native targets that still need a build."""
import argparse
import hashlib
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from datetime import datetime, timezone

from generate import ROOT, generate, number, recipe, versions

LTS = {"4.4", "5.1", "7.1", "9.1"}


def settings(root=None):
    root = root or ROOT
    values = dict(line.split("=", 1) for line in (root / ".github/ci.env").read_text().splitlines()
                  if line and not line.startswith("#"))
    return {key: os.environ.get(key, value) for key, value in values.items()}


def maintained(names):
    latest = {}
    for name in sorted(names, key=number):
        family = ".".join(name.split(".")[:2])
        latest[name.split(".")[0]] = name
        if family in LTS:
            latest[family] = name
    return sorted(set(latest.values()), key=number)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def port_hash(port):
    files = []
    for file in sorted(port.rglob("*")):
        if file.is_file():
            data = file.read_bytes()
            try:
                data.decode("utf-8")
                if b"\0" not in data:
                    data = data.replace(b"\r\n", b"\n")
            except UnicodeDecodeError:
                pass
            files.append((file.relative_to(port).as_posix(), hashlib.sha256(data).hexdigest()))
    return digest(sorted(files))


def targets(version, port, arch="", license_mode="", *, root=None):
    root = root or ROOT
    config = settings(root)
    resolver = {"tag": config["VCPKG_TAG"],
                "registry": json.loads((root / "vcpkg-configuration.json").read_text())}
    fingerprint = port_hash(port)
    rows = []
    for triplet, mode, linkage in itertools.product(config["TRIPLETS"].split(),
                                                    config["LICENSES"].split(), config["LINKAGES"].split()):
        if (arch and arch != triplet) or (license_mode and license_mode != mode):
            continue
        features = ["all-" + mode] + (["static"] if linkage == "static" else [])
        slot = f"{triplet}-{linkage}-{mode}"
        identity = digest({"port": fingerprint, "resolver": resolver, "features": features,
                           "triplet": {"name": triplet, "content": (root / "triplets" / f"{triplet}.cmake").read_text()}})
        rows.append({"slot": slot, "triplet": triplet, "license": mode, "linkage": linkage,
                     "package": f"ffmpeg[{','.join(features)}]", "recipe_hash": identity})
    if not rows:
        raise ValueError("Empty build matrix")
    return rows


def published(data, version):
    if version == "master":
        paths = sorted((data / "master").glob("*.json"))
    else:
        paths = [data / "releases" / f"{version}.json"]
    releases = [release for path in paths if path.exists()
                for release in json.loads(path.read_text(encoding="utf-8"))["releases"]]
    def order(release):
        suffix = re.search(r"(?:R|-r)(\d+)$", release["tag"])
        return release["date"], int(suffix[1]) if suffix else 1
    return sorted(releases, key=order, reverse=True)


def upstream_master():
    url = "https://github.com/ffmpeg/ffmpeg"
    with tempfile.TemporaryDirectory() as temp:
        subprocess.run(["git", "clone", "--filter=blob:none", "--no-checkout",
                        "--branch", "master", url + ".git", temp], check=True)
        commit = subprocess.check_output(["git", "-C", temp, "rev-parse", "HEAD"], text=True).strip()
        version = subprocess.check_output(["git", "-C", temp, "describe", "--tags", "--abbrev=7"],
                                          text=True).strip().removeprefix("n")
    sha = hashlib.sha512()
    with urllib.request.urlopen(f"{url}/archive/{commit}.tar.gz", timeout=120) as response:
        while block := response.read(1024 * 1024):
            sha.update(block)
    return {"version": version, "ref": commit, "sha512": sha.hexdigest()}


def automatic_master_pin():
    if os.environ.get("GITHUB_EVENT_NAME") == "push" and os.environ.get("GITHUB_REF") == "refs/heads/main":
        from pr import merged_master_pin
        repository, commit = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
        pulls = json.loads(subprocess.check_output(
            ["gh", "api", f"repos/{repository}/commits/{commit}/pulls"], text=True))
        pin = merged_master_pin(pulls, repository, commit)
        if pin:
            print("Using the merged repair's verified Master snapshot", file=sys.stderr)
            return pin
    return upstream_master()


def matching_variant(releases, row, source=None):
    for release in releases:
        variant = release["variants"].get(row["slot"], {})
        if (variant.get("format") == 1
                and variant.get("recipe_hash") == row["recipe_hash"]
                and variant.get("source_pin")
                and (source is None or variant["source_pin"] == source)
                and all(variant.get(kind, {}).get("sha256") and variant[kind].get("url")
                        for kind in (["binary", "debug"] if row["linkage"] == "shared" else ["binary"]))):
            return {key: variant[key] for key in ("format", "date", "recipe_hash", "source_pin", "abi", "binary", "debug")
                    if key in variant}
    return None


def plan(names, data, force=False, validation=False, arch="", license_mode="", *, automatic_master=False, pin_master=upstream_master):
    result = []
    with tempfile.TemporaryDirectory() as temp:
        for name in names:
            port = generate(name, Path(temp))
            rows = targets(name, port, arch, license_mode)
            history = [] if force or validation else published(data, name)
            latest = history[0]["variants"] if history else {}
            if name == "master" and automatic_master and not validation and all(
                    matching_variant(history[:1], row) for row in rows) and set(latest) == {row["slot"] for row in rows}:
                continue
            pin = pin_master() if name == "master" else None
            config = recipe(name)["source"]
            source = {"repository": config["repo"],
                      "ref": pin["ref"] if pin else config["ref"].replace("${VERSION}", name),
                      "sha512": pin["sha512"] if pin else config["sha512"]}
            for row in rows:
                row["reuse"] = matching_variant(history, row, source)
            jobs = [row for row in rows if row["reuse"] is None]
            changed = set(latest) != {row["slot"] for row in rows} or any(
                not matching_variant(history[:1], row, source) for row in rows)
            if changed or validation:
                result.append({"version": name, "source": source, "pin": pin,
                               "jobs": jobs, "targets": rows})
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", nargs="*")
    parser.add_argument("--data", type=Path, default=ROOT / "data")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--validation", action="store_true")
    parser.add_argument("--arch", default="")
    parser.add_argument("--license", default="")
    parser.add_argument("--history", action="store_true")
    parser.add_argument("--automatic", action="store_true", help="Include Master when its recipe changes")
    parser.add_argument("--pin", type=Path, help="Use the recorded Master source for validation")
    args = parser.parse_args()
    names = args.version or (versions() if args.history else maintained(versions()))
    if args.automatic and "master" not in names:
        names.append("master")
    if not set(names) <= set(versions()) | {"master"}:
        parser.error("Unknown source-backed version")
    if args.pin and (not args.validation or "master" not in names):
        parser.error("A recorded Master pin is only used for Master validation")
    pin_master = (lambda: json.loads(args.pin.read_text(encoding="utf-8"))) if args.pin else (
        automatic_master_pin if args.automatic and not args.validation else upstream_master)
    matrix = plan(names, args.data, args.force, args.validation, args.arch, args.license,
                  automatic_master=args.automatic, pin_master=pin_master)
    output = json.dumps(matrix, separators=(",", ":"))
    if os.environ.get("GITHUB_OUTPUT"):
        from dependencies import generate_dependencies, cache_keys
        triplets = sorted({row["triplet"] for entry in matrix for row in entry["jobs"]})
        seeds = []
        if triplets:
            with tempfile.TemporaryDirectory() as temp:
                manifest = generate_dependencies(Path(temp))
                seeds = [{"triplet": triplet, **cache_keys(manifest, triplet)} for triplet in triplets]
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
            file.write("matrix=" + output + "\n")
            file.write("seeds=" + json.dumps(seeds, separators=(",", ":")) + "\n")
            file.write("date=" + datetime.now(timezone.utc).date().isoformat() + "\n")
    else:
        print(output)

"""Prepare declaration-based dependency profiles with normal vcpkg installs."""
from __future__ import annotations
import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

from ffvcpkg import command, environment
from .versions import ROOT
from .builder import patch_arm_sdk
from .targets import configured_triplets


def prepare_profiles(port: Path, triplet: str, features: list[str], *,
                     cache: Path, only_downloads: bool = False, binary: Path | None = None,
                     env: dict | None = None, install_root: Path | None = None) -> None:
    """Each profile gets a separate install root; vcpkg owns native ABI reuse."""
    if triplet not in configured_triplets():
        raise ValueError(f"Unknown Triplet: {triplet}")
    port = port.resolve()
    if triplet == "arm-windows":
        patch_arm_sdk()
    cache.mkdir(parents=True, exist_ok=True)
    env = environment(env)
    env["VCPKG_BINARY_SOURCES"] = f"clear;files,{cache.resolve()},readwrite"
    root = install_root or Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir())) / "ffbuild-seed-roots"
    root.mkdir(parents=True, exist_ok=True)
    for index, feature in enumerate(features, 1):
        with tempfile.TemporaryDirectory(prefix="seed-", dir=root, ignore_cleanup_errors=True) as installed:
            args = ["install", f"ffmpeg-deps[{feature}]", f"--triplet={triplet}",
                    f"--x-install-root={installed}", f"--overlay-ports={port}",
                    f"--overlay-ports={ROOT / 'ports'}", "--no-print-usage"]
            if only_downloads:
                args.append("--only-downloads")
            else:
                args.extend(("--clean-buildtrees-after-build", "--clean-packages-after-build"))
            print(f"Dependency {triplet}: {'download' if only_downloads else 'prepare'} {index}/{len(features)}", flush=True)
            subprocess.run(command(args, binary=binary, env=env), cwd=ROOT, env=env, check=True)


def download_inventory(root: Path) -> dict[str, int]:
    if not root.is_dir():
        return {}
    return {p.name: p.stat().st_size for p in root.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".lock"))}


def read_seed_plan(directory: Path) -> dict:
    return json.loads((directory / "seed.json").read_text(encoding="utf-8"))


def cache_settings(plan: dict, triplet: str) -> dict[str,str]:
    seeds = [seed for seed in plan["seeds"] if seed["triplet"] == triplet]
    if len(seeds) != 1:
        raise ValueError("Missing or ambiguous dependency cache for " + triplet)
    seed, = seeds
    result = {"download_key":plan["download_key"],"download_prefix":plan["download_prefix"],
              "seed_key":seed["key"],"seed_prefix":seed["prefix"]}
    import re
    from .deps import cache_prefix
    from .targets import ci_setting
    tag = ci_setting("VCPKG_TAG")
    for kind,expected in (("download",cache_prefix(tag)),("seed",cache_prefix(tag,triplet))):
        key,prefix = result[kind+"_key"],result[kind+"_prefix"]
        if prefix != expected or not isinstance(key,str) or not re.fullmatch(re.escape(expected)+r"[0-9a-f]{16}",key):
            raise ValueError("Invalid planned dependency cache identity")
    return result


def worker_cache(directory: Path, triplet: str) -> dict[str,str]:
    return cache_settings(read_seed_plan(directory),triplet)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("download", "prepare"))
    parser.add_argument("--triplet")
    parser.add_argument("--directory", type=Path, default=Path("build-plan/dependencies"))
    parser.add_argument("--key", default="")
    parser.add_argument("--matched-key", default="")
    args = parser.parse_args()
    downloads = Path(os.environ["VCPKG_DOWNLOADS"])
    before = download_inventory(downloads) if args.action == "download" else {}
    plan = read_seed_plan(args.directory)
    selected = [seed for seed in plan["seeds"] if not args.triplet or args.triplet == seed["triplet"]]
    if not selected:
        raise ValueError("Missing dependency preparation target")
    for seed in selected:
        cache_settings(plan,seed["triplet"])
    for seed in selected:
        prepare_profiles(args.directory / "ffmpeg-deps", seed["triplet"], seed["features"],
                         cache=Path(os.environ["FFBUILD_CACHE_DIR"]), only_downloads=args.action == "download")
    if args.action == "download" and args.key and os.environ.get("GITHUB_OUTPUT"):
        changed = before != download_inventory(downloads)
        from .github import write_outputs
        write_outputs({"save_key":args.key if changed or not args.matched_key else ""})


if __name__ == "__main__":
    main()

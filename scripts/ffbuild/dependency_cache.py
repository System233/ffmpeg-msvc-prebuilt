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
    plan = json.loads((args.directory / "seed.json").read_text(encoding="utf-8"))
    for seed in plan["seeds"]:
        if args.triplet and args.triplet != seed["triplet"]:
            continue
        prepare_profiles(args.directory / "ffmpeg-deps", seed["triplet"], seed["features"],
                         cache=Path(os.environ["FFBUILD_CACHE_DIR"]), only_downloads=args.action == "download")
    if args.action == "download" and args.key and os.environ.get("GITHUB_OUTPUT"):
        changed = before != download_inventory(downloads)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            stream.write("save_key=" + (args.key if changed or not args.matched_key else "") + "\n")


if __name__ == "__main__":
    main()

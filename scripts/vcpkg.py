"""Run native vcpkg with the selected FFmpeg port and an isolated install tree."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

from generate import ROOT, generate, versions
from plan import settings, upstream_master


def executable(config):
    if root := os.environ.get("VCPKG_ROOT"):
        binary = Path(root).resolve() / "vcpkg.exe"
        if not binary.is_file():
            raise FileNotFoundError(f"vcpkg executable not found: {binary}")
        return binary
    if binary := shutil.which("vcpkg"):
        return Path(binary).resolve()

    root = ROOT / "_work" / f"vcpkg-{config['VCPKG_TAG']}"
    if not root.exists():
        subprocess.run(["git", "clone", "--branch", config["VCPKG_TAG"], "--depth", "1",
                        "https://github.com/microsoft/vcpkg.git", str(root)], check=True)
    binary = root / "vcpkg.exe"
    if not binary.is_file():
        subprocess.run(["cmd.exe", "/c", "bootstrap-vcpkg.bat"], cwd=root, check=True)
    return binary


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    usage = "Usage: python scripts/vcpkg.py <ffmpeg-version|master> <vcpkg-command> [arguments...]"
    if argv in (["--help"], ["-h"]):
        print(usage)
        print("Native vcpkg help: python scripts/vcpkg.py <ffmpeg-version|master> help [topic]")
        return 0
    if len(argv) < 2 or argv[0] not in [*versions(), "master"]:
        print(usage, file=sys.stderr)
        return 2
    version, *args = argv
    config = settings()
    binary = executable(config)
    ports = [ROOT / "ports"]
    if args[0] not in ("help", "--help", "version", "--version"):
        ports.insert(0, generate(version, pin=upstream_master() if version == "master" else None))

    env = {**os.environ, "VCPKG_ROOT": str(binary.parent),
           "VCPKG_FORCE_DOWNLOADED_BINARIES": config["VCPKG_FORCE_DOWNLOADED_BINARIES"]}
    for key, paths in (("VCPKG_OVERLAY_PORTS", ports),
                       ("VCPKG_OVERLAY_TRIPLETS", [ROOT / "triplets"])):
        env[key] = os.pathsep.join(filter(None, [*map(str, paths), env.get(key, "")]))

    # Only global options belong here; VCPKG_INSTALL_OPTIONS is for CI installs.
    installed = ROOT / "_work/installed" / version
    return subprocess.run([str(binary), *args, f"--x-install-root={installed}",
                           "--x-abi-tools-use-exact-versions"],
                          env=env).returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode)

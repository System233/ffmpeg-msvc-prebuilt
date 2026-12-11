---
title: Build from source
description: Build FFmpeg with MSVC on Windows using the project's vcpkg build script.
---

# Build from source

Use the project's build script to select an FFmpeg version, target architecture and components, and build the command-line tools and SDK from source.

## Prerequisites

- Windows with Visual Studio or Visual Studio Build Tools, the Desktop development with C++ workload and Windows SDK. ARM/ARM64 builds also require the corresponding MSVC toolsets.
- Git, Python 3.11 or later, and PowerShell.
- Access to source and dependency downloads, plus sufficient disk space.

Run once in PowerShell:

```powershell
git clone https://github.com/System233/ffmpeg-msvc-prebuilt.git
cd ffmpeg-msvc-prebuilt
python -m pip install -r requirements.txt
```

## Build a selected version

```powershell
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-gpl]"
```

Run from the repository root. This command selects GPL shared libraries and uses the native vcpkg default triplet. The script generates the selected port, configures the overlay environment and isolates the installation tree by FFmpeg version. All arguments after the version are forwarded unchanged. If neither `VCPKG_ROOT` nor a vcpkg executable on PATH is available, it downloads and bootstraps the version pinned by project CI.

If you already have vcpkg, set `VCPKG_ROOT` to a compatible installation. vcpkg manages dependencies, compilation and its binary cache.

## Choose a build variant

```powershell
# ARM64
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-gpl]:arm64-windows"

# LGPL shared libraries
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-lgpl]"

# GPL static libraries
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-gpl,static]"

# LGPL static libraries
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-lgpl,static]"
```

Supported triplets: `x64-windows`, `x86-windows`, `arm64-windows`, and `arm-windows`. For ARM32, use the Windows SDK specified by `ARM_WINDOWS_SDK` in `.github/ci.env`.

Use native vcpkg feature names in square brackets. Component availability varies by source version and architecture; see the [feature reference](../reference/).

Native vcpkg options can be passed directly. For example, preview the install plan:

```powershell
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-gpl]" --dry-run
```

The wrapper's `--help` describes its version argument. After a version, `help` is handled by native vcpkg:

```powershell
python scripts/vcpkg.py --help
python scripts/vcpkg.py 8.1.3 help
python scripts/vcpkg.py 8.1.3 help install
```

## Build a Master snapshot

```powershell
python scripts/vcpkg.py master install "ffmpeg[all-gpl]"
```

The script resolves the current upstream commit and generates its port.

## Use the build results

The installation tree is isolated by FFmpeg version. Architecture directories are managed by vcpkg. For an 8.1.3 x64 build, the installation prefix is:

```text
_work/installed/8.1.3/x64-windows/
```

Verify the build:

```powershell
& "_work/installed/8.1.3/x64-windows/tools/ffmpeg/ffmpeg.exe" -version
```

The SDK is installed in directories such as `bin/`, `lib/` and `include/` under the installation prefix. Pass that prefix to CMake via `CMAKE_PREFIX_PATH`; see [application integration](../integration/).

Feature combinations of the same version share an install tree, and Master snapshots share the `master` tree. Follow native vcpkg semantics for changing features, updating recipes or refreshing snapshots. The wrapper supplies `--x-install-root` automatically; do not specify it again.

Local builds do not create GitHub Releases or upload artifacts. For public ZIP packaging and release publication, see the [project build tooling documentation](https://github.com/System233/ffmpeg-msvc-prebuilt/blob/main/docs/build-tools.md).

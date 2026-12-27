# FFmpeg build scripts

The scripts implement project-specific logic. GitHub Actions controls job scheduling, vcpkg resolves dependencies and caches native ABIs, and CMake tests the SDK. No package installation or unified command dispatcher is needed.

## Local build

```powershell
python -m pip install -r requirements.txt
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-gpl]"
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-lgpl,static]"
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-gpl]:arm64-windows"
python scripts/vcpkg.py master install "ffmpeg[all-gpl]"
```

The local wrapper consumes only the FFmpeg version and forwards all remaining arguments to native vcpkg. It generates the selected Port, sets the overlay environment and supplies the global options `--x-abi-tools-use-exact-versions` and `--x-install-root` (under `_work/installed/<version>`). CI's `VCPKG_INSTALL_OPTIONS` is not applied to the wrapper; pass command-specific options directly. It uses `VCPKG_ROOT` or vcpkg on PATH when provided; otherwise it bootstraps the version pinned in CI. Master resolves the current upstream snapshot. Run from the repository root for the project registry configuration. Features, triplets, manifest mode and rebuild behavior follow native vcpkg semantics. Do not supply another `--x-install-root`.

`python scripts/vcpkg.py --help` displays wrapper usage. `python scripts/vcpkg.py 8.1.3 help` displays native vcpkg help. With a version, `help`, `--help` and `version` are forwarded to native vcpkg without generating a Port or resolving Master.

`generate.py` remains available for generating Ports without building. Its Master recipe is symbolic unless supplied with a concrete source pin.

## CI

`plan.py --history` includes all source-backed stable versions. `--force` rebuilds published targets. `--arch` and `--license` select a validation subset. Recipe hashes combine generated Port contents, vcpkg resolver configuration, Feature roots and Triplet contents, not CI or dependency ABIs.

Pushes to main and ordinary pull requests check patches only for versions whose resolved upstream source or ordered patch series changed. Changes to the generator or patch checker validate all source-backed recipes. Use `python scripts/check_patches.py all --failures <directory>` to check all versions explicitly, or `--changed BASE HEAD` to select affected versions with HEAD checked out. Build All is manual; Build Master retains its scheduled and manual triggers. Build Release computes the pending version matrix, then an independent Check Patches step validates each source to be built before shared dependency cache preparation. A failed patch excludes that version while allowing the remaining versions to build; the workflow reports failure and retains the original patch diagnostic. No Plan or recipe hash changes are needed. Build Release calls Build Version for each passing version. Build Version invokes native vcpkg, tests the installed SDK, packages and tests the distribution, and uploads the result. Release publication checks the entire matrix and asset digests before creating a Tag. Only main publishes. Master snapshots are prereleases; Latest follows stable version order.

```powershell
python scripts/dependencies.py
python scripts/dependencies.py --prepare --triplet x64-windows
python -m unittest discover -s tests
```

Dependency profiles are generated from the recipes; vcpkg owns transitive resolution and cache reuse. Download and binary cache prefixes are scoped to the pinned vcpkg version. No cache preparation is needed for an empty pending build matrix.

## Distribution

Binary ZIPs contain the public shared SDK and CLI, or only the CLI for static builds. Debug ZIPs add the shared SDK's debug libraries and symbols. The SDK Tester is built directly by CMake outside the vcpkg toolchain. Native runtime support is checked independently of compilation.

The packaging script checks the installed vcpkg dependency graph and actual FFmpeg license, uses supplemental SPDX declarations from `licenses/`, and includes copyright notices and an SPDX SBOM. Unresolved target licenses block packaging. CI retains the unmodified native SPDX, copyright files, Manifest bytes and installation status in a separate license-audit artifact.

## Maintenance

`versions.py` discovers upstream releases and prepares proposals. `retention.py` selects Master snapshots whose publication-time expiry has passed; without `--apply` it only reports them. `release.py --recover TAG` recovers the index from a verified published release annotation.

Automatic repair collects eligible patch failures and failed native builds, runs Pi on an isolated Windows runner, checks the candidate diff in a scratch Git index, and uses a separate read-only review before PR delivery. The standard PR CI remains the merge gate.

"""Generate a dependency-only Port for warming the shared vcpkg cache."""
import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

from generate import ROOT, OUTPUT, recipe, versions, feature_manifest, dep_name
from plan import digest, settings


def applies(expression, triplet):
    arch = triplet.split("-")[0]
    flags = {arch, "windows"}
    if arch in ("arm", "arm64"):
        flags.add("arm")
    if arch == "arm":
        flags.add("arm32")
    def term(value):
        value = value.strip()
        return value[1:] not in flags if value.startswith("!") else value in flags
    return any(all(term(value) for value in clause.split("&")) for clause in expression.split("|"))


def closure(manifest, triplet, roots):
    pending = [*roots, *manifest.get("default-features", [])]
    selected, packages = set(), set()

    def add(entry):
        dep = {"name": entry} if isinstance(entry, str) else entry
        if dep.get("platform") and not dep.get("host") and not applies(dep["platform"], triplet):
            return
        if dep_name(dep) == "ffmpeg":
            pending.extend(dep.get("features", []))
        else:
            packages.add(json.dumps(dep, sort_keys=True, separators=(",", ":")))

    for entry in manifest["dependencies"]:
        add(entry)
    while pending:
        name = pending.pop()
        if name in selected or name == "core":
            continue
        selected.add(name)
        for entry in manifest["features"][name].get("dependencies", []):
            add(entry)
    return selected, frozenset(packages)


def dependencies(manifest, triplet, roots):
    return closure(manifest, triplet, roots)[1]


def profiles():
    manifests = [feature_manifest(recipe(name), name) for name in [*versions(), "master"]]
    result = {}
    for triplet in settings()["TRIPLETS"].split():
        sets = {dependencies(manifest, triplet, ["all-" + mode])
                for manifest in manifests for mode in settings()["LICENSES"].split()}
        result[triplet] = sorted((p for p in sets if not any(p < other for other in sets)),
                                 key=lambda p: sorted(p))
    return result


def generate_dependencies(output=OUTPUT):
    features = {}
    for triplet, variants in profiles().items():
        for index, entries in enumerate(variants, 1):
            features[f"{triplet}-{index}"] = {
                "description": f"Dependencies for {triplet}, profile {index}",
                "dependencies": [json.loads(entry) for entry in sorted(entries)],
            }
    manifest = {"name": "ffmpeg-deps", "version": "1.0.0",
                "description": "FFmpeg dependency-only Port", "features": features}
    port = output / "ffmpeg-deps"
    port.mkdir(parents=True, exist_ok=True)
    (port / "vcpkg.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (port / "portfile.cmake").write_text(
        'file(INSTALL "${CMAKE_CURRENT_LIST_DIR}/copyright" DESTINATION "${CURRENT_PACKAGES_DIR}/share/${PORT}")\n',
        encoding="utf-8")
    (port / "copyright").write_text("Dependency-only Port; no upstream code.\n", encoding="utf-8")
    return manifest


def cache_keys(manifest, triplet):
    tag = settings()["VCPKG_TAG"]
    download = f"ffbuild-downloads-{tag}-"
    binary = f"ffbuild-seed-{tag}-{triplet}-"
    declarations = {key: info["dependencies"] for key, info in manifest["features"].items()}
    selected = {key: value for key, value in declarations.items() if key.startswith(triplet + "-")}
    return {"download_key": download + digest(declarations)[:12], "download_prefix": download,
            "binary_key": binary + digest(selected)[:12], "binary_prefix": binary,
            "profiles": list(selected)}


def prepare(port, triplet, only_downloads=False):
    vcpkg = Path(os.environ["VCPKG_ROOT"]) / "vcpkg.exe"
    manifest = json.loads((port / "vcpkg.json").read_text(encoding="utf-8"))
    for feature in cache_keys(manifest, triplet)["profiles"]:
        with tempfile.TemporaryDirectory(prefix="ffmpeg-deps-", dir=os.environ.get("RUNNER_TEMP"),
                                         ignore_cleanup_errors=True) as installed:
            args = [str(vcpkg), "install", f"ffmpeg-deps[{feature}]", f"--triplet={triplet}",
                    f"--x-install-root={installed}", f"--overlay-ports={port}",
                    "--overlay-ports=ports", "--overlay-triplets=triplets",
                    *settings()["VCPKG_INSTALL_OPTIONS"].split()]
            args.extend(["--only-downloads"] if only_downloads else
                        ["--clean-buildtrees-after-build", "--clean-packages-after-build"])
            subprocess.run(args, check=True)


def submit(manifest):
    env = {**os.environ, "VCPKG_FEATURE_FLAGS": "dependencygraph",
           "VCPKG_OVERLAY_PORTS": str(ROOT / "ports"),
           "VCPKG_OVERLAY_TRIPLETS": str(ROOT / "triplets")}
    env.pop("GITHUB_SERVER_URL", None)
    vcpkg = Path(env["VCPKG_ROOT"]) / "vcpkg.exe"
    for triplet in settings()["TRIPLETS"].split():
        for feature in cache_keys(manifest, triplet)["profiles"]:
            with tempfile.TemporaryDirectory(prefix="ffmpeg-dependencies-") as temp:
                project = Path(temp)
                (project / "vcpkg.json").write_text(json.dumps({
                    "dependencies": manifest["features"][feature]["dependencies"]}), encoding="utf-8")
                env["GITHUB_WORKFLOW"] = f"Dependency Submission ({feature})"
                subprocess.run([str(vcpkg), "install", f"--triplet={triplet}", "--dry-run",
                                f"--x-manifest-root={project}", f"--x-install-root={project / 'installed'}",
                                *settings()["VCPKG_INSTALL_OPTIONS"].split()], cwd=project, env=env, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--triplet")
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--submit", action="store_true")
    parser.add_argument("--only-downloads", action="store_true")
    args = parser.parse_args()
    manifest = generate_dependencies(args.output)
    if args.submit:
        submit(manifest)
    elif args.prepare:
        for triplet in [args.triplet] if args.triplet else settings()["TRIPLETS"].split():
            prepare(args.output / "ffmpeg-deps", triplet, args.only_downloads)
    else:
        print(json.dumps(cache_keys(manifest, args.triplet) if args.triplet else manifest, indent=2))

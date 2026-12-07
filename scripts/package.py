"""Package the native FFmpeg build and test the distributed SDK."""
import argparse
import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import urllib.request
import zipfile
from datetime import date
from pathlib import Path

from dependencies import closure
from license import collect, checksums, sha
from sdk import CORE, PLATFORMS, check_machine, coff_archive_machines, run_binary, sdk_test, verify_symbols


def file_hash(path, algorithm="sha256"):
    with path.open("rb") as stream:
        result = hashlib.new(algorithm)
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def asset_names(version, slot, day):
    stem = f"ffmpeg-{version}_{slot}"
    suffix = date.fromisoformat(day).strftime("%y%m%d")
    return {"binary": f"{stem}-{suffix}.zip",
            **({"debug": f"{stem}-debug-{suffix}.zip"} if "-shared-" in slot else {})}


def payload(package, linkage, kind):
    files = {}
    if kind == "binary":
        for name in ("ffmpeg.exe", "ffprobe.exe", "ffplay.exe"):
            source = next((package / folder / name for folder in ("tools/ffmpeg", "bin")
                           if (package / folder / name).is_file()), None)
            if source is None:
                raise ValueError(f"Missing requested application: {name}")
            files[name if linkage == "static" else f"bin/{name}"] = source
        if linkage == "static":
            return files
        folders = ("bin", "lib", "include", "share/ffmpeg")
    else:
        folders = ("bin", "debug/bin", "debug/lib")
        for path in (package / "tools/ffmpeg").glob("*.pdb"):
            if path.with_suffix(".exe").is_file():
                files["bin/" + path.name] = path
    for folder in folders:
        for path in sorted((package / folder).rglob("*")):
            if not path.is_file():
                continue
            member, ext = path.relative_to(package).as_posix(), path.suffix.lower()
            if member in {"share/ffmpeg/copyright", "share/ffmpeg/sbom.spdx.json",
                          "share/ffmpeg/vcpkg.spdx.json", "share/ffmpeg/vcpkg_abi_info.txt"}:
                continue
            if kind == "binary" and ext == ".pdb":
                continue
            if kind == "debug" and ext not in {
                "bin": (".pdb",), "debug/bin": (".dll", ".pdb", ".exe"),
                "debug/lib": (".lib", ".def", ".pc")}[folder]:
                continue
            if path.name.lower() in {"opengl32.lib", "glu32.lib", "opengl32.dll", "glu32.dll"} or member.lower().startswith("include/gl/"):
                raise ValueError(f"External Windows SDK file in archive: {member}")
            files[member] = path
    return files


def archive(path, files, notice, sbom, ffmpeg_notice):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for member, source in sorted(files.items()):
            out.write(source, member)
        out.writestr("LICENSE.txt", ffmpeg_notice)
        out.writestr("share/ffmpeg/copyright", notice)
        out.writestr("share/ffmpeg/sbom.spdx.json", sbom)
    return {"file": path.name, "size": path.stat().st_size, "sha256": file_hash(path)}


def source_notices(source, downloads, destination):
    # Binary cache hits need not leave a source tree. Read the exact source archive.
    name = source["repository"].replace("/", "-") + "-" + source["ref"] + ".tar.gz"
    archive_path = next((path for path in downloads.iterdir() if path.name.lower() == name.lower()),
                        downloads / name) if downloads.is_dir() else downloads / name
    if not archive_path.is_file():
        archive_path = destination / "source.tar.gz"
        with urllib.request.urlopen(f"https://github.com/{source['repository']}/archive/{source['ref']}.tar.gz", timeout=120) as response:
            with archive_path.open("wb") as stream:
                shutil.copyfileobj(response, stream)
    if file_hash(archive_path, "sha512") != source["sha512"]:
        raise ValueError("Upstream archive SHA512 mismatch")
    with tarfile.open(archive_path) as tar:
        for member in tar.getmembers():
            parts = member.name.split("/")
            if len(parts) == 2 and parts[1].startswith("COPYING.") and member.isfile():
                (destination / parts[1]).write_bytes(tar.extractfile(member).read())


def expected_features(manifest, row):
    roots = row["package"].split("[")[1].rstrip("]").split(",")
    return closure(manifest, row["triplet"], roots)[0]


def package_build(version, row, source, generated, vcpkg, output, day, pin=None, evidence=None):
    triplet, linkage = row["triplet"], row["linkage"]
    installed, prefix = vcpkg / "installed", vcpkg / "installed" / triplet
    package = vcpkg / "packages" / f"ffmpeg_{triplet}"
    actual_linkage = "dynamic" if linkage == "shared" else "static"
    if f"LibraryLinkage: {actual_linkage}" not in (package / "BUILD_INFO").read_text(encoding="utf-8").splitlines():
        raise ValueError("Native package linkage differs from requested target")
    native = json.loads((prefix / "share/ffmpeg/vcpkg.spdx.json").read_text(encoding="utf-8"))
    for name in ("vcpkg.json", "portfile.cmake"):
        if sha((generated / name).read_bytes()) not in checksums(native, "./" + name):
            raise ValueError(f"Installed Port does not match generated {name}")
    expected = expected_features(json.loads((generated / "vcpkg.json").read_text(encoding="utf-8")), row)
    modules = CORE | (expected & {"postproc", "avresample"})
    pkgconf = installed / "x64-windows/tools/pkgconf/pkgconf.exe"
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ffmpeg-package-", dir=os.environ.get("RUNNER_TEMP"), ignore_cleanup_errors=True) as temp:
        root = Path(temp)
        source_notices(source, Path(os.environ.get("VCPKG_DOWNLOADS", vcpkg / "downloads")), root)
        if evidence is not None:
            evidence.mkdir(parents=True, exist_ok=True)
        notice, sbom, status = collect(installed, generated, triplet, row["license"], linkage, root, evidence)
        if evidence is not None:
            (evidence / "source.json").write_text(json.dumps(source, indent=2), encoding="utf-8")
            (evidence / "target.json").write_text(json.dumps(row, indent=2), encoding="utf-8")
            (evidence / "copyright").write_bytes(notice)
            (evidence / "sbom.spdx.json").write_bytes(sbom)
        if status["features"] - {"core"} != expected or status["version"] != (pin["version"] if pin else version):
            raise ValueError("Installed FFmpeg features or version differ from requested build")
        if linkage == "static":
            sdk_test(prefix, triplet, linkage, pkgconf, modules=modules)
        assets = {}
        names = asset_names(version, row["slot"], day)
        payloads = {kind: payload(package, linkage, kind) for kind in names}
        if linkage == "shared":
            verify_symbols(payloads["binary"], payloads["debug"])
        for kind, name in names.items():
            files = payloads[kind]
            for member, path in files.items():
                if path.suffix.lower() in (".dll", ".exe"):
                    check_machine(path, triplet)
                if path.suffix.lower() == ".lib" and coff_archive_machines(path) != {PLATFORMS[triplet][1]}:
                    raise ValueError(f"Wrong library architecture: {member}")
            assets[kind] = archive(output / name, files, notice, sbom,
                                   (prefix / "share/ffmpeg/copyright").read_bytes())
        extracted = root / "public SDK"
        with zipfile.ZipFile(output / assets["binary"]["file"]) as zip_file:
            zip_file.extractall(extracted)
        bin_dir = extracted / "bin" if linkage == "shared" else extracted
        for name in ("ffmpeg.exe", "ffplay.exe", "ffprobe.exe"):
            run_binary(bin_dir / name, triplet, bin_dir, "-version")
        if linkage == "shared":
            sdk_test(extracted, triplet, linkage, pkgconf, native=False,
                     modes=("CONFIG", "MODULE", "LEGACY", "PKGCONFIG"), modules=modules, full_only=True)
            with zipfile.ZipFile(output / assets["debug"]["file"]) as zip_file:
                for member in zip_file.infolist():
                    if not member.filename.endswith(".pdb"):
                        zip_file.extract(member, extracted)
            sdk_test(extracted, triplet, linkage, pkgconf, native=False, modules=modules)
            shutil.rmtree(extracted / "debug")
            sdk_test(extracted, triplet, linkage, pkgconf, native=False, configs=("Debug",),
                     modes=("CONFIG", "LEGACY"), modules=modules, full_only=True)
    record = {"format": 1, "date": day, "recipe_hash": row["recipe_hash"], "source_pin": source, **assets}
    if status["abi"]:
        record["abi"] = status["abi"]
    (output / "variant.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    return record


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--pin", type=Path)
    parser.add_argument("--port", required=True, type=Path)
    parser.add_argument("--vcpkg", type=Path, default=Path(os.environ.get("VCPKG_ROOT", ".")))
    parser.add_argument("--output", type=Path, default=Path("Release"))
    parser.add_argument("--evidence", type=Path, default=Path("audit"))
    parser.add_argument("--date", default=date.today().isoformat())
    args = parser.parse_args()
    load = lambda path: json.loads(path.read_text(encoding="utf-8"))
    package_build(args.version, load(args.target), load(args.source), args.port, args.vcpkg,
                  args.output, args.date, load(args.pin) if args.pin else None, args.evidence)

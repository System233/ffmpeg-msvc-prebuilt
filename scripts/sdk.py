"""Compile and run the existing CMake consumer against a real SDK."""
import argparse
import os
import ctypes
import struct
import subprocess
import tempfile
from pathlib import Path

from generate import ROOT
from plan import settings

PLATFORMS = {"x86-windows": ("Win32", 0x14c), "x64-windows": ("x64", 0x8664),
             "arm-windows": ("ARM", 0x1c4), "arm64-windows": ("ARM64", 0xaa64)}
CORE = {"avutil", "avcodec", "avformat", "avdevice", "avfilter", "swresample", "swscale"}
MODES = ("CONFIG", "MODULE", "LEGACY", "PKGCONFIG", "COMPONENT")


def check_machine(path, triplet):
    with path.open("rb") as file:
        if file.read(2) != b"MZ":
            raise ValueError(f"Not a Windows executable: {path}")
        file.seek(60)
        file.seek(struct.unpack("<I", file.read(4))[0])
        if file.read(4) != b"PE\0\0" or struct.unpack("<H", file.read(2))[0] != PLATFORMS[triplet][1]:
            raise ValueError(f"Wrong target architecture: {path}")


def coff_archive_machines(path):
    machines = set()
    with path.open("rb") as stream:
        if stream.read(8) != b"!<arch>\n":
            raise ValueError(f"Invalid COFF archive: {path}")
        while header := stream.read(60):
            if len(header) != 60 or header[-2:] != b"`\n":
                raise ValueError(f"Invalid COFF member: {path}")
            name, size = header[:16].strip(), int(header[48:58])
            start = stream.tell()
            if name not in (b"/", b"//", b"/SYM64/"):
                if name.startswith(b"#1/"):
                    stream.seek(int(name[3:]), 1)
                head = stream.read(8)
                machines.add(struct.unpack_from("<H", head, 6 if head[:4] == b"\0\0\xff\xff" else 0)[0])
            stream.seek(start + size + size % 2)
    if not machines:
        raise ValueError(f"Empty COFF library: {path}")
    return machines


def symbol_identity(path):
    """Return the CodeView GUID and Age from PE or MSF 7.0 debug metadata."""
    with path.open("rb") as f:
        def read(offset, size):
            f.seek(offset)
            value = f.read(size)
            if len(value) != size:
                raise ValueError(f"Truncated symbol metadata: {path}")
            return value

        def u32(offset):
            return struct.unpack("<I", read(offset, 4))[0]

        if path.suffix.lower() == ".pdb":
            if read(0, 32) != b"Microsoft C/C++ MSF 7.00\r\n\x1aDS\0\0\0":
                raise ValueError(f"Unsupported PDB: {path}")
            block, _, count, size, _, map_block = struct.unpack("<6I", read(32, 24))
            if block not in (512, 1024, 2048, 4096, 8192, 16384, 32768):
                raise ValueError(f"Invalid PDB page size: {path}")
            pages = (size + block - 1) // block
            if pages * 4 > block or map_block >= count or count * block > path.stat().st_size:
                raise ValueError(f"Invalid PDB directory: {path}")
            def page(n):
                if n >= count:
                    raise ValueError(f"Invalid PDB page: {path}")
                return read(n * block, block)
            mapping = page(map_block)
            directory = b"".join(page(n) for n in struct.unpack_from(f"<{pages}I", mapping))[:size]
            streams = struct.unpack_from("<I", directory)[0]
            if streams < 2:
                raise ValueError(f"Missing PDB information stream: {path}")
            first, info_size = struct.unpack_from("<II", directory, 4)
            if info_size < 28 or info_size == 0xffffffff:
                raise ValueError(f"Invalid PDB information stream: {path}")
            pos = 4 + 4 * streams + (0 if first == 0xffffffff else 4 * ((first + block - 1) // block))
            info = page(struct.unpack_from("<I", directory, pos)[0])
            return info[12:28], struct.unpack_from("<I", info, 8)[0]

        if read(0, 2) != b"MZ":
            raise ValueError(f"Invalid PE: {path}")
        pe = u32(60)
        if read(pe, 4) != b"PE\0\0":
            raise ValueError(f"Invalid PE signature: {path}")
        count = struct.unpack("<H", read(pe + 6, 2))[0]
        size = struct.unpack("<H", read(pe + 20, 2))[0]
        opt = pe + 24
        magic = struct.unpack("<H", read(opt, 2))[0]
        directory = opt + {0x10b: 96, 0x20b: 112}[magic]
        if directory + 56 > opt + size or u32(directory - 4) < 7:
            raise ValueError(f"Missing PE debug directory: {path}")
        rva, length = struct.unpack("<II", read(directory + 48, 8))
        for i in range(count):
            _, addr, raw_size, raw = struct.unpack("<4I", read(opt + size + 40 * i + 8, 16))
            if addr <= rva and rva - addr + length <= raw_size:
                identities = set()
                for pos in range(raw + rva - addr, raw + rva - addr + length, 28):
                    kind, amount, _, offset = struct.unpack("<4I", read(pos + 12, 16))
                    if kind == 2 and amount >= 24 and read(offset, 4) == b"RSDS":
                        identities.add((read(offset + 4, 16), u32(offset + 20)))
                if len(identities) == 1:
                    return identities.pop()
                break
        raise ValueError(f"Missing or ambiguous CodeView identity: {path}")


def verify_symbols(binary, debug):
    # Match each symbol to an actual PE in its own directory.
    images = {name: path for name, path in {**binary, **debug}.items()
              if path.suffix.lower() in (".dll", ".exe")}
    symbols = {name: path for name, path in debug.items() if path.suffix.lower() == ".pdb"}
    matched = set()
    for name, path in symbols.items():
        key = Path(name)
        identity = symbol_identity(path)
        candidates = [n for n, pe in images.items() if Path(n).parent == key.parent
                      and (pe.suffix.lower() == ".dll" or Path(n).stem.lower() == key.stem.lower())
                      and symbol_identity(pe) == identity]
        if len(candidates) != 1 or candidates[0] in matched:
            raise ValueError(f"Unmatched or duplicate PDB: {name}")
        matched.add(candidates[0])
    missing = {name for name, path in images.items() if path.suffix.lower() == ".dll"} - matched
    if missing:
        raise ValueError(f"Missing DLL debug symbols: {sorted(missing)}")


def runtime_supported(triplet):
    if os.name != "nt":
        return False
    info = ctypes.create_string_buffer(64)
    ctypes.windll.kernel32.GetNativeSystemInfo(ctypes.byref(info))
    arch = struct.unpack_from("<H", info.raw)[0]
    return arch in {"x86-windows": (0, 9), "x64-windows": (9,), "arm64-windows": (12,), "arm-windows": ()}[triplet]


def run_binary(path, triplet, bin_dir, *args):
    check_machine(path, triplet)
    if runtime_supported(triplet):
        windows = Path(os.environ["SystemRoot"])
        env = {**os.environ, "PATH": os.pathsep.join(map(str, (bin_dir, windows / "System32", windows)))}
        subprocess.run([str(path), *args], cwd=path.parent, env=env, stdin=subprocess.DEVNULL, timeout=60, check=True)
    else:
        print(f"Runtime not supported for {triplet}; PE machine checked: {path.name}", flush=True)


def sdk_test(prefix, triplet, linkage, pkgconf, native=True, configs=("Release", "Debug"), modes=MODES, modules=None, full_only=False):
    prefix, pkgconf = prefix.resolve(), pkgconf.resolve()
    if triplet in ("x86-windows", "x64-windows") and not runtime_supported(triplet):
        raise RuntimeError(f"Native execution required for {triplet}")
    platform = PLATFORMS[triplet][0]
    if triplet == "arm-windows":
        platform += ",version=" + settings()["ARM_WINDOWS_SDK"]
    inventory = {p.stem.removeprefix("lib") for p in (prefix / "lib/pkgconfig").glob("lib*.pc")}
    found = inventory & (CORE | {"postproc", "avresample"})
    modules = set(modules) if modules is not None else found
    if not CORE <= modules or found != modules:
        raise ValueError(f"Unexpected SDK module inventory: {found}, expected {modules}")
    for cfg in configs:
        selected = prefix / "debug" if cfg == "Debug" and (prefix / "debug").is_dir() else prefix
        for module in modules:
            libs = [p for name in (module + ".lib", module + "d.lib") if (p := selected / "lib" / name).is_file()]
            if len(libs) != 1 or coff_archive_machines(libs[0]) != {PLATFORMS[triplet][1]}:
                raise ValueError(f"Missing or wrong architecture {cfg} library: {module}")
        if linkage == "shared":
            for module in modules:
                dlls = list((selected / "bin").glob(module + "-*.dll"))
                if len(dlls) != 1:
                    raise ValueError(f"Missing or ambiguous {cfg} DLL: {module}")
                check_machine(dlls[0], triplet)
    blocked = {"CMAKE_TOOLCHAIN_FILE", "CMAKE_PREFIX_PATH", "CMAKE_MODULE_PATH", "FFMPEG_DIR", "FFMPEG_ROOT",
               "VCPKG_ROOT", "VCPKG_DEFAULT_TRIPLET", "PKG_CONFIG_PATH", "PKG_CONFIG_LIBDIR", "PKG_CONFIG_SYSROOT_DIR"}
    env = {k: v for k, v in os.environ.items() if k.upper() not in blocked}
    env['MSBUILDDISABLENODEREUSE'] = '1'
    count = 0
    with tempfile.TemporaryDirectory(prefix="ffmpeg-sdk-", dir=os.environ.get("RUNNER_TEMP"), ignore_cleanup_errors=True) as temp:
        for mode in modes:
            batches = [(cfg,) for cfg in configs] if mode == "PKGCONFIG" else [configs]
            for batch in batches:
                build = Path(temp) / (mode + "-" + batch[0])
                local = dict(env)
                args = ["cmake", "-S", str(ROOT / "ports/ffmpeg-tester"), "-B", str(build),
                        "-G", "Visual Studio 17 2022", "-A", platform,
                        f"-DFFBUILD_TESTER_PREFIX={prefix.as_posix()}",
                        "-DFFBUILD_TESTER_MODULES=" + ";".join(sorted(modules)),
                        f"-DFFBUILD_TESTER_MODE={mode}", f"-DFFBUILD_TESTER_NATIVE={'ON' if native else 'OFF'}",
                        f"-DFFBUILD_TESTER_DEPLOY={'ON' if linkage == 'shared' else 'OFF'}",
                        f"-DFFBUILD_TESTER_FULL_ONLY={'ON' if full_only else 'OFF'}",
                        f"-DFFBUILD_TESTER_CRT_MATRIX={'ON' if linkage == 'shared' and mode == 'CONFIG' else 'OFF'}",
                        "-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded$<$<CONFIG:Debug>:Debug>"]
                if mode in ("CONFIG", "COMPONENT"):
                    args.append(f"-DCMAKE_PREFIX_PATH={prefix.as_posix()}")
                if mode == "PKGCONFIG":
                    selected = prefix / "debug" if batch[0] == "Debug" and (prefix / "debug").is_dir() else prefix
                    directories = [selected / "lib/pkgconfig"]
                    if native:
                        directories.append(prefix / "share/pkgconfig")
                    local.update(PKG_CONFIG_PATH="", PKG_CONFIG_LIBDIR=os.pathsep.join(map(str, directories)))
                    args.extend([f"-DPKG_CONFIG_EXECUTABLE={pkgconf.as_posix()}", "-DPKG_CONFIG_ARGN="])
                    if linkage == "static":
                        subprocess.run([str(pkgconf), "--static", "--cflags", "--libs", *("lib" + m for m in sorted(modules))], env=local, check=True)
                subprocess.run(args, env=local, check=True)
                for cfg in batch:
                    subprocess.run(["cmake", "--build", str(build), "--config", cfg, "--parallel"], env=local, check=True)
                    binaries = sorted((build / cfg).rglob("check-*.exe"))
                    expected = {"check-component-avformat"} if mode == "COMPONENT" else {"check-full", "check-full-cpp"}
                    if not full_only and mode not in ("LEGACY", "COMPONENT"):
                        expected.update("check-" + m for m in modules)
                    if linkage == "shared" and mode == "CONFIG":
                        expected.update(f"check-crt-{lang}-{crt}" for lang in ("c", "cpp") for crt in ("mt", "md"))
                    if {p.stem for p in binaries} != expected or len(binaries) != len(expected):
                        raise ValueError(f"Incomplete {mode}/{cfg} consumer build")
                    selected = prefix / "debug" if cfg == "Debug" and (prefix / "debug").is_dir() else prefix
                    for exe in binaries:
                        run_binary(exe, triplet, selected / "bin")
                        count += 1
    print(f"SDK checks passed: {count} compiled/linked probes; runtime {'executed' if runtime_supported(triplet) else 'not supported'}", flush=True)
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prefix", type=Path)
    parser.add_argument("triplet", choices=PLATFORMS)
    parser.add_argument("linkage", choices=("shared", "static"))
    parser.add_argument("pkgconf", type=Path)
    parser.add_argument("--public", action="store_true")
    parser.add_argument("--mode", choices=MODES, action="append")
    parser.add_argument("--config", choices=("Release", "Debug"), action="append")
    args = parser.parse_args()
    sdk_test(args.prefix, args.triplet, args.linkage, args.pkgconf, not args.public,
             args.config or ("Release", "Debug"), args.mode or MODES)

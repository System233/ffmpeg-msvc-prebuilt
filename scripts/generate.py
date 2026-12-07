"""Generate a self-contained native vcpkg Port from an FFmpeg recipe."""
import argparse
import fnmatch
import json
import operator
import re
import shutil
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "_work/generated-ports"


def merge(base, overlay):
    result = dict(base)
    for key, value in overlay.items():
        if value is None:
            result.pop(key, None)
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = value
    return result


def recipe(version, directory=ROOT / "ffmpeg"):
    path = directory / f"{version}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data = data or {}
    if version == "base":
        return data
    parent = version.rsplit(".", 1)[0] if version.count(".") == 2 else data.get("extends", "base")
    return merge(recipe(parent, directory), data)


def number(version):
    parts = tuple(map(int, version.split(".")))
    return parts + (0,) * (3 - len(parts))


def versions():
    return sorted((p.stem for p in (ROOT / "ffmpeg").glob("*.yaml")
                   if re.fullmatch(r"\d+\.\d+(\.\d+)?", p.stem)
                   and recipe(p.stem)["source"].get("sha512")), key=number)


def matches(version, condition):
    if not condition:
        return True
    ops = {"<": operator.lt, ">": operator.gt, "<=": operator.le, ">=": operator.ge}
    def term(text):
        op, bound = re.fullmatch(r"(<=|>=|<|>)([\d.]+)", text).groups()
        return op in (">", ">=") if version == "master" else ops[op](number(version), number(bound))
    return any(all(term(t) for t in clause.split()) for clause in condition.split(","))


def dep_name(dep):
    return dep if isinstance(dep, str) else dep["name"]


def feature_manifest(config, version):
    registry = config["features"]
    aliases = config.get("define", {})
    def expand(entries):
        result = set()
        for entry in entries if isinstance(entries, list) else [entries]:
            for token in entry.split(","):
                token = token.strip().removeprefix("@")
                if token in aliases:
                    result.update(expand(aliases[token]))
                elif token:
                    result.add(token)
        return result

    requested = expand(aliases.get("include", list(registry)))
    excluded = expand(aliases.get("exclude", []))
    requested.update(dep_name(dep)[1:] for info in registry.values()
                     for dep in info.get("depends", []) if dep_name(dep).startswith("@"))
    for key in aliases.keys() - {"include", "exclude", "defaults"}:
        requested.update(expand(aliases[key]))
    active = {name: registry[name] for name in sorted(registry)
              if name in requested and matches(version, registry[name].get("version"))
              and not any(fnmatch.fnmatch(name, pattern) for pattern in excluded)}
    dependencies = {}
    for name, info in active.items():
        entries = []
        for dep in info.get("depends", []):
            target = dep_name(dep)
            if target.startswith("@"):
                if target[1:] in active:
                    entries.append(dep)
            else:
                target = config.get("dep_overrides", {}).get(name, target)
                entries.append(target if isinstance(dep, str) else dict(dep, name=target))
        dependencies[name] = entries

    # Keep GPL/nonfree features out of the LGPL group when a recipe changes a license.
    for group in ("lgpl", "gpl"):
        for dep in dependencies.get(group, [])[:]:
            target = dep_name(dep)
            if not target.startswith("@"):
                continue
            mode = active[target[1:]].get("license")
            if mode == "nonfree" or (group == "lgpl" and mode == "gpl"):
                dependencies[group].remove(dep)
                if mode in dependencies and dep not in dependencies[mode]:
                    dependencies[mode].append(dep)

    features = {}
    for name, info in active.items():
        external, references = [], {}
        for dep in dependencies[name]:
            target = dep_name(dep)
            if target.startswith("@"):
                target = target[1:]
                platform = (dep.get("platform") if isinstance(dep, dict) else None) or active[target].get("platform", "")
                references.setdefault(platform, []).append(target)
            else:
                external.append(dep)
        for platform, children in sorted(references.items()):
            ref = {"name": "ffmpeg", "features": sorted(set(children))}
            if platform:
                ref["platform"] = platform
            external.append(ref)
        features[name] = {"description": info.get("description") or f"Enable {name}"}
        if external:
            features[name]["dependencies"] = external
    return {
        "name": "ffmpeg",
        "version-string" if version == "master" else "version": version,
        "description": f"FFmpeg {version} build for MSVC",
        "homepage": "https://ffmpeg.org",
        "license": None,
        "dependencies": config["build"].get("host_deps", []),
        "default-features": sorted(expand(aliases.get("defaults", [])) & active.keys()),
        "features": features,
    }


def quote(value):
    return '"' + str(value).replace("\\", "/").replace('"', '\\"').replace(";", "\\;") + '"'


def constraints(config, manifest):
    # The native Port enforces the actual feature and license rules.
    lines = ['# Generated build-policy assertions; vcpkg features remain additive.', 'set(_FFBUILD_REQUIRED_PACKAGES "")']
    for dep in manifest["dependencies"]:
        lines.append(f"list(APPEND _FFBUILD_REQUIRED_PACKAGES {quote(dep_name(dep))})")
    for name, info in manifest["features"].items():
        packages = [dep_name(d) for d in info.get("dependencies", []) if dep_name(d) != "ffmpeg"]
        if packages:
            lines += [f"if({quote(name)} IN_LIST FEATURES)",
                      *(f"  list(APPEND _FFBUILD_REQUIRED_PACKAGES {quote(p)})" for p in packages), "endif()"]
    for name in manifest["features"]:
        info = config["features"][name]
        rules = []
        mode = info.get("license")
        if mode in ("gpl", "nonfree"):
            rules.append((f"NOT {quote('license-' + mode)} IN_LIST FEATURES", f"{name} requires explicit {mode} license mode"))
        for relation in ("requires", "conflicts"):
            for rule in info.get(relation, []):
                kind, target = rule.split(":", 1)
                group = "FEATURES" if kind == "feature" else "_FFBUILD_REQUIRED_PACKAGES"
                condition = f"{quote(target)} IN_LIST {group}"
                rules.append((("NOT " if relation == "requires" else "") + condition, f"{name}: {relation} {rule}"))
        if rules:
            lines.append(f"if({quote(name)} IN_LIST FEATURES)")
            for condition, message in rules:
                lines += [f"  if({condition})", f"    message(FATAL_ERROR {quote('FFmpeg policy: ' + message)})", "  endif()"]
            lines.append("endif()")
    return "\n".join(lines) + "\n"


def generate(version, destination=OUTPUT, pin=None, *, root=None):
    root = root or ROOT
    if pin and (version != "master" or not re.fullmatch(r"[0-9a-f]{40}", pin["ref"])
                or pin["ref"] == "0" * 40 or pin["sha512"] == "0" * 128):
        raise ValueError("Master requires a concrete upstream source pin")
    config = recipe(version, root / "ffmpeg")
    build = config["build"]
    source = config["source"]
    label = pin["version"] if pin else version
    ref = pin["ref"] if pin else source["ref"].replace("${VERSION}", version)
    checksum = pin["sha512"] if pin else source.get("sha512", "0" * 128)
    if version == "master" and not pin:
        ref = "0" * 40
    if not re.fullmatch("[0-9a-f]{128}", checksum):
        raise ValueError(f"Invalid source checksum: {version}")
    manifest = feature_manifest(config, label.split("-", 1)[0])
    if pin:
        manifest["version"] = label
        manifest["description"] = f"FFmpeg {label} build for MSVC"
    port = destination / ("ffmpeg-" + version.replace(".", "-"))
    if port.exists():
        shutil.rmtree(port)
    port.mkdir(parents=True)
    (port / "vcpkg.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (port / "constraints.cmake").write_text(constraints(config, manifest), encoding="utf-8")
    builder = root / "scripts/cmake"
    shutil.copytree(builder, port / "builder", ignore=shutil.ignore_patterns("usage.in"))
    shutil.copyfile(builder / "usage.in", port / "usage")
    calls = ["# Original ffport feature macro ABI; sourced by builder/ffmpeg-portfile.cmake"]
    for name, info in config["features"].items():
        flag, module = info.get("flag", ""), info.get("pkgconfig")
        if module:
            calls.append(f"ffmpeg_feature_core({name} {quote(flag)} {module})")
        elif flag:
            calls.append(f"ffmpeg_feature({name} {quote(flag)})")
    (port / "features.cmake").write_text("\n".join(calls) + "\n", encoding="utf-8")
    options = []
    if version == "master" and not pin:
        options.append('message(FATAL_ERROR "Recipe-only Master Port: use a real source snapshot for compilation")')
        options.append("# Version-conditioned feature policy: " + json.dumps({
            "features": {name: info for name, info in config["features"].items() if info.get("version")},
            "define": config.get("define", {}), "dep_overrides": config.get("dep_overrides", {}),
        }, sort_keys=True, separators=(",", ":")))
    variables = {"FFMPEG_VERSION": label, "FFMPEG_SHA512": checksum,
                 "FFMPEG_BASE_OPTIONS": build["base_options"], "FFMPEG_OPTIONS_DEBUG": build["debug"]["options"],
                 **build.get("cmake_defines", {})}
    if ref != "n" + label:
        variables["FFMPEG_REF"] = ref
    options.extend(f"set({key} {quote(value)})" for key, value in variables.items())
    (port / "patches").mkdir()
    options.append("set(FFMPEG_PATCHES")
    for index, patch in enumerate(config.get("patches", [])):
        name = f"{index:03d}-{Path(patch).name}"
        shutil.copyfile(root / "patches" / patch, port / "patches" / name)
        options.append(f'    "${{CMAKE_CURRENT_LIST_DIR}}/patches/{name}"')
    options += [")", 'set(CURRENT_PORT_DIR "${CMAKE_CURRENT_LIST_DIR}")',
                'include("${CMAKE_CURRENT_LIST_DIR}/builder/ffmpeg-portfile.cmake")']
    (port / "portfile.cmake").write_text("\n".join(options) + "\n", encoding="utf-8")
    return port


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", nargs="+", choices=[*versions(), "master", "all"])
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--pin", type=Path)
    args = parser.parse_args()
    for version in [*versions(), "master"] if args.version == ["all"] else args.version:
        print(generate(version, args.output, json.loads(args.pin.read_text()) if args.pin else None))

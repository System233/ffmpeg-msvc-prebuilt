"""Collect installed dependency notices and check the selected GNU license."""
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import yaml
from license_expression import AND, OR, Licensing

from generate import ROOT

SPDX = Licensing()
PERMISSIVE = set("""0BSD MIT MIT-0 BSD-2-Clause BSD-3-Clause ISC Zlib BSL-1.0 X11
bzip2-1.0.6 IJG Libpng libpng-2.0 FTL Unicode-DFS-2016 Unicode-3.0 WTFPL Unlicense
curl libtiff MIT-Khronos-old CC0-1.0 MIT-Modern-Variant BSD-3-Clause-Clear MPL-2.0""".lower().split())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def compatible(expression, profile, reviewed=()):
    def check(node):
        if isinstance(node, AND):
            return all(map(check, node.args))
        if isinstance(node, OR):
            return any(map(check, node.args))
        term = str(node)
        key = term.lower()
        if key in PERMISSIVE:
            return True
        if key == "apache-2.0":
            return "-3.0-" in profile
        match = re.fullmatch(r"(gpl|lgpl|agpl)-(\d\.\d)(-only|-or-later|\+)?", key)
        if match:
            family, version, suffix = match.groups()
            target = profile.split("-")[1]
            if family == "lgpl":
                return version in ("2.0", "2.1") or (version == target == "3.0")
            return family == "gpl" and profile.startswith("GPL-") and (
                version == target or suffix in ("-or-later", "+") and version in ("1.0", "2.0") and float(version) < float(target))
        return key not in ("bsd-4-clause", "sspl-1.0", "none", "noassertion", "licenseref-vcpkg-null") and term in reviewed
    node = SPDX.parse(expression)
    return node is not None and check(node)


def paragraphs(path):
    for paragraph in path.read_text(encoding="utf-8").split("\n\n"):
        yield dict(line.split(": ", 1) for line in paragraph.splitlines() if ": " in line and not line.startswith(" "))


def installed_graph(installed):
    graph = {}
    for row in paragraphs(installed / "vcpkg/status"):
        if row.get("Status") != "install ok installed":
            continue
        key = (row["Package"], row["Architecture"])
        port = graph.setdefault(key, {"features": set(), "depends": set()})
        if "Feature" in row:
            port["features"].add(row["Feature"])
        else:
            port.update(version=row["Version"], revision=int(row.get("Port-Version", 0)), abi=row.get("Abi", ""))
        for dependency in row.get("Depends", "").split(","):
            if dependency.strip():
                name, _, triplet = dependency.strip().partition(":")
                port["depends"].add((name, triplet or key[1]))
    return graph


def checksums(document, filename):
    return {c["checksumValue"] for file in document.get("files", []) if file["fileName"] == filename
            for c in file.get("checksums", []) if c["algorithm"] == "SHA256"}


def canonical(expression):
    def key(node):
        if isinstance(node, (AND, OR)):
            return type(node).__name__, tuple(sorted(key(child) for child in node.args))
        return 'term', str(node)
    return key(SPDX.parse(expression))


def native_license(document, name, triplet):
    primary = {p["SPDXID"]: p for p in document["packages"]}
    port, binary = primary["SPDXRef-port"], primary["SPDXRef-binary"]
    if port["name"] != name or binary["name"] != f"{name}:{triplet}":
        raise ValueError(f"SPDX identity mismatch: {name}:{triplet}")
    terms = {p[field] for p in (port, binary) for field in ("licenseDeclared", "licenseConcluded")
             if p.get(field) not in (None, "", "NOASSERTION", "LicenseRef-vcpkg-null")}
    if any("LicenseRef-vcpkg-null" in term or "NOASSERTION" in term for term in terms):
        raise ValueError(f"Partially unknown SPDX assertion: {name}")
    normalized = {canonical(term) for term in terms}
    if len(normalized) > 1 or "NONE" in terms:
        raise ValueError(f"Conflicting SPDX assertions for {name}: {terms}")
    return sorted(terms)[0] if terms else "NOASSERTION"


def resolve_license(document, name, triplet, version, revision, notice):
    expression = native_license(document, name, triplet)
    path = ROOT / "licenses" / f"{name}.spdx.json"
    if not path.exists():
        return expression, None
    local = json.loads(path.read_text(encoding="utf-8"))
    package = local["packages"][0]
    identity = version + (f"#{revision}" if revision else "")
    declared = package["licenseDeclared"]
    if (package["name"] == name and package["versionInfo"] == identity
            and (sha(notice) in checksums(local, "./copyright") if local.get("files") else declared == "NOASSERTION")
            and canonical(expression) == canonical(declared)):
        return package["licenseConcluded"], local
    return expression, None


def system_import(document, name, version, revision, notice):
    if (name, version, revision) != ("opengl", "2022-12-04", 3):
        return False
    reviewed = {"be1ddde13da8627b55b39b1a94aa14d69c87e191fadc1134cc2e9011a1ba6032",
                "fbfc6b55956aaf12781ce6e55b8cc5f62a42f63518bd3c94757f285f4b566f39"}
    if not reviewed & checksums(document, "./portfile.cmake") or notice != b"See https://developer.microsoft.com/windows/downloads/windows-10-sdk for the Windows 10 SDK license.":
        return False
    owned = {r["relatedSpdxElement"] for r in document["relationships"]
             if r["spdxElementId"] == "SPDXRef-binary" and r["relationshipType"] == "CONTAINS"}
    files = {f["fileName"].removeprefix("./").lower() for f in document["files"] if f["SPDXID"] in owned}
    required = {"include/gl/gl.h", "include/gl/glu.h", "lib/opengl32.lib", "lib/glu32.lib"}
    allowed = required | {"debug/lib/opengl32.lib", "debug/lib/glu32.lib", "control", "build_info",
                          "share/opengl/copyright", "share/opengl/usage", "share/opengl/vcpkg_abi_info.txt", "share/opengl/vcpkg.spdx.json"}
    return required <= files and all(f in allowed or f.endswith(".pc") and f.startswith(
        ("lib/pkgconfig/", "debug/lib/pkgconfig/", "share/pkgconfig/")) for f in files)


def host_names(manifest, features):
    deps = manifest.get("dependencies", [])[:]
    for feature in features:
        deps.extend(manifest.get("features", {}).get(feature, {}).get("dependencies", []))
    host = {d["name"] for d in deps if isinstance(d, dict) and d.get("host")}
    target = {d if isinstance(d, str) else d["name"] for d in deps
              if isinstance(d, str) or not d.get("host")}
    return host - target


def manifests(installed, generated, documents, evidence=None):
    candidates = {generated / "vcpkg.json"}
    vcpkg = Path(os.environ.get("VCPKG_ROOT", installed.parent))
    for name, _ in documents:
        candidates.update((ROOT / "ports" / name / "vcpkg.json",
                           vcpkg / "ports" / name / "vcpkg.json"))
    registry = Path(os.environ.get("X_VCPKG_REGISTRIES_CACHE") or
                    (Path(os.environ.get("LOCALAPPDATA", Path.home() / ".cache")) / "vcpkg/registries"))
    wanted = {h for doc in documents.values() for h in checksums(doc, "./vcpkg.json")}
    result = {}
    def record(checksum, raw):
        result[checksum] = json.loads(raw)
        if evidence is not None:
            directory = evidence / "manifests"
            directory.mkdir(parents=True, exist_ok=True)
            (directory / (checksum + ".json")).write_bytes(raw)
    for path in candidates:
        if path.is_file():
            raw = path.read_bytes()
            checksum = sha(raw)
            if checksum in wanted:
                record(checksum, raw)
    if wanted - result.keys():
        names = {name for name, _ in documents}
        for path in registry.glob("git-trees/*/vcpkg.json"):
            raw = path.read_bytes()
            manifest = json.loads(raw)
            if manifest.get("name") in names and (checksum := sha(raw)) in wanted:
                record(checksum, raw)
                if not wanted - result.keys():
                    break
    return result


def collect(installed, generated, triplet, mode, linkage, source_tree, evidence=None):
    graph = installed_graph(installed)
    root = ("ffmpeg", triplet)
    documents, pending = {}, [root]
    while pending:
        key = pending.pop()
        if key in documents:
            continue
        name, arch = key
        documents[key] = json.loads((installed / arch / "share" / name / "vcpkg.spdx.json").read_text(encoding="utf-8"))
        pending.extend(graph[key]["depends"])
    recipes = manifests(installed, generated, documents, evidence)
    hosts = {}
    for key, doc in documents.items():
        manifest = next((recipes[h] for h in checksums(doc, "./vcpkg.json") if h in recipes), None)
        # Only dependency edges need role classification. Do not guess roles.
        if manifest is None and graph[key]["depends"] - {key}:
            raise ValueError(f"Missing matching dependency manifest: {key}")
        hosts[key] = host_names(manifest or {}, graph[key]["features"])
    target, visited, pending = set(), set(), [(root, False)]
    while pending:
        key, build_only = pending.pop()
        if (key, build_only) in visited:
            continue
        visited.add((key, build_only))
        if not build_only:
            target.add(key)
        pending.extend((child, build_only or child[1] == "x64-windows" and
                        (child[1] != key[1] or child[0] in hosts[key])) for child in graph[key]["depends"])
    notice = (installed / triplet / "share/ffmpeg/copyright").read_bytes()
    profile = None
    upstream = {}
    for path in source_tree.glob("COPYING.*"):
        upstream[path.name] = path.read_bytes()
    for family, version, filename in (("lgpl", "2.1", "COPYING.LGPLv2.1"), ("lgpl", "3.0", "COPYING.LGPLv3"),
                                       ("gpl", "2.0", "COPYING.GPLv2"), ("gpl", "3.0", "COPYING.GPLv3")):
        if family == mode and filename in upstream and notice.strip() == upstream[filename].strip():
            profile = f"{family.upper()}-{version}-or-later"
    if not profile:
        raise ValueError("Installed FFmpeg copyright does not match the requested upstream GNU license")
    if profile == "LGPL-3.0-or-later" and "COPYING.GPLv3" not in upstream:
        raise ValueError("Missing GPLv3 terms accompanying LGPLv3")
    reviews = yaml.safe_load((ROOT / "licenses/reviews.yaml").read_text(encoding="utf-8"))["reviews"]
    sections, packages, relationships, extracted = [], [], [], {}
    for name, arch in sorted(documents):
        key = (name, arch)
        doc, port = documents[key], graph[key]
        data = (installed / arch / "share" / name / "copyright").read_bytes()
        if not data.strip():
            raise ValueError(f"Empty copyright: {name}:{arch}")
        if key == root:
            expression, local = profile, None
        else:
            expression, local = resolve_license(doc, name, arch, port["version"], port["revision"], data)
        scope = "target" if key in target else "build-only"
        if expression == "NOASSERTION" and system_import(doc, name, port["version"], port["revision"], data):
            scope = "system-dependency"
        approved = [r["term"] for r in reviews if all(r[k] == v for k, v in {
            "package": name, "version": port["version"], "port_revision": port["revision"],
            "copyright_sha256": sha(data), "expression": expression, "profile": profile, "linkage": linkage}.items())]
        if scope == "target" and not compatible(expression, profile, approved):
            raise ValueError(f"Incompatible or unreviewed license: {name}:{arch}: {expression} vs {profile}")
        if expression == "NOASSERTION" and scope != "system-dependency":
            raise ValueError(f"Missing license declaration: {name}:{arch}")
        ident = f"SPDXRef-{name}-{arch}"
        packages.append({"SPDXID": ident, "name": f"{name}:{arch}",
                         "versionInfo": port["version"] + (f"#{port['revision']}" if port["revision"] else ""),
                         "downloadLocation": "NOASSERTION", "filesAnalyzed": False,
                         "licenseConcluded": expression, "licenseDeclared": expression,
                         "copyrightText": "NOASSERTION", "comment": scope})
        refs = [p["downloadLocation"] for p in doc["packages"]
                if p.get("downloadLocation", "").startswith(("https://", "git+https://"))]
        if local and local["packages"][0].get("sourceInfo"):
            refs.append(local["packages"][0]["sourceInfo"])
        if refs:
            packages[-1]["sourceInfo"] = "\n".join(dict.fromkeys(refs))
        for child in sorted(port["depends"]):
            if child != key:
                relationships.append({"spdxElementId": ident, "relationshipType": "DEPENDS_ON",
                                      "relatedSpdxElement": "SPDXRef-" + "-".join(child)})
        for source in (doc, local or {}):
            for item in source.get("hasExtractedLicensingInfos", []):
                extracted[item["licenseId"]] = item
        sections.append(f"\n===== {name}:{arch} ({expression}; {scope}) =====\n".encode() + data + b"\n")
    for name, data in sorted(upstream.items()):
        sections.append(f"\n===== FFmpeg {name} =====\n".encode() + data)
    if evidence is not None:
        for key in sorted(documents):
            name, arch = key
            directory = evidence / arch / name
            directory.mkdir(parents=True, exist_ok=True)
            original = installed / arch / "share" / name
            for filename in ("copyright", "vcpkg.spdx.json", "vcpkg_abi_info.txt"):
                if (original / filename).is_file():
                    (directory / filename).write_bytes((original / filename).read_bytes())
        (evidence / "upstream").mkdir(exist_ok=True)
        for name, data in upstream.items():
            (evidence / "upstream" / name).write_bytes(data)
        (evidence / "status").write_bytes((installed / "vcpkg/status").read_bytes())
    sbom = {"spdxVersion": "SPDX-2.3", "dataLicense": "CC0-1.0", "SPDXID": "SPDXRef-DOCUMENT",
            "name": f"FFmpeg {triplet} {mode} {linkage}",
            "documentNamespace": "https://spdx.org/spdxdocs/ffmpeg-" + sha(json.dumps(packages, sort_keys=True).encode()),
            "creationInfo": {"created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "creators": ["Tool: FFmpeg build scripts"]},
            "documentDescribes": ["SPDXRef-ffmpeg-" + triplet], "packages": packages,
            "relationships": relationships, "hasExtractedLicensingInfos": list(extracted.values())}
    return b"".join(sections), json.dumps(sbom, indent=2).encode(), graph[root]

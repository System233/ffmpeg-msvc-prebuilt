"""Portable build identity: repository-owned recipes, not native vcpkg ABIs."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .identity import variant_name
from .targets import ci_setting
from .versions import ROOT


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def file_hash(path: Path) -> str:
    # Checkout line-ending differences must not change source identity.
    raw = path.read_bytes()
    if b"\x00" not in raw:
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            raw = raw.replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def tree_hash(root: Path) -> str:
    # Path ordering is case-insensitive on Windows, but not on Ubuntu.
    # Sort portable relative names instead of host-specific Path objects.
    files = sorted((p for p in root.rglob("*") if p.is_file()),
                   key=lambda p: p.relative_to(root).as_posix())
    return digest([(p.relative_to(root).as_posix(), file_hash(p)) for p in files])


def overlay_identity(root: Path = ROOT) -> str:
    # All project overrides are deliberately conservative: registry Ports
    # can depend on a local override transitively. Do not emulate their graph.
    ports = root / "ports"
    entries = {p.name: tree_hash(p) for p in sorted(ports.iterdir())
               if p.is_dir() and p.name not in ("ffmpeg", "ffmpeg-deps", "ffmpeg-tester")}
    registry = json.loads((root / "vcpkg-configuration.json").read_text(encoding="utf-8"))
    return digest({"tag": ci_setting("VCPKG_TAG"), "registry": registry, "overlays": entries,
                   "tester_dependencies": file_hash(ports / "ffmpeg-tester/vcpkg.json")})


def triplet_identity(triplet: str, root: Path = ROOT) -> str:
    return digest({"triplet": triplet, "recipe": file_hash(root / "triplets" / (triplet + ".cmake")),
                   "arm_sdk": ci_setting("ARM_WINDOWS_SDK") if triplet == "arm-windows" else None,
                   "install_options": ci_setting("VCPKG_INSTALL_OPTIONS").split(),
                   "downloaded_tools": ci_setting("VCPKG_FORCE_DOWNLOADED_BINARIES")})


def rows_for(name: str, port: Path, *, targets, date: str, snapshot=None,
             identity_port: Path | None = None, overlays: str | None = None) -> list[dict]:
    from .targets import build_requests
    from .targets import require_complete_targets
    rows, blocked = build_requests(version=name, targets=targets, snapshot=snapshot, release_date=date)
    if blocked:
        raise ValueError(f"Unsupported build targets: {blocked}")
    require_complete_targets(rows, version=name, targets=targets)
    port_hash = tree_hash(identity_port or port)
    overlays = overlays or overlay_identity()
    triplets = {t.triplet: triplet_identity(t.triplet) for t in targets}
    for row in rows:
        # Master uses its normalized recipe hash, and the actual upstream pin
        # is a separate part of the published identity.
        row["recipe_hash"] = digest({"port": port_hash, "overlays": overlays,
                                     "features": row["features"], "requested": row["requested_features"],
                                     "triplet": triplets[row["triplet"]]})
        row["id"] = variant_name(row["version"], 0, row["triplet"], row["linkage"],
                                 row["license"], recipe_hash=row["recipe_hash"])
    return rows


def identity_field(row: dict) -> str:
    return "recipe_hash" if "recipe_hash" in row else "abi_hash"

"""Portable build identity: repository-owned recipes, not native vcpkg ABIs."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .identity import variant_name, resolve_source_pin
from .targets import ci_setting, BuildTarget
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
    return digest({"tag": ci_setting("VCPKG_TAG"), "registry": registry, "overlays": entries})


def triplet_recipe(triplet: str, root: Path = ROOT) -> dict:
    """The selected triplet's declaration, not a toolchain/ABI fingerprint."""
    return {"name": triplet,
            "content": (root / "triplets" / (triplet + ".cmake")).read_text(encoding="utf-8")}


def rows_for(name: str, port: Path, *, targets, date: str, snapshot=None,
             identity_port: Path | None = None, overlays: str | None = None,
             configuration: dict | None = None) -> list[BuildTarget]:
    from .targets import build_requests
    from .targets import require_complete_targets
    rows, blocked = build_requests(version=name, targets=targets, snapshot=snapshot,
                                   release_date=date, configuration=configuration)
    if blocked:
        raise ValueError(f"Unsupported build targets: {blocked}")
    require_complete_targets(rows, version=name, targets=targets)
    port_hash = tree_hash(identity_port or port)
    overlays = overlays or overlay_identity()
    triplets = {t.triplet: triplet_recipe(t.triplet) for t in targets}
    from .versions import config
    source = (config(name) if configuration is None else configuration)["source"]
    compiled: list[BuildTarget] = []
    for row in rows:
        source_pin = resolve_source_pin(source,row)
        # Master uses its normalized recipe hash, and the actual upstream pin
        # is a separate part of the published identity.
        recipe_hash = digest({"port": port_hash, "overlays": overlays,
                              "features": row["requested_features"],
                              "triplet": triplets[row["triplet"]]})
        compiled.append({**row,"source_pin":source_pin,"recipe_hash":recipe_hash,
                         "id":variant_name(row["version"],0,row["triplet"],row["linkage"],
                                           row["license"],recipe_hash=recipe_hash)})
    return compiled


class VersionRecipe:
    """Compile repository recipe data; never query published state or upstream.

    A Master recipe owns its symbolic Port and can materialize a separately
    pinned native Port without changing the recipe identity.
    """

    def __init__(self, name: str, destination: Path, *,
                 source_root: Path = ROOT, overlays: str | None = None):
        from .master import recipe_snapshot
        from .spec import read_spec
        self.name = name
        self.destination = destination
        self.source_root = source_root
        self.configuration, _ = read_spec(name, directory=source_root / "ffmpeg")
        self.overlays = overlays if overlays is not None else overlay_identity()
        self.placeholder = recipe_snapshot() if name == "master" else None
        canonical = destination / ("normalized" if self.placeholder else "ports")
        self.port = self._generate(canonical, self.placeholder)

    def _generate(self, destination: Path, pin: dict | None) -> Path:
        from .port import generate_port
        args = ({"source_version": pin["ref"], "ref": pin["commit"],
                 "sha512": pin["sha512"]} if pin is not None else {})
        return generate_port(self.name, destination=destination,
                             source_root=self.source_root, **args)

    def materialize(self, *, targets, date: str, snapshot: dict | None = None):
        if snapshot is not None and self.placeholder is None:
            raise ValueError("Only Master accepts an explicit source snapshot")
        pin = snapshot if snapshot is not None else self.placeholder
        port = (self._generate(self.destination / "ports", pin)
                if pin != self.placeholder else self.port)
        rows = rows_for(self.name, port, targets=targets, date=date, snapshot=pin,
                        identity_port=self.port, overlays=self.overlays,
                        configuration=self.configuration)
        return rows, port

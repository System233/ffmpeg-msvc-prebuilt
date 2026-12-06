"""Portable build identity: repository-owned recipes, not native vcpkg ABIs."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from functools import cached_property

from .identity import variant_name
from .targets import ci_setting, BuildTarget, parse_package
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


def resolver_recipe(root: Path = ROOT) -> dict:
    """Pinned resolver declarations, not third-party Port content."""
    return {"tag":ci_setting("VCPKG_TAG"),
            "registry":json.loads((root/"vcpkg-configuration.json").read_text(encoding="utf-8"))}


def triplet_recipe(triplet: str, root: Path = ROOT) -> dict:
    """The selected triplet's declaration, not a toolchain/ABI fingerprint."""
    return {"name": triplet,
            "content": (root / "triplets" / (triplet + ".cmake")).read_text(encoding="utf-8")}


def rows_for(name: str, port_hash: str, *, targets, date: str, snapshot=None,
             configuration: dict | None = None) -> list[BuildTarget]:
    from .targets import build_requests
    from .targets import require_complete_targets
    rows = build_requests(version=name, targets=targets, snapshot=snapshot,
                                   release_date=date, configuration=configuration)
    require_complete_targets(rows, version=name, targets=targets)
    resolver = resolver_recipe()
    triplets = {name: triplet_recipe(name) for name in {t.triplet for t in targets}}
    compiled: list[BuildTarget] = []
    for row in rows:
        # Master uses its normalized recipe hash, and the actual upstream pin
        # is a separate part of the published identity.
        recipe_hash = digest({"port": port_hash, "resolver": resolver,
                              "features": list(parse_package(row["package"])[1]),
                              "triplet": triplets[row["triplet"]]})
        compiled.append({**row,"recipe_hash":recipe_hash,
                         "id":variant_name(row["version"],0,row["triplet"],row["linkage"],
                                           row["license"],recipe_hash=recipe_hash)})
    return compiled


class VersionRecipe:
    """Compile repository recipe data; never query published state or upstream.

    A Master recipe caches its symbolic tree hash and materializes the native
    snapshot in the same directory.
    """

    def __init__(self, name: str, destination: Path, *,
                 source_root: Path = ROOT):
        from .master import recipe_snapshot
        from .spec import read_spec
        self.name = name
        self.destination = destination
        self.source_root = source_root
        self.configuration, _ = read_spec(name, directory=source_root / "ffmpeg")
        self.placeholder = recipe_snapshot() if name == "master" else None
        self._port: Path | None = None
        self._pin: dict | None = None

    def generate(self, snapshot: dict | None = None) -> Path:
        from .port import generate_port
        if snapshot is not None and self.placeholder is None:
            raise ValueError("Only Master accepts an explicit source snapshot")
        pin = snapshot if snapshot is not None else self.placeholder
        if self._port is None or self._pin != pin:
            args = ({"source_version": pin["ref"], "ref": pin["commit"],
                     "sha512": pin["sha512"]} if pin is not None else {})
            self._port = generate_port(self.name, destination=self.destination,
                                      source_root=self.source_root,
                                      configuration=self.configuration, **args)
            self._pin = pin
        return self._port

    @cached_property
    def canonical_hash(self) -> str:
        # Compute symbolic Master identity before replacing the native Port.
        return tree_hash(self.generate())

    def materialize(self, *, targets, date: str, snapshot: dict | None = None):
        pin = snapshot if snapshot is not None else self.placeholder
        rows = rows_for(self.name, self.canonical_hash, targets=targets, date=date,
                        snapshot=pin, configuration=self.configuration)
        return rows, self.generate(snapshot)


def require_compiled_target(row: BuildTarget, port: Path) -> None:
    """Compare the target and its input Port with a fresh trusted compilation."""
    from tempfile import TemporaryDirectory
    from .targets import Target
    _, roots = parse_package(row["package"])
    pin = ({"ref":"n"+row["version"],"commit":row["source_pin"]["ref"],
            "sha512":row["source_pin"]["sha512"]} if row["yaml"] == "master" else None)
    with TemporaryDirectory(prefix="ffbuild-worker-recipe-") as temporary:
        recipe = VersionRecipe(row["yaml"],Path(temporary))
        expected, native = recipe.materialize(
            targets=(Target(row["triplet"],roots),),date=row["release_date"],snapshot=pin)
        if expected != [row]:
            raise ValueError("Build target differs from compiled recipe identity or Feature closure")
        if not port.is_dir() or tree_hash(port) != tree_hash(native):
            raise ValueError("Planned native Port differs from compiled recipe")

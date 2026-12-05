"""Read-only published state, independent of GitHub Actions or the runner."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pathlib import Path


from . import catalog
from .identity import (PACKAGE_FORMAT_VERSION, record_release_tag, release_order,
                       public_version, require_archive_names, build_key,
                       validate_dated_record)
from .versions import ROOT


class PublishedState:
    def __init__(self, *, directory: Path | None = None):
        # Local data is the authoritative build database.  Network sync is
        # an explicit CI/user responsibility; never fetch from a read query.
        self.directory = directory if directory is not None else ROOT / "data"
        self._catalog: dict | None = None
        self._shards: dict[tuple[str,str|int],dict] = {}
        self._builds: dict[str,dict[tuple,dict]] = {}
        self._latest: dict[str,dict|None] = {}

    def refresh(self) -> None:
        """Reload local DB after an external synchronization."""
        self._catalog = None
        self._shards.clear()
        self._builds.clear()
        self._latest.clear()

    def _catalog_shards(self, name: str):
        if self._catalog is None:
            self._catalog = catalog.manifest(self.directory)
        keys = self._catalog["master"] if name == "master" else ([name] if name in self._catalog["releases"] else [])
        kind = "master" if name == "master" else "releases"
        for key in keys:
            identity = (kind, key)
            if identity not in self._shards:
                if not catalog.shard_path(self.directory, kind, key).is_file():
                    raise ValueError("Catalog manifest references missing shard")
                self._shards[identity] = catalog.load_shard(self.directory, kind, key)
            yield kind, key, self._shards[identity]

    def _catalog_lookup(self, name: str):
        if name in self._builds:
            return
        lookup: dict[tuple,dict] = {}
        latest = None
        for kind, key, shard in self._catalog_shards(name):
            for release in shard["releases"]:
                rows = catalog.expanded(kind, key, release)
                if not rows or any(not (row.get("recipe_hash") or row.get("abi_hash")) for row in rows):
                    continue
                if latest is None or release_order(release["date"], release["tag"]) > release_order(latest["release_date"], record_release_tag(latest["variants"][0])):
                    latest = {"release_date": release["date"], "variants": rows}
                for row in rows:
                    if (row.get("package_format") != PACKAGE_FORMAT_VERSION
                            or not row.get("recipe_hash") or not row.get("source_pin")):
                        continue
                    try:
                        require_archive_names(row)
                    except (KeyError, ValueError):
                        continue
                    identity = build_key(row)
                    old = lookup.get(identity)
                    if old is None or release_order(row["publication_date"], record_release_tag(row)) > release_order(old["publication_date"], record_release_tag(old)):
                        lookup[identity] = row
        self._builds[name] = lookup
        self._latest[name] = latest

    def find_build(self, row: Mapping[str, Any]) -> dict | None:
        """Find a published build using the same row contract as the planner."""
        name = public_version(row)
        self._catalog_lookup(name)
        return self._builds[name].get(build_key(row))

    def master_recipes_match(self, current: dict[tuple[str, str, str], str]) -> bool:
        self._catalog_lookup("master")
        latest = self._latest["master"]
        if not latest or not current:
            return False
        rows = latest["variants"]
        if any(r.get("package_format") != PACKAGE_FORMAT_VERSION
               or not r.get("source_pin") or not r.get("recipe_hash") for r in rows):
            return False
        return {(r["triplet"], r["linkage"], r["license"]): r["recipe_hash"]
                for r in rows} == current

    def latest_release(self, job: Mapping[str, Any]) -> dict | None:
        """Find the latest complete dated batch for the public version/channel."""
        name = public_version(job)
        self._catalog_lookup(name)
        return self._latest[name]


def check_reuse(job: Mapping[str, Any], record: dict) -> None:
    """Validate published reuse without importing publication or GitHub APIs."""
    validate_dated_record(record)
    if (build_key(job) != build_key(record)
            or record["channel"] != ("master" if public_version(job) == "master" else "release")):
        raise ValueError("Reuse record differs from planned build identity")
    if record.get("package_format") != PACKAGE_FORMAT_VERSION:
        raise ValueError("Cannot reuse an undated or outdated distribution")

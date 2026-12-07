"""Retain recent Master snapshots, then weekly, monthly and quarterly snapshots."""
import argparse
import json
import os
import re
import subprocess
from datetime import date, timezone, datetime
from pathlib import Path

from release import push_data, release_by_tag


def keep(releases, today):
    retained = {}
    for item in releases:
        day = date.fromisoformat(item["date"])
        age = (today - day).days
        tag = item["tag"]
        revision = re.search(r"(?:R|-r)(\d+)$", tag)
        order = (day, int(revision[1]) if revision else 1, tag)
        if age < 7:
            bucket = ("recent", tag)
        elif age < 30:
            bucket = ("week", day.isocalendar()[:2])
        elif age < 365:
            bucket = ("month", day.year, day.month)
        else:
            bucket = ("quarter", day.year, (day.month - 1) // 3)
        retained[bucket] = max(order, retained.get(bucket, order))
    return {order[2] for order in retained.values()}


def prune(data, today, apply=False):
    paths = sorted((data / "master").glob("*.json"))
    shards = {path: json.loads(path.read_text(encoding="utf-8")) for path in paths}
    releases = [r for shard in shards.values() for r in shard["releases"]]
    remove = {r["tag"] for r in releases} - keep(releases, today)
    print("Expired Master snapshots:", sorted(remove))
    if not apply:
        return remove
    repo = os.environ["GITHUB_REPOSITORY"]
    # Preflight every candidate before deleting any Release. Preserve Git tags.
    remote = {}
    for tag in sorted(remove):
        if not re.fullmatch(r"ffmpeg-(?:master-\d{6}(?:R\d+)?|n?\d+\.[A-Za-z0-9.+-]*-\d+-g[0-9a-f]+(?:-r\d+)?)", tag):
            raise ValueError(f"Not a Master snapshot: {tag}")
        item = release_by_tag(repo, tag)
        if item is None:
            continue
        if item["tag_name"] != tag or item["draft"] or not item["prerelease"]:
            raise ValueError(f"Not a public prerelease: {tag}")
        remote[tag] = item["id"]
    for tag, ident in remote.items():
        subprocess.run(["gh", "api", "--method", "DELETE", f"repos/{repo}/releases/{ident}"], check=True)
        if release_by_tag(repo, tag) is not None:
            raise ValueError(f"Deletion not confirmed: {tag}")
    for path, shard in shards.items():
        remaining = [r for r in shard["releases"] if r["tag"] not in remove]
        if remaining == shard["releases"]:
            continue
        if remaining:
            shard["releases"] = remaining
            path.write_text(json.dumps(shard, indent=2) + "\n", encoding="utf-8")
        else:
            path.unlink()
    index_path = data / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    index["master"] = sorted((int(p.stem) for p in (data / "master").glob("*.json")), reverse=True)
    index_path.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    push_data(data, "Master retention")
    return remove


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and os.environ.get("GITHUB_REF") != "refs/heads/main":
        parser.error("Retention writes require main")
    prune(args.data, datetime.now(timezone.utc).date(), args.apply)

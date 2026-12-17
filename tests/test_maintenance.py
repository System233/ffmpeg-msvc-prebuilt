"""Test release maintenance and automatic PR scope without GitHub writes."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from versions import discover, delta
from retention import expired, prune
from release import retention_fields
from pr import scope
from generate import merge


class Maintenance(unittest.TestCase):
    def test_discovery_does_not_backfill(self):
        self.assertEqual(discover(["4.4.6", "4.4.9", "8.0.2", "8.1.4", "9.1.1", "10.0", "2.8.1"],
                                  ["4.4.8", "8.1.3", "9.1"]), ["4.4.9", "8.1.4", "9.1.1", "10.0"])

    def test_inheritance_is_a_family_delta(self):
        base = {"a": 1, "b": {"old": 2, "same": 3}, "patches": ["a"]}
        expected = {"b": {"same": 3, "new": 4}, "patches": ["b"]}
        self.assertEqual(merge(base, delta(base, expected)), expected)

    def test_fixed_retention_week_month_quarter_and_revisions(self):
        previous = []
        def publish(day, lifetime):
            now = datetime.fromisoformat(day + "T09:00:00+00:00")
            fields = retention_fields("master", day, now, previous)
            expected = (now + timedelta(days=lifetime)).isoformat().replace("+00:00", "Z") if lifetime else None
            self.assertEqual(fields, {"expires_at": expected} if lifetime else {})
            previous.append({"date": day, **fields})
            return fields

        first = publish("2026-12-01", None)
        same_week = publish("2026-12-02", 7)
        publish("2026-12-07", 30)
        publish("2026-12-07", 7)
        publish("2027-01-01", None)
        publish("2027-01-02", 7)
        publish("2027-01-04", 30)
        publish("2027-02-01", 365)
        publish("2027-04-01", None)
        self.assertNotIn("expires_at", first)
        boundary = datetime.fromisoformat(same_week["expires_at"])
        self.assertFalse(expired(same_week, boundary - timedelta(seconds=1)))
        self.assertTrue(expired(same_week, boundary))
        self.assertFalse(expired(first, boundary + timedelta(days=1000)))
        self.assertEqual(retention_fields("9.1", "2026-12-01", boundary, []), {})
        self.assertEqual(retention_fields("master", "2026-12-02", boundary,
                                          [{"date": "2026-12-01"}]),
                         {"expires_at": (boundary + timedelta(days=7)).isoformat().replace("+00:00", "Z")})

    def test_cleanup_uses_only_fixed_expiry(self):
        import json
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "master").mkdir()
            rows = [
                {"tag": "ffmpeg-master-261201"},
                {"tag": "ffmpeg-master-261202", "expires_at": "2026-12-09T09:00:00Z"},
                {"tag": "ffmpeg-master-261207", "expires_at": "2027-01-06T09:00:00Z"},
            ]
            path = data / "master/2026.json"
            path.write_text(json.dumps({"year": 2026, "lts": False, "releases": rows}))
            (data / "index.json").write_text(json.dumps({"master": [2026], "releases": []}))
            now = datetime(2026, 12, 9, 9, tzinfo=timezone.utc)
            self.assertEqual(prune(data, now), {"ffmpeg-master-261202"})
            tag = rows[1]["tag"]
            with patch.dict("os.environ", {"GITHUB_REPOSITORY": "example/ffmpeg"}), \
                 patch("retention.release_by_tag", side_effect=[{"tag_name": tag, "draft": False,
                                                               "prerelease": True, "id": 42}, None]), \
                 patch("retention.subprocess.run") as delete, patch("retention.push_data") as push:
                self.assertEqual(prune(data, now, apply=True), {tag})
                delete.assert_called_once_with(["gh", "api", "--method", "DELETE",
                                               "repos/example/ffmpeg/releases/42"], check=True)
                push.assert_called_once()
                self.assertEqual(json.loads(path.read_text())["releases"], [rows[0], rows[2]])

    def test_automatic_pr_scope(self):
        valid = [("M", "ffmpeg/9.1.yaml", "100644"), ("A", "patches/9.x/fix.patch", "100644")]
        scope(valid, "9.1")
        with self.assertRaises(ValueError):
            scope(valid, "9.1", proposal=True)
        scope([("A", "ffmpeg/9.1.1.yaml", "100644"), ("A", "ffmpeg/9.1.yaml", "100644")],
              "9.1.1", proposal=True)
        scope([("M", "ffmpeg/master.yaml", "100644")], "master", proposal=True)
        with self.assertRaises(ValueError):
            scope([("M", "ffmpeg/9.1.1.yaml", "100644"), ("A", "ffmpeg/9.1.yaml", "100644")], "9.1.1")
        for extra in [("M", "patches/9.x/old.patch", "100644"), ("M", "scripts/generate.py", "100644"),
                      ("A", "patches/9.x/link.patch", "120000"), ("A", "patches/8.x/old.patch", "100644")]:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                scope([*valid, extra], "9.1")


if __name__ == "__main__":
    unittest.main()

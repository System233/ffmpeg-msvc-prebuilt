"""Test release maintenance and automatic PR scope without GitHub writes."""
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from versions import discover, delta
from retention import keep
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

    def test_retention_week_month_quarter_and_revisions(self):
        rows = [{"date": day, "tag": tag} for day, tag in (
            ("2026-12-06", "recent"), ("2026-12-05", "recent2"),
            ("2026-11-26", "week-old"), ("2026-11-27", "week-new"),
            ("2026-10-01", "month-old"), ("2026-10-10", "month-newR2"),
            ("2026-10-10", "month-newR10"),
            ("2025-10-01", "quarter-old"), ("2025-11-01", "quarter-new"))]
        self.assertEqual(keep(rows, date(2026, 12, 7)),
                         {"recent", "recent2", "week-new", "month-newR10", "quarter-new"})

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

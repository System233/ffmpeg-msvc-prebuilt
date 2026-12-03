"""Presentation contracts; no remote writes or compiler needed."""
import os
import re
import unittest
from unittest.mock import patch

from ffbuild.markdown import render_template, TEMPLATE_DIR
from ffbuild.messages import release_message, proposal_message, repair_title

SHA = "a" * 40
SIG = "b" * 64
REPO = "example/ffmpeg"

class MessageTests(unittest.TestCase):
    def test_template_substitution_is_strict_and_single_pass(self):
        values = {"version": "8.1.3", "parent": "$version", "changes": "actual", "verification": "pending"}
        text = render_template("proposal-pr.md", **values)
        self.assertIn("$version", text)
        with self.assertRaises(ValueError):
            render_template("proposal-pr.md", version="8.1.3")
        with self.assertRaises(ValueError):
            render_template("proposal-pr.md", **values, unknown="x")
        with self.assertRaises(ValueError):
            render_template("../messages.py")
        self.assertEqual({"proposal-pr.md", "audit-report.md", "release.md"},
                         {p.name for p in TEMPLATE_DIR.glob("*.md")})

    def test_release_uses_actual_download_matrix_and_verified_urls(self):
        rows = []
        urls = {}
        for arch in ("x86", "x64", "arm", "arm64"):
            for license_ in ("lgpl", "gpl"):
                for linkage in ("static", "shared"):
                    assets = {"binary": {"file": f"{arch}-{license_}-{linkage}.zip", "size": 1048576}}
                    if linkage == "shared":
                        assets["debug"] = {"file": f"{arch}-{license_}-debug.zip", "size": 2097152}
                    rows.append({"triplet": arch+"-windows", "linkage": linkage,
                                 "license": license_, "assets": assets})
                    for asset in assets.values():
                        urls[asset["file"]] = "https://example.com/" + asset["file"]
        title, body = release_message("ffmpeg-8.1.3-261125R2", "8.1.3", records=rows,
                                      asset_urls=urls, repo=REPO, run_id="100", attempt="2")
        self.assertEqual("FFmpeg 8.1.3 (MSVC Prebuilt) — 2026-11-25 R2", title)
        for text in ("| Architecture | License | Static | Shared | Debug Add-on | Develop |",
                     "| X86 | LGPL |", "Download (1.0 MiB)", "Download (2.0 MiB)",
                     "LGPL", "GPL", "/FFmpeg/FFmpeg/tree/n8.1.3",
                     "/actions/runs/100/attempts/2", "https://example.com/x64-lgpl-static.zip"):
            self.assertIn(text, body)
        self.assertNotIn("Pending", body)
        self.assertNotIn("ffmpeg-8.1.3", body.split("## Downloads", 1)[1].split("## Source", 1)[0])
        with self.assertRaisesRegex(ValueError, "Missing verified Release URL"):
            release_message("ffmpeg-8.1.3-261125", "8.1.3", records=rows,
                            asset_urls={"x86-lgpl-static.zip": "https://example.com/one.zip"})
        title, body = release_message("ffmpeg-master-261125", "9.1-dev-123-gabcdef0", snapshot=True,
                                      records=[dict(rows[0], source_commit=SHA)],
                                      asset_urls={rows[0]["assets"]["binary"]["file"]: "https://example.com/master.zip"})
        self.assertIn("Master", title)
        self.assertIn("/commit/" + SHA, body)
        snapshot_matrix = body.split("## Downloads", 1)[1]
        self.assertIn("| Architecture | License | Static | Shared | Debug Add-on | Develop |", snapshot_matrix)
        self.assertIn("| X86 | LGPL | [Download", snapshot_matrix)
        self.assertIn("| — | — |", snapshot_matrix)

    def test_proposal_references_native_checks_without_shadow_state(self):
        body = proposal_message("8.1.3", "8.1", ["ffmpeg/8.1.3.yaml"])
        self.assertIn("/tree/n8.1.3", body)
        self.assertIn("Checks tab", body)
        self.assertNotIn("<!--", body)
        self.assertNotIn("passed", body)

    def test_repair_title_validates_target_and_falls_back(self):
        self.assertEqual("fix(master): adapt AMF version requirement",repair_title("master","fix(master): adapt AMF version requirement"))
        for bad in ("fix(8.1): bad","fix(master): @someone","fix(master): fake\nsecond line","fix(master): 中文"):
            self.assertEqual("fix(master): repair failed MSVC build",repair_title("master",bad))


if __name__ == "__main__":
    unittest.main()

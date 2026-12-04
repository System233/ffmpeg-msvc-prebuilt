"""Production scheduling and trigger boundaries."""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

from ffbuild.targets import build_requests
from ffbuild.versions import ROOT


def workflow(name: str) -> dict:
    return yaml.load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"),
                     Loader=yaml.BaseLoader)


class WorkflowReleasePolicyTests(unittest.TestCase):
    def test_exactly_one_daily_schedule_and_friday_master(self):
        schedules = {}
        for file in (ROOT / ".github/workflows").glob("*.yml"):
            data = workflow(file.name)
            if "schedule" in data["on"]:
                schedules[file.name] = [row["cron"] for row in data["on"]["schedule"]]
        self.assertEqual({"auto-heal.yml": ["17,47 * * * *"],
                          "scan-updates.yml": ["0 6 * * *"],
                          "build-master.yml": ["0 6 * * 5"],
                          "dependency-submission.yml": ["0 6 * * 1"],
                          "retention-cleanup.yml": ["0 0 * * 0"]}, schedules)
        self.assertNotIn("schedule", workflow("build-all.yml")["on"])

    def test_retention_only_pushes_data_and_pages_follows_data_push(self):
        self.assertEqual({"cleanup"}, set(workflow("retention-cleanup.yml")["jobs"]))
        self.assertIn("data", workflow("pages.yml")["on"]["push"]["branches"])



    def test_no_workflow_builds_on_tag_push_or_direct_pr_merge_event(self):
        master = workflow("build-master.yml")
        self.assertEqual({"schedule", "workflow_dispatch"}, set(master["on"]))
        self.assertEqual("master", master["jobs"]["build"]["with"]["yaml"])
        self.assertEqual("./.github/workflows/build-release.yml", master["jobs"]["build"]["uses"])
        for file in (ROOT / ".github/workflows").glob("*.yml"):
            data = workflow(file.name)
            events = data["on"]
            body = file.read_text(encoding="utf-8")
            self.assertNotIn("tag-merged-pr", body, file.name)
            self.assertNotIn("release_trigger create-tag", body, file.name)
            if isinstance(events, dict):
                push = events.get("push") or {}
                if isinstance(push, dict) and "push" in events:
                    self.assertNotIn("tags", push, file.name)
                    self.assertTrue(push.get("branches"), file.name)
                for event in ("pull_request", "pull_request_target"):
                    config = events.get(event) or {}
                    if isinstance(config, dict):
                        self.assertNotIn("closed", config.get("types", []), file.name)
        self.assertFalse((ROOT / ".github/workflows/tag-version.yml").exists())

    def test_cli_cannot_create_prebuild_tag(self):
        from ffbuild import release_trigger
        from unittest.mock import patch
        from contextlib import redirect_stderr
        from io import StringIO
        with patch.object(release_trigger, "write_publication_tag") as create:
            for command in ("create-tag", "tag-merged-pr"):
                with redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit) as error:
                    release_trigger.main([command])
                self.assertEqual(2, error.exception.code)
                self.assertIn("invalid choice", stderr.getvalue())
            create.assert_not_called()


if __name__ == "__main__":
    unittest.main()

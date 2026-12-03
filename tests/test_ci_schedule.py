"""Production scheduling and trigger boundaries."""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

from ffbuild.native_abi import build_requests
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
        self.assertEqual({"scan-updates.yml": ["0 6 * * *"],
                          "build-master.yml": ["0 6 * * 5"],
                          "dependency-submission.yml": ["0 6 * * 1"],
                          "retention-cleanup.yml": ["0 0 * * 0"]}, schedules)
        self.assertNotIn("schedule", workflow("build-all.yml")["on"])

    def test_retention_only_pushes_data_and_pages_follows_data_push(self):
        self.assertEqual({"cleanup"}, set(workflow("retention-cleanup.yml")["jobs"]))
        self.assertIn("data", workflow("pages.yml")["on"]["push"]["branches"])

    def test_build_all_native_matrix_and_separate_pr_validation(self):
        ci = workflow("build-all.yml")
        self.assertEqual({"push", "workflow_dispatch"}, set(ci["on"]))
        self.assertEqual({"parallel"}, set(ci["on"]["workflow_dispatch"]["inputs"]))
        self.assertEqual("number", ci["on"]["workflow_dispatch"]["inputs"]["parallel"]["type"])
        self.assertEqual("0", ci["on"]["workflow_dispatch"]["inputs"]["parallel"]["default"])
        self.assertEqual({"validate", "scan", "seed-setup", "build"}, set(ci["jobs"]))
        self.assertEqual("windows-2022", ci["jobs"]["validate"]["runs-on"])
        self.assertEqual(ci["jobs"]["scan"]["if"], ci["jobs"]["validate"]["if"])
        self.assertIn("python -m unittest discover -s tests", [s.get("run") for s in ci["jobs"]["validate"]["steps"]])
        self.assertEqual(["scan", "validate"], ci["jobs"]["seed-setup"]["needs"])
        build = ci["jobs"]["build"]
        self.assertEqual(["scan", "seed-setup"], build["needs"])
        self.assertEqual("./.github/workflows/seed-setup.yml", ci["jobs"]["seed-setup"]["uses"])
        self.assertEqual("./.github/workflows/build-release.yml", build["uses"])
        self.assertEqual({"yaml": "${{ matrix.version }}", "shared_seed_attempt": "${{ needs.seed-setup.outputs.attempt }}",
                          "shared_download_key": "${{ needs.seed-setup.outputs.download_key }}",
                          "dry_run": "${{ github.ref != 'refs/heads/main' }}",
                          "skip_publish": "${{ github.ref != 'refs/heads/main' }}"}, build["with"])
        self.assertEqual("inherit", build["secrets"])
        self.assertEqual("false", build["strategy"]["fail-fast"])
        self.assertEqual("${{ fromJSON(needs.scan.outputs.parallel) }}", build["strategy"]["max-parallel"])
        self.assertEqual("${{ steps.scan.outputs.parallel }}", ci["jobs"]["scan"]["outputs"]["parallel"])
        self.assertIn("release_trigger maintained", str(ci["jobs"]["scan"]["steps"]))
        seed = workflow("seed-setup.yml")
        self.assertEqual(["plan", "download"], seed["jobs"]["prepare"]["needs"])
        self.assertEqual("./.github/actions/seed-prepare", seed["jobs"]["prepare"]["steps"][-1]["uses"])
        self.assertEqual("global", seed["jobs"]["prepare"]["steps"][-1]["with"]["scope"])
        self.assertEqual("./.github/actions/seed-download", seed["jobs"]["download"]["steps"][-1]["uses"])
        self.assertNotIn("max-parallel", seed["jobs"]["prepare"]["strategy"])
        release = workflow("build-release.yml")
        self.assertIn("shared_seed_attempt == ''", release["jobs"]["download"]["if"])
        self.assertIn("needs.download.result == 'skipped'", release["jobs"]["build"]["if"])
        triplet = workflow("build-triplet.yml")
        self.assertIn("shared_seed_attempt == ''", triplet["jobs"]["prepare"]["if"])
        self.assertIn("needs.prepare.result == 'skipped'", triplet["jobs"]["build"]["if"])
        self.assertEqual("${{ inputs.shared_seed_attempt }}", release["jobs"]["build"]["with"]["base_seed_attempt"])
        self.assertEqual("${{ inputs.base_seed_attempt }}", triplet["jobs"]["prepare"]["steps"][-1]["with"]["base_seed_attempt"])
        prepare = yaml.load((ROOT / ".github/actions/seed-prepare/action.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["runs"]["steps"]
        base = next(s for s in prepare if s.get("name") == "Restore global Seed for version-local dependency additions")
        self.assertEqual("ffbuild-seed-global-a${{ inputs.base_seed_attempt }}-${{ inputs.triplet }}", base["with"]["name"])
        self.assertLess(prepare.index(base), next(i for i, s in enumerate(prepare) if s.get("id") == "prepare-cache"))

        self.assertEqual("./.github/actions/seed-plan", seed["jobs"]["plan"]["steps"][-1]["uses"])
        self.assertEqual("./.github/actions/seed-download", release["jobs"]["download"]["steps"][-1]["uses"])
        self.assertEqual("./.github/actions/seed-prepare", triplet["jobs"]["prepare"]["steps"][-1]["uses"])
        for kind in ("plan", "download", "prepare"):
            action = yaml.load((ROOT / f".github/actions/seed-{kind}/action.yml").read_text(encoding="utf-8"),
                               Loader=yaml.BaseLoader)
            self.assertEqual("composite", action["runs"]["using"])
            self.assertTrue(all(step.get("shell") == "pwsh" for step in action["runs"]["steps"] if "run" in step))
        for kind in ("download", "prepare"):
            self.assertFalse((ROOT / f".github/workflows/seed-{kind}.yml").exists())

        validate = workflow("validate.yml")
        self.assertEqual({"pull_request"}, set(validate["on"]))
        self.assertEqual({"opened", "synchronize", "reopened", "labeled", "unlabeled"},
                         set(validate["on"]["pull_request"]["types"]))
        self.assertEqual("ffbuild-validate-pr-${{ github.event.pull_request.number }}", validate["concurrency"]["group"])
        self.assertEqual("true", validate["concurrency"]["cancel-in-progress"])
        scope = next(step for step in validate["jobs"]["validate"]["steps"] if step.get("id") == "scope")
        self.assertEqual("bash", scope["shell"])
        self.assertIn("release_trigger pr-gate", str(validate["jobs"]["validate"]["steps"]))
        self.assertEqual("validate", validate["jobs"]["build"]["needs"])
        self.assertEqual("true", validate["jobs"]["build"]["with"]["dry_run"])
        self.assertEqual("true", validate["jobs"]["build"]["with"]["skip_publish"])
        self.assertNotIn("secrets", validate["jobs"]["build"])
        self.assertEqual(["validate","build"], validate["jobs"]["all-checks-passed"]["needs"])
        submission = workflow("dependency-submission.yml")
        self.assertEqual(["main"], submission["on"]["push"]["branches"])
        self.assertIn("ports/**", submission["on"]["push"]["paths"])
        self.assertIn("ffmpeg/**", submission["on"]["push"]["paths"])
        self.assertIn("submit-dependencies", str(submission["jobs"]["submit"]["steps"]))
        self.assertNotIn("ffvcpkg install", str(submission["jobs"]["submit"]["steps"]))

    def test_production_build_requires_dispatch_and_single_version(self):
        ci = workflow("build-release.yml")
        self.assertEqual({"workflow_dispatch", "workflow_call"}, set(ci["on"]))
        self.assertEqual({"yaml", "dry_run", "target_arch", "target_license", "force"},
                         set(ci["on"]["workflow_dispatch"]["inputs"]))
        self.assertEqual("false", ci["on"]["workflow_dispatch"]["inputs"]["dry_run"]["default"])
        self.assertEqual("true", ci["on"]["workflow_dispatch"]["inputs"]["yaml"]["required"])
        self.assertEqual("select", ci["jobs"]["plan"]["needs"])
        self.assertIn("release_trigger build-gate", str(ci["jobs"]["select"]["steps"]))
        condition = ci["jobs"]["publish"]["if"]
        self.assertIn("needs.select.outputs.production == 'true'", condition)
        self.assertIn("needs.build.result == 'success'", condition)
        self.assertNotIn("build-extra", ci["jobs"])
        self.assertNotIn("!inputs.force", condition)
        self.assertIn("ffbuild.ci plan", str(ci["jobs"]["plan"]["steps"]))
        requests, blocked = build_requests(version="8.1.3", release_date="2026-11-25")
        self.assertFalse(blocked)
        from ffbuild.targets import load_targets
        self.assertEqual(len(load_targets()), len(requests))
        self.assertEqual({"8.1.3"}, {row["yaml"] for row in requests})
        self.assertEqual({"2026-11-25"}, {row["release_date"] for row in requests})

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

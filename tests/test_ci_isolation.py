"""Ensure unprivileged PR validation cannot publish or mutate production refs."""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

from ffbuild.versions import ROOT


def workflow(filename: str) -> dict:
    return yaml.load(
        (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )


class IsolatedE2ETests(unittest.TestCase):
    def test_only_dry_run_controls_publication_mode(self):
        nested = workflow("build-release.yml")
        primary = workflow("build-all.yml")
        inputs = {"yaml","dry_run","target_arch","target_license","force"}
        for event in ("workflow_call","workflow_dispatch"):
            self.assertEqual(inputs,set(nested["on"][event]["inputs"]))
        self.assertEqual("false",nested["on"]["workflow_dispatch"]["inputs"]["dry_run"]["default"])
        self.assertEqual({"parallel"},set(primary["on"]["workflow_dispatch"]["inputs"]))
        self.assertEqual({"dry_run":"${{ github.ref != 'refs/heads/main' }}"},
                         primary["jobs"]["build"]["with"])
        self.assertEqual({"dry_run":"true"},workflow("validate.yml")["jobs"]["build"]["with"])

    def test_native_workflow_run_subscription_matches_registered_workflows(self):
        from ffbuild.github import PRODUCTION_WORKFLOWS, VALIDATE_WORKFLOW
        names=[workflow(Path(p).name)["name"] for p in (*PRODUCTION_WORKFLOWS,VALIDATE_WORKFLOW)]
        self.assertEqual(names,workflow("auto-heal.yml")["on"]["workflow_run"]["workflows"])

    def test_one_shared_plan_seed_build_graph(self):
        primary=workflow("build-all.yml")
        self.assertEqual({"build"},set(primary["jobs"]))
        self.assertEqual("./.github/workflows/build-release.yml",primary["jobs"]["build"]["uses"])
        shared=workflow("build-release.yml")
        self.assertEqual({"plan","seed","build"},set(shared["jobs"]))
        self.assertEqual(["plan","seed"],shared["jobs"]["build"]["needs"])
        self.assertEqual("${{ fromJSON(needs.plan.outputs.parallel) }}",
                         shared["jobs"]["build"]["strategy"]["max-parallel"])
        self.assertNotIn("needs.seed.result",shared["jobs"]["build"]["if"])

    def test_worker_consumes_cache_prefixes_without_reconstructing_keys(self):
        shared=workflow("build-release.yml")
        worker=workflow("build-version.yml")
        self.assertNotIn("download_prefix",shared["jobs"]["build"]["with"])
        self.assertNotIn("download_key",worker["on"]["workflow_call"]["inputs"])
        steps=worker["jobs"]["build"]["steps"]
        target=next(i for i,s in enumerate(steps) if s.get("id")=="target")
        self.assertEqual("python -m ffbuild.ci worker-context",steps[target]["run"])
        restores=[s["with"] for s in steps[target+1:] if s.get("uses","").startswith("actions/cache/restore@")]
        self.assertEqual(["${{ steps.target.outputs.download_prefix }}","${{ steps.target.outputs.seed_prefix }}"],
                         [s["restore-keys"] for s in restores])
        self.assertNotIn("FFBUILD_JOB",worker["jobs"]["build"].get("env",{}))

    def test_build_packages_and_tests_before_upload(self):
        from ffbuild.acceptance import SDK_REPORT_FILES
        steps = workflow("build-version.yml")["jobs"]["build"]["steps"]
        ids = [s.get("id") for s in steps]
        self.assertLess(ids.index("native-build"),ids.index("worker-package"))
        self.assertLess(ids.index("worker-package"),ids.index("distribution"))
        self.assertLess(ids.index("distribution"),ids.index("record-acceptance"))
        self.assertLess(ids.index("record-acceptance"),ids.index("upload-acceptance"))
        package = steps[ids.index("worker-package")]
        self.assertEqual("python -m ffbuild.ci worker-package",package["run"])
        self.assertNotIn("if",package)
        upload, = (s for s in steps if s.get("name")=="Upload SDK failure reports")
        self.assertEqual(set(SDK_REPORT_FILES.values()),set(upload["with"]["path"].split()))
        self.assertIn("failure()",upload["if"])
        self.assertGreater(steps.index(upload),ids.index("upload-acceptance"))

    def test_publish_requires_explicitly_enabled_and_not_ci_ref(self):
        ci = workflow("build-version.yml")
        gate = ci["jobs"]["publish"]["if"]
        for condition in ("!inputs.dry_run", "fromJSON(inputs.planned).production"):
            self.assertIn(condition, gate)
        self.assertIn("needs.build.result == 'success'", gate)
        # GitHub rejects reusable workflow permission escalation at startup,
        # even when the privileged job is guarded with if: false.
        self.assertEqual("read", ci["jobs"]["publish"]["permissions"]["contents"])

    def test_build_all_dispatch_is_read_only_outside_main_but_keeps_packaging(self):
        primary = workflow("build-all.yml")
        self.assertEqual(["main"], primary["on"]["push"]["branches"])
        self.assertIn("github.event_name == 'push'", primary["jobs"]["build"]["if"])
        self.assertIn("github.ref_type == 'branch'", primary["jobs"]["build"]["if"])
        args = primary["jobs"]["build"]["with"]
        self.assertEqual("${{ github.ref != 'refs/heads/main' }}", args["dry_run"])
        nested = workflow("build-release.yml")
        for name in ("publish",):
            condition = workflow("build-version.yml")["jobs"][name]["if"]
            self.assertIn("github.ref == 'refs/heads/main'", condition)
            self.assertIn("!inputs.dry_run", condition)
        self.assertIn("inputs.dry_run", next(step for step in nested["jobs"]["plan"]["steps"]
                      if step.get("id") == "plan")["env"]["VALIDATION_ONLY"])

    def test_branch_push_cannot_bypass_build_gate(self):
        nested = workflow("build-release.yml")
        self.assertIn("inputs.yaml", workflow("build-version.yml")["concurrency"]["group"])
        self.assertEqual({"yaml", "dry_run", "force", "target_arch", "target_license"},
                         set(nested["on"]["workflow_call"]["inputs"]))
        self.assertNotIn("push", nested["on"])
        from ffbuild.release_trigger import build_gate
        with self.assertRaisesRegex(ValueError, "Unauthorized native build event"):
            build_gate({}, {"GITHUB_REF":"refs/heads/ci/e2e-test",
                            "GITHUB_EVENT_NAME":"push","TARGET_VERSION":"8.1.3",
                            "GITHUB_REPOSITORY":"test/repo",
                            "GITHUB_WORKFLOW_REF":"test/repo/.github/workflows/build-release.yml@refs/heads/ci/e2e-test",
                            "VALIDATION_ONLY":"true"})


if __name__ == "__main__":
    unittest.main()

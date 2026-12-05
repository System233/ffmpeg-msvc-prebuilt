"""Event gates, immutable tags and actual version-isolated Git candidates."""
from __future__ import annotations

import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from ffbuild import release_trigger as trigger, github
from ffbuild.identity import parse_tag
from ffbuild.autoheal.scope import check_pr, check_worktree
from ffbuild.identity import record_release_tag
from ffbuild import catalog

REPO = "example/ffmpeg"
SHA = "a" * 40


def pr(version="8.1.3", *, bot=True, kind="new", same_repo=True, labels=None):
    return {"number": 42, "user": {"login": github.BOT if bot else "human"},
            "head": {"ref": f"auto/ffmpeg-{version}" if kind == "new" else
                    f"autoheal/{version}/0123456789abcdef",
                    "repo": {"full_name": REPO if same_repo else "fork/ffmpeg"}, "sha": SHA},
            "base": {"ref": "main", "sha": "b"*40},
            "labels": [{"name": label} for label in (["version:"+version] if labels is None else labels)]}


class TriggerTests(unittest.TestCase):
    def test_only_authorized_bot_version_pr_compiles(self):
        self.assertEqual({"8.1.3":True}, github.automatic_pr(pr(), REPO))
        self.assertEqual({"master":False}, github.automatic_pr(pr("master", kind="repair"), REPO))
        for ordinary in (pr(bot=False), pr(same_repo=False)):
            self.assertEqual({"versions": ""}, trigger.pr_gate({"pull_request": ordinary}, REPO))
        self.assertEqual({"versions": ""}, trigger.pr_gate({}, REPO))
        for labels in ([], ["version:7.1"], ["version:8.1.3", "version:7.1"]):
            with self.assertRaises(ValueError):
                github.automatic_pr(pr(labels=labels), REPO)

    def test_batch_pr_requires_exact_unique_stable_version_labels(self):
        proposal=pr(kind="repair",labels=["version:8.1.3","version:7.1.5"])
        proposal["head"]["ref"]="autoheal/batch/0123456789abcdef"
        self.assertEqual({"7.1.5":False,"8.1.3":False},github.automatic_pr(proposal,REPO))
        for labels in ([],["version:master","version:7.1.5"],["version:8.1.3","version:8.1.3"]):
            proposal["labels"]=[{"name":v} for v in labels]
            with self.assertRaises(ValueError):
                github.automatic_pr(proposal,REPO)

    def test_tag_date_is_pinned_and_same_day_retry_preserves_asset_date(self):
        for tag in ("ffmpeg-8.1.3-261125", "ffmpeg-8.1.3-261125R2", "ffmpeg-8.1.3-261125R10"):
            self.assertEqual(("8.1.3", "2026-11-25"), parse_tag(tag))
            row = {"version": "8.1.3", "release_date": "2026-11-25", "publication_tag": tag}
            self.assertEqual(tag, record_release_tag(row))
        for invalid in ("ffmpeg-8.1.3", "ffmpeg-master-261132", "ffmpeg-8.1.3-261125R1",
                        "ffmpeg-8.1.3-261125-r2", "ffmpeg-8.1.3-261125R02", "ffmpeg-8.1.3-261125-2", "ffmpeg-8.1.3-261125.2", "ffmpeg-8.1.3-261125r2", "ffmpeg-8.1.3-261125-R2", "ffmpeg-8.1.3-261125-extra"):
            with self.assertRaises(ValueError):
                parse_tag(invalid)

    def test_upstream_discovery_does_not_backfill_old_versions(self):
        from ffbuild.updates import select_new_versions
        upstream = {(4,4,3),(4,4,8),(4,4,9),(8,1,1),(8,1,3),(8,1,4),
                    (8,2,1),(9,0,2),(9,0,3),(9,1,1),(9,2,0),(9,2,1),(7,1,99)}
        self.assertEqual(["4.4.9", "8.2.1", "9.1.1", "9.2.1"],
                         select_new_versions(upstream, ["4.4.8","8.1.3","9.0.2","9.1"]))
        self.assertEqual(["9.1.2","9.2.1"],select_new_versions({(9,1,2),(9,2,1)},["9.2"]))

    def test_catalog_preserves_same_day_retry_tag_and_reuse_identity(self):
        from ffbuild.identity import archive_name, variant_name
        from ffbuild.state import PublishedState
        row = {"version":"8.1.3", "channel":"release", "release_date":"2026-11-25",
               "triplet":"x64-windows","linkage":"static","license":"lgpl",
               "recipe_hash":"c"*64,"source_pin":{"repository":"ffmpeg/ffmpeg","ref":"n8.1.3","sha512":"d"*128},"package_format":1,"expected_variants":1,
               "publication_tag":"ffmpeg-8.1.3-261125R2"}
        row["variant_id"] = variant_name(row["version"],0,row["triplet"],row["linkage"],row["license"],recipe_hash=row["recipe_hash"])
        row["assets"]={"binary":{"file":archive_name(row),"size":123,"digest":"sha256:"+"d"*64}}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            catalog.register_release(root,[row])
            stored=PublishedState(directory=root).find_build(row)
            self.assertEqual(row["publication_tag"],record_release_tag(stored))
            self.assertEqual(row["assets"],stored["assets"])

    def test_non_tag_cannot_call_production_engine(self):
        env = {"GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "push",
               "TARGET_VERSION": "8.1.3", "GITHUB_REPOSITORY":REPO,
               "GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/build-release.yml@refs/heads/main"}
        with self.assertRaises(ValueError):
            trigger.build_gate({}, env)
        with self.assertRaises(ValueError):
            trigger.build_gate({}, dict(env, VALIDATION_ONLY="true", SKIP_PUBLISH="true"))
        with self.assertRaises(ValueError):
            trigger.build_gate({"pull_request": pr(bot=False)},
                dict(env, GITHUB_EVENT_NAME="pull_request", GITHUB_REPOSITORY=REPO,
                     GITHUB_WORKFLOW_REF=REPO+"/.github/workflows/validate.yml@refs/pull/1/merge",
                     VALIDATION_ONLY="true", SKIP_PUBLISH="true"))
        isolated = dict(env, GITHUB_REF="refs/heads/ci/e2e-test",
                        VALIDATION_ONLY="true", SKIP_PUBLISH="true")
        with self.assertRaisesRegex(ValueError, "Unauthorized native build event"):
            trigger.build_gate({}, isolated)

    def test_dispatch_gate_requires_main_and_one_version_and_never_writes_tags(self):
        env = {"GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
               "TARGET_VERSION": "8.1.3", "GITHUB_SHA": SHA, "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_REPOSITORY":REPO,"GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/build-release.yml@refs/heads/main"}
        payload = {"inputs": {"yaml": "8.1.3"}}
        with patch.object(trigger, "git_text", return_value=SHA), patch.object(subprocess, "run"), patch.object(trigger, "write_publication_tag") as write:
            selected = trigger.build_gate(payload, env)
            self.assertEqual("true", selected["production"])
            self.assertEqual("8.1.3", selected["version"])
            for extra in ({"GITHUB_REF": "refs/tags/ffmpeg-8.1.3-261125"},
                          {"GITHUB_REF": "refs/heads/feature"}, {"GITHUB_EVENT_NAME": "push"},
                          {"TARGET_VERSION": "7.1"},
                          {"GITHUB_EVENT_NAME": "schedule"}):
                with self.assertRaises(ValueError):
                    trigger.build_gate(payload, dict(env, **extra))
            forced = trigger.build_gate(dict(inputs={"yaml":"8.1.3","force":"true"}), dict(env, REQUESTED_FORCE="true"))
            self.assertEqual("true", forced["production"])
            write.assert_not_called()

    def test_caller_path_is_repository_bound_and_display_name_is_irrelevant(self):
        from ffbuild import github
        env={"GITHUB_REPOSITORY":REPO,"GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/build-all.yml@refs/heads/main",
             "GITHUB_REF":"refs/heads/main","GITHUB_EVENT_NAME":"push","GITHUB_SHA":SHA,
             "GITHUB_WORKFLOW":"Renamed maintenance"}
        self.assertEqual(github.ALL_WORKFLOW,github.workflow_path(env))
        self.assertEqual(SHA,github.automatic_commit(env))
        for ref in ("", "foreign/repo/.github/workflows/build-all.yml@refs/heads/main",
                    REPO+"/.github/workflows/unknown.yml@refs/heads/main"):
            with self.assertRaises(ValueError):
                github.workflow_path(dict(env,GITHUB_WORKFLOW_REF=ref))

    def test_maintained_versions_keep_lts_after_new_minor(self):
        from ffbuild.versions import maintained_versions
        self.assertEqual(["4.4.8","7.1.5","7.2","9.1.2","9.2"],
            maintained_versions(["4.4.7","4.4.8","7.0.2","7.1.5","7.2","9.0.2","9.1","9.1.2","9.2","master"]))

    def test_maintenance_enumerates_without_dispatch(self):
        # Use a fixed source inventory, not the evolving repository versions.
        inventory = ["3.4.14", "4.4.8", "5.1.10", "6.1.6", "7.1.5", "7.1.6",
                     "8.1.3", "8.1.4", "9.1", "9.2"]
        env = {"GITHUB_EVENT_NAME":"push","GITHUB_REF":"refs/heads/main",
               "GITHUB_SHA":SHA,"GITHUB_REPOSITORY":REPO}
        payload = {"before":"b"*40,"after":SHA}
        with (patch.object(trigger,"git_text",return_value=SHA),
              patch.object(trigger,"main_head",return_value=SHA),
              patch("ffbuild.versions.versions", return_value=inventory),
              patch("ffbuild.versions.has_source", side_effect=lambda v, *, directory=None: v != "9.2"),
              patch.object(subprocess,"run") as dispatch):
            result=trigger.maintained_targets(payload,env)
            self.assertEqual(["3.4.14","4.4.8","5.1.10","6.1.6","7.1.6","8.1.4","9.1","master"],result)
            dispatch.assert_not_called()
        with self.assertRaises(ValueError):
            trigger.maintained_targets(payload,dict(env,GITHUB_REF="refs/heads/feature"))

    def test_manual_build_all_reuses_push_selection(self):
        env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
               "GITHUB_SHA": SHA, "GITHUB_REPOSITORY": REPO}
        payload = {"ref": "main", "inputs": {}}
        with (patch.object(trigger, "git_text", return_value=SHA),
              patch.object(trigger, "main_head", return_value=SHA),
              patch.object(subprocess, "run") as dispatch):
            versions = trigger.maintained_targets(payload, env)
            manual_calls = list(dispatch.call_args_list)
            dispatch.reset_mock()
            self.assertEqual(versions, trigger.maintained_targets(
                {"after": SHA}, dict(env, GITHUB_EVENT_NAME="push")))
            self.assertEqual(manual_calls, dispatch.call_args_list)
            self.assertEqual([], manual_calls)
            self.assertIn("master", versions)

    def test_maintained_matrix_parallel_defaults_to_all_selected_versions(self):
        env = {"GITHUB_EVENT_NAME": "workflow_dispatch"}
        versions = ["3.4.14", "4.4.8", "master"]
        with patch.object(trigger, "maintained_targets", return_value=versions):
            for raw, expected in (({}, 3), ({"parallel": "0"}, 3),
                                  ({"parallel": "1"}, 1), ({"parallel": 2}, 2),
                                  ({"parallel": "20"}, 3)):
                with self.subTest(inputs=raw):
                    result = trigger.maintained_matrix({"inputs": raw}, env)
                    self.assertEqual(versions, json.loads(result["versions"]))
                    self.assertEqual(str(expected), result["parallel"])
            for invalid in ("-1", "1.5", "abc", "", True, None):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "non-negative integer"):
                    trigger.maintained_matrix({"inputs": {"parallel": invalid}}, env)
            self.assertEqual("3", trigger.maintained_matrix(
                {"inputs": {"parallel": "1"}}, {"GITHUB_EVENT_NAME": "push"})["parallel"])
        with patch.object(trigger, "maintained_targets", return_value=[]):
            self.assertEqual({"versions": "[]", "parallel": "1"}, trigger.maintained_matrix({}, env))

    def test_maintained_cli_writes_valid_github_outputs(self):
        versions = ["3.4.14", "4.4.8", "master"]
        cases = (
            ("push", {"after": SHA}, SHA, 3),
            ("workflow_dispatch", {}, SHA, 3),
            ("workflow_dispatch", {"inputs": {"parallel": "0"}}, SHA, 3),
            ("workflow_dispatch", {"inputs": {"parallel": "2"}}, SHA, 2),
            ("workflow_dispatch", {"inputs": {"parallel": "20"}}, SHA, 3),
            ("push", {"after": SHA}, "b"*40, 1),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            event_file = root / "event.json"
            output_file = root / "github-output"
            for event_name, payload, head, expected in cases:
                with self.subTest(event=event_name, payload=payload, head=head):
                    event_file.write_text(json.dumps(payload), encoding="utf-8")
                    output_file.unlink(missing_ok=True)
                    env = {"GITHUB_EVENT_NAME": event_name, "GITHUB_REF": "refs/heads/main",
                           "GITHUB_SHA": SHA, "GITHUB_EVENT_PATH": str(event_file),
                           "GITHUB_OUTPUT": str(output_file)}
                    with (patch.dict(os.environ, env),
                          patch.object(trigger, "git_text", return_value=SHA),
                          patch.object(trigger, "main_head", return_value=head),
                          patch.object(trigger, "maintained_stable_versions", return_value=versions[:-1])):
                        trigger.main(["maintained", "--github-output"])
                    selected = versions if head == SHA else []
                    self.assertEqual(
                        {"versions": json.dumps(selected, separators=(",", ":")), "parallel": str(expected)},
                        dict(line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines()))

    def test_build_all_dispatch_rejects_wrong_event_or_checkout_and_skips_stale_main(self):
        env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
               "GITHUB_SHA": SHA}
        with (patch.object(trigger, "git_text", return_value=SHA) as checkout,
              patch.object(trigger, "main_head", return_value="b"*40),
              patch.object(subprocess, "run") as dispatch):
            self.assertEqual([], trigger.maintained_targets({}, env))
            for change in ({"GITHUB_EVENT_NAME": "pull_request"},
                           {"GITHUB_REF": "refs/heads/feature", "GITHUB_EVENT_NAME": "push"},
                           {"GITHUB_REF": "refs/tags/example"}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    trigger.maintained_targets({}, dict(env, **change))
            with self.assertRaises(ValueError):
                trigger.maintained_targets({"after": "c"*40}, dict(env, GITHUB_EVENT_NAME="push"))
            checkout.return_value = "c"*40
            with self.assertRaises(ValueError):
                trigger.maintained_targets({}, env)
            dispatch.assert_not_called()

    def test_branch_build_all_is_full_validation_of_the_dispatched_checkout(self):
        env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/ci/test",
               "GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/build-all.yml@refs/heads/main","GITHUB_REPOSITORY":REPO, "GITHUB_SHA": SHA, "TARGET_VERSION": "8.1.3",
               "VALIDATION_ONLY": "true", "SKIP_PUBLISH": "true"}
        payload = {"ref": "ci/test", "inputs": {"parallel": "2"}}
        pin = {"ref": "n9.2-dev-1-gabcdef0", "commit": "b"*40, "sha512": "c"*128}
        with (patch.object(trigger, "git_text", return_value=SHA) as checkout,
              patch.object(trigger, "main_head", side_effect=AssertionError("not main")),
              patch.object(trigger, "maintained_stable_versions", return_value=["8.1.3"]),
              patch.object(trigger, "prior_source_pin") as prior,
              patch.object(subprocess, "run") as run,
              patch("ffbuild.master.master_metadata", return_value=pin) as upstream):
            self.assertEqual(["8.1.3", "master"], trigger.maintained_targets(payload, env))
            result = trigger.build_gate(payload, env)
            self.assertEqual("false", result["production"])
            self.assertEqual("8.1.3", result["version"])
            master = trigger.build_gate(payload, dict(env, TARGET_VERSION="master"))
            self.assertEqual("false", master["production"])
            self.assertEqual(pin["commit"], master["commit"])
            for change in ({"VALIDATION_ONLY": "false"}, {"SKIP_PUBLISH": "false"},
                           {"GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/untrusted.yml@refs/heads/main"}, {"TARGET_VERSION": "8.0.1"},
                           {"TARGET_ARCH": "x64-windows"}, {"TARGET_LICENSE": "lgpl"},
                           {"SKIP_RELEASE": "true"}, {"GITHUB_EVENT_NAME": "push"},
                           {"GITHUB_REF": "refs/tags/test"}, {"GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/build-release.yml@refs/heads/main","GITHUB_REPOSITORY":REPO}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    trigger.build_gate(payload, dict(env, **change))
            checkout.return_value = "d"*40
            with self.assertRaisesRegex(ValueError, "Checkout differs"):
                trigger.build_gate(payload, env)
            with self.assertRaisesRegex(ValueError, "checkout differs"):
                trigger.maintained_targets(payload, env)
            run.assert_not_called()
            prior.assert_not_called()
            upstream.assert_called_once()

    def test_branch_single_version_dispatch_is_validation_only(self):
        env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/ci/test",
               "GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/build-release.yml@refs/heads/main","GITHUB_REPOSITORY":REPO, "GITHUB_SHA": SHA, "TARGET_VERSION": "4.4.8",
               "VALIDATION_ONLY": "true", "SKIP_PUBLISH": "true"}
        payload = {"inputs": {"yaml": "4.4.8", "dry_run": "true"}}
        with (patch.object(trigger, "git_text", return_value=SHA) as checkout,
              patch.object(subprocess, "run") as run,
              patch.object(trigger, "prior_source_pin") as prior,
              patch.object(trigger, "write_publication_tag") as write):
            selected = trigger.build_gate(payload, env)
            self.assertEqual("false", selected["production"])
            self.assertEqual("4.4.8", selected["version"])
            for change in ({"VALIDATION_ONLY": "false"}, {"SKIP_PUBLISH": "false"},
                           {"GITHUB_REF": "refs/tags/test"}, {"GITHUB_EVENT_NAME": "push"},
                           {"GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/untrusted.yml@refs/heads/main"}, {"TARGET_VERSION": "9.1"},
                           {"TARGET_ARCH": "x64-windows"}, {"TARGET_LICENSE": "lgpl"}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    trigger.build_gate(payload, dict(env, **change))
            with self.assertRaisesRegex(ValueError, "Validation scope differs"):
                trigger.build_gate({"inputs": {"yaml": "4.4.8", "dry_run": "false"}}, env)
            checkout.return_value = "b"*40
            with self.assertRaisesRegex(ValueError, "Checkout differs"):
                trigger.build_gate(payload, env)
            run.assert_not_called()
            prior.assert_not_called()
            write.assert_not_called()

    def test_automatic_master_defers_source_lookup_until_native_abi_scan(self):
        env={"GITHUB_REF":"refs/heads/main","GITHUB_EVENT_NAME":"workflow_dispatch",
             "TARGET_VERSION":"master","GITHUB_SHA":SHA,"GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/build-all.yml@refs/heads/main","GITHUB_REPOSITORY":REPO}
        payload={"inputs":{"yaml":"master","automatic":SHA}}
        pin={"version":"master","date":"2026-11-25","production":"true",
             "ref":"n9.1-123-gabcdef0","commit":"b"*40,"sha512":"c"*128}
        with (patch.object(trigger,"git_text",return_value=SHA),patch.object(subprocess,"run"),
              patch.object(trigger,"main_head",return_value=SHA),
              patch("ffbuild.master.master_metadata") as upstream,
              patch.object(trigger,"prior_source_pin",return_value=None) as prior):
            selected=trigger.build_gate(payload,env)
            self.assertEqual("true",selected["production"])
            self.assertEqual(("","",""),tuple(selected[k] for k in ("ref","commit","sha512")))
            upstream.assert_not_called()
            prior.return_value=pin
            self.assertEqual(pin,trigger.build_gate(payload,env))
            upstream.assert_not_called()
            with self.assertRaises(ValueError):
                trigger.build_gate({},dict(env,GITHUB_EVENT_NAME="push"))
            with patch.object(trigger,"main_head",return_value="b"*40):
                self.assertEqual("",trigger.build_gate(payload,env)["version"])

    def test_automatic_publication_skips_superseded_only(self):
        with (patch.object(trigger,"main_head",return_value=SHA),
              patch.object(trigger,"git_text") as git,
              patch.object(trigger,"maintained_stable_versions",return_value=["8.1.3"])):
            self.assertFalse(trigger.automatic_publication_allowed("8.0.1",SHA))
            self.assertTrue(trigger.automatic_publication_allowed("8.1.3",SHA))
            self.assertTrue(trigger.automatic_publication_allowed("8.0.1",""))
            self.assertEqual(2,git.call_count)
        self.assertTrue(trigger.automatic_publication_allowed("master",""))

    def test_queued_superseded_automatic_target_skips_only_automatic_build(self):
        env={"GITHUB_REF":"refs/heads/main","GITHUB_EVENT_NAME":"workflow_dispatch",
             "TARGET_VERSION":"8.0.1","GITHUB_SHA":SHA,"GITHUB_RUN_ATTEMPT":"1","GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/build-all.yml@refs/heads/main","GITHUB_REPOSITORY":REPO}
        with (patch.object(trigger,"git_text",return_value=SHA),patch.object(subprocess,"run"),
             patch.object(trigger,"main_head",return_value=SHA),
             patch.object(trigger,"maintained_stable_versions",return_value=["8.1.3"]),
             patch("ffbuild.master.master_metadata") as upstream):
            self.assertEqual("",trigger.build_gate({"inputs":{"yaml":"8.0.1","automatic":SHA}},env)["version"])
            self.assertEqual("8.0.1",trigger.build_gate({"inputs":{"yaml":"8.0.1"}},dict(env,GITHUB_WORKFLOW_REF=REPO+"/.github/workflows/build-release.yml@refs/heads/main"))["version"])
            upstream.assert_not_called()
        with (patch.object(trigger,"git_text",return_value=SHA), patch.object(subprocess,"run"),
              patch.object(trigger,"main_head",return_value="b"*40),
              patch.object(trigger,"maintained_stable_versions",return_value=["8.1.3"])):
            self.assertEqual("",trigger.build_gate({"inputs":{"yaml":"8.1.3","automatic":SHA}},
                dict(env,TARGET_VERSION="8.1.3"))["version"])

    def test_weekly_master_pins_source_without_tag(self):
        env = {"GITHUB_REF":"refs/heads/main","GITHUB_EVENT_NAME":"schedule","GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/build-master.yml@refs/heads/main","GITHUB_REPOSITORY":REPO,
               "TARGET_VERSION":"master","GITHUB_SHA":SHA,"GITHUB_RUN_ATTEMPT":"1"}
        pin = {"ref":"n9.1-123-gabcdef0","commit":"b"*40,"sha512":"c"*128}
        with patch.object(trigger,"git_text",return_value=SHA), patch.object(subprocess,"run"), patch("ffbuild.master.master_metadata",return_value=pin), patch.object(trigger,"write_publication_tag") as write:
            result=trigger.build_gate({},env)
            self.assertEqual("true",result["production"])
            self.assertEqual(pin["commit"],result["commit"])
            write.assert_not_called()

    def test_production_run_uses_exact_prior_master_pin(self):
        env={"GITHUB_REF":"refs/heads/main","GITHUB_EVENT_NAME":"schedule","GITHUB_WORKFLOW_REF":REPO+"/.github/workflows/build-master.yml@refs/heads/main","GITHUB_REPOSITORY":REPO,
             "TARGET_VERSION":"master","GITHUB_SHA":SHA,"GITHUB_RUN_ATTEMPT":"2"}
        prior={"version":"master","date":"2026-11-25","production":"true",
               "ref":"n9.1-123-gabcdef0","commit":"b"*40,"sha512":"c"*128}
        with patch.object(trigger,"git_text",return_value=SHA), patch.object(subprocess,"run"), patch.object(trigger,"prior_source_pin",return_value=prior), patch("ffbuild.master.master_metadata") as upstream:
            self.assertEqual(prior,trigger.build_gate({},env))
            upstream.assert_not_called()

    def test_production_request_is_bound_to_attempt_plan(self):
        from ffbuild.autoheal.collect import production_request
        request={"yaml":"master","date":"2026-11-25","production":True,
                 "repository_commit":SHA,"ref":"n9.1-123-gabcdef0","commit":"b"*40,"sha512":"c"*128}
        rows=[{"id":"fixture","yaml":"master","version":request["ref"].removeprefix("n"),"release_date":request["date"],
               "source_pin":{"repository":"ffmpeg/ffmpeg","ref":request["commit"],"sha512":request["sha512"]}}]
        run={"path":".github/workflows/build-master.yml","name":"Build Master","event":"schedule","head_branch":"main","head_sha":SHA}
        plan={"jobs":["fixture"],"required":rows,"reuse":[],"request":request}
        self.assertEqual(request,production_request(run,plan))
        self.assertIsNone(production_request(dict(run,event="push"),plan))
        self.assertEqual(request,production_request(dict(run,event="push",path=".github/workflows/build-all.yml",name="Build All"),plan))
        self.assertEqual(request,production_request(dict(run,name="Renamed workflow"),plan))
        self.assertIsNone(production_request(dict(run,path=".github/workflows/unknown.yml"),plan))
        self.assertIsNone(production_request(run,
            dict(plan,request=dict(request,yaml="9.1"),required=[dict(rows[0],yaml="9.1")])))
        self.assertIsNone(production_request(dict(run,head_sha="d"*40),plan))
        self.assertIsNone(production_request(run,dict(plan,required=[dict(rows[0],source_pin=dict(rows[0]["source_pin"],ref="e"*40))])))


    def test_same_day_publication_tag_allocates_read_only_and_resumes_exact_batch(self):
        calls = []
        batch = "d"*64
        def fake_git(_, *args, **kwargs):
            calls.append(args)
            if args[:2] == ("ls-remote", "origin") and args[2].endswith("261125"):
                return "b"*40+"\t"+args[2]
            return ""
        with patch.object(trigger,"git_text",side_effect=fake_git):
            self.assertEqual(("ffmpeg-8.1.3-261125R2",False),
                trigger.publication_tag_candidate("8.1.3","2026-11-25",SHA,batch))
        self.assertTrue(all(call[0] == "ls-remote" for call in calls))
        ref="refs/tags/ffmpeg-8.1.3-261125"
        def existing(_, *args,**kwargs):
            if args[0]=="ls-remote":
                return "b"*40+"\t"+ref+"\n"+SHA+"\t"+ref+"^{}"
            if args[0]=="for-each-ref":
                return json.dumps({"batch":batch,"repository_commit":SHA})
            return ""
        with patch.object(trigger,"git_text",side_effect=existing):
            self.assertEqual(("ffmpeg-8.1.3-261125",True),
                trigger.publication_tag_candidate("8.1.3","2026-11-25",SHA,batch))


class ScopeGitTests(unittest.TestCase):
    MASTER_SOURCE = {"method":"git","repo":"ffmpeg/ffmpeg","ref":"${FFMPEG_REF}","head_ref":"master"}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.invalid")
        self.write("ffmpeg/base.yaml", {"patches": [], "build": {"options": "base"}})
        self.write("ffmpeg/8.1.yaml", {"extends": "base", "patches": []})
        for version in ("8.1.1", "8.1.2", "8.1.3"):
            self.write(f"ffmpeg/{version}.yaml", self.config(version))
        self.write("ffmpeg/master.yaml", {"extends": "base", "source": self.MASTER_SOURCE})
        self.write("patches/8.x/shared.patch", "old patch\n")
        self.base = self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], text=True).strip()

    def write(self,path,value):
        p=self.root/path
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(value if isinstance(value,str) else yaml.safe_dump(value),encoding="utf-8")

    def config(self, version, **extra):
        return {"extends":".".join(version.split(".")[:2]), "source": {
            "method":"git", "repo":"ffmpeg/ffmpeg", "ref":"n"+version, "sha512":"a"*128}, **extra}

    def commit(self):
        self.git("add","-A")
        self.git("commit","-qm","candidate")
        return self.git("rev-parse","HEAD")

    def test_recipe_changes_are_version_scoped(self):
        from ffbuild.autoheal.scope import version_recipe_changed
        self.write("ffmpeg/8.1.2.yaml",self.config("8.1.2",patches=["8.x/shared.patch"]))
        stable=self.commit()
        self.assertFalse(version_recipe_changed("master",self.base,stable,self.root))
        self.assertFalse(version_recipe_changed("8.1.3",self.base,stable,self.root))
        self.assertTrue(version_recipe_changed("8.1.2",self.base,stable,self.root))
        self.write("patches/8.x/shared.patch","changed patch")
        patch_head=self.commit()
        self.assertTrue(version_recipe_changed("8.1.2",stable,patch_head,self.root))
        self.assertFalse(version_recipe_changed("8.1.3",stable,patch_head,self.root))
        self.write("ffmpeg/master.yaml",{"extends":"base","source":self.MASTER_SOURCE,"build":{"options":"fixed"}})
        master_head=self.commit()
        self.assertTrue(version_recipe_changed("master",patch_head,master_head,self.root))
        self.assertFalse(version_recipe_changed("8.1.3",patch_head,master_head,self.root))
        self.write("ffmpeg/base.yaml",{"patches":[],"build":{"options":"new"}})
        shared=self.commit()
        self.assertTrue(version_recipe_changed("8.1.3",master_head,shared,self.root))

    def test_maintained_release_selection_reads_exact_git_tree(self):
        import contextlib
        self.write("ffmpeg/8.1.2.yaml",self.config("8.1.2",build={"options":"stable fix"}))
        stable=self.commit()
        with contextlib.chdir(self.root):
            self.assertEqual(["8.1.3"],trigger.maintained_stable_versions(stable))

    def test_master_source_pin_is_runtime_only(self):
        from ffbuild.spec import read_spec
        for source in (
            dict(self.MASTER_SOURCE, ref="a"*40),
            dict(self.MASTER_SOURCE, ref="abcdef0"),
            dict(self.MASTER_SOURCE, ref="n9.1-123-gabcdef0"),
            dict(self.MASTER_SOURCE, head_ref="a"*40),
            dict(self.MASTER_SOURCE, sha512="b"*128),
            dict(self.MASTER_SOURCE, commit="abcdef0"),
            dict(self.MASTER_SOURCE, ref="master"),
        ):
            with self.subTest(source=source):
                self.write("ffmpeg/master.yaml", {"extends":"base", "source":source})
                with self.assertRaisesRegex(ValueError,"Master source"):
                    read_spec("master",directory=self.root/"ffmpeg")
                with self.assertRaisesRegex(ValueError,"Master source"):
                    check_worktree({"master":False},self.base,self.root)
        for key in ("FFMPEG_REF","FFMPEG_SHA512","FFMPEG_VERSION"):
            self.write("ffmpeg/master.yaml", {"extends":"base","source":self.MASTER_SOURCE,
                "build":{"cmake_defines":{key:"abcdef0"}}})
            with self.assertRaisesRegex(ValueError,"source pin"):
                check_worktree({"master":False},self.base,self.root)
        self.write("ffmpeg/master.yaml", {"extends":"base","source":self.MASTER_SOURCE,
            "build":{"options":"https://github.com/ffmpeg/ffmpeg/commit/"+"b"*40}})
        with self.assertRaisesRegex(ValueError,"commit hash"):
            check_worktree({"master":False},self.base,self.root)
        self.write("ffmpeg/master.yaml", {"extends":"base","source":self.MASTER_SOURCE,
            "build":{"options":"legitimate repair"}})
        self.assertEqual(["ffmpeg/master.yaml"],check_worktree({"master":False},self.base,self.root))
        head=self.commit()
        self.assertEqual(["ffmpeg/master.yaml"],check_pr({"master":False},self.base,head,self.root))

    def test_worktree_check_before_and_after_commit(self):
        self.write("ffmpeg/8.1.3.yaml", self.config("8.1.3", patches=["8.x/only-813.patch"]))
        self.write("patches/8.x/only-813.patch", "new patch\n")
        allowed = {"ffmpeg/8.1.3.yaml", "patches/8.x/only-813.patch"}
        self.assertEqual(allowed,set(check_worktree({"8.1.3":False}, self.base,self.root)))
        self.git("add","-A")
        self.assertEqual(allowed,set(check_worktree({"8.1.3":False}, self.base,self.root)))
        head=self.commit()
        self.assertEqual(allowed,set(check_pr({"8.1.3":False},self.base,head,self.root)))

    def test_existing_version_config_and_patch_cannot_change(self):
        self.write("ffmpeg/8.1.3.yaml",self.config("8.1.3",build={"options":"fixed"}))
        self.write("ffmpeg/8.1.2.yaml",self.config("8.1.2",build={"options":"bad"}))
        with self.assertRaisesRegex(ValueError,"Out of scope"):
            check_worktree({"8.1.3":False},self.base,self.root)
        self.git("restore","ffmpeg/8.1.2.yaml")
        self.write("patches/8.x/shared.patch","edited existing")
        with self.assertRaisesRegex(ValueError,"Out of scope"):
            check_worktree({"8.1.3":False},self.base,self.root)

    def test_implicit_family_inheritance_cannot_change_other_versions(self):
        # Even a target that is itself a family must not change children.
        self.write("ffmpeg/8.1.yaml",{"extends":"base","patches":[],"build":{"options":"bad"}})
        with self.assertRaises(ValueError):
            check_worktree({"8.1":False},self.base,self.root)
        self.git("restore","ffmpeg/8.1.yaml")
        self.write("ffmpeg/8.1.4.yaml",self.config("8.1.4"))
        head=self.commit()
        self.assertEqual(["ffmpeg/8.1.4.yaml"],check_pr({"8.1.4":True},self.base,head,self.root))

    def test_new_family_is_only_allowed_as_an_empty_new_template(self):
        self.write("ffmpeg/9.2.yaml",{"extends":"base","patches":[]})
        self.write("ffmpeg/9.2.1.yaml",self.config("9.2.1"))
        head=self.commit()
        self.assertEqual({"ffmpeg/9.2.yaml","ffmpeg/9.2.1.yaml"},
                         set(check_pr({"9.2.1":True},self.base,head,self.root)))
        self.write("ffmpeg/9.2.yaml",{"extends":"base","patches":[],"build":{"options":"bad"}})
        bad=self.commit()
        with self.assertRaisesRegex(ValueError,"empty"):
            check_pr({"9.2.1":True},self.base,bad,self.root)

    def test_staged_reversal_cannot_hide_unauthorized_change(self):
        self.write("ffmpeg/8.1.2.yaml",self.config("8.1.2",build={"options":"bad"}))
        self.git("add","ffmpeg/8.1.2.yaml")
        self.git("restore","--source",self.base,"--worktree","ffmpeg/8.1.2.yaml")
        self.write("ffmpeg/8.1.3.yaml",self.config("8.1.3",build={"options":"good"}))
        with self.assertRaisesRegex(ValueError,"Staged change hidden"):
            check_worktree({"8.1.3":False},self.base,self.root)

    def test_scope_rejects_untracked_script_and_source_change(self):
        self.write("ffmpeg/8.1.3.yaml",self.config("8.1.3",build={"options":"fixed"}))
        self.write("scripts/evil.py","unrelated\n")
        with self.assertRaisesRegex(ValueError,"Out of scope"):
            check_worktree({"8.1.3":False},self.base,self.root)
        (self.root/"scripts/evil.py").unlink()
        config=self.config("8.1.3")
        config["source"]["sha512"]="b"*128
        self.write("ffmpeg/8.1.3.yaml",config)
        with self.assertRaisesRegex(ValueError,"source identity"):
            check_worktree({"8.1.3":False},self.base,self.root)


if __name__ == "__main__":
    unittest.main()

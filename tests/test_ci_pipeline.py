"""Test the CI execution contract, independent of YAML command plumbing."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from ffbuild import ci
from ffbuild.native_abi import graph_digest


PIN = {"ref": "n9.2-dev-1-gabcdef0", "commit": "a"*40, "sha512": "b"*128}


class ReleasePlan(unittest.TestCase):
    def env(self, root, **updates):
        return dict({
            "TRIPLETS": "x64-windows arm64-windows", "LICENSES": "lgpl gpl",
            "LINKAGES": "shared static", "FFBUILD_VERSION": "8.1.3",
            "FFBUILD_DATE": "2026-11-28", "FFBUILD_PRODUCTION": "false",
            "FFBUILD_FORCE": "true", "FFBUILD_REF": "", "FFBUILD_COMMIT": "",
            "FFBUILD_SHA512": "", "FFBUILD_TARGET_ARCH": "x64-windows",
            "FFBUILD_TARGET_LICENSE": "lgpl", "GITHUB_SHA": "d"*40,
            "GITHUB_RUN_ATTEMPT": "2", "GITHUB_OUTPUT": str(root/"output"),
            "VCPKG_TAG": "2031.02.03", "CACHE_RECIPE": "c"*64,
            "FFBUILD_CACHE_DIR": "cache",
        }, **updates)

    @staticmethod
    def native(requests, **kwargs):
        return [dict(row, abi_hash=hashlib.sha256(row["package"].encode()).hexdigest(),
                     native_graph_sha256="e"*64,id=f"job-{index}") for index,row in enumerate(requests)]

    def test_one_complete_plan_binds_scope_pin_and_cache_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            env=self.env(root)
            with contextlib.chdir(root),patch.dict(os.environ,env,clear=True), \
                 patch("ffbuild.master.master_metadata",return_value=PIN) as master, \
                 patch("ffbuild.versions.generate_ports") as generate, \
                 patch("ffbuild.native_abi.scan_native_abis",side_effect=self.native), \
                 patch("ffbuild.catalog.validate_catalog") as catalog, \
                 patch("ffbuild.state.PublishedState.find_abi",side_effect=AssertionError("forced builds cannot read data")), \
                 patch.object(ci,"version_seed_plan",return_value=({"x64-windows":"a"*64,"arm64-windows":"b"*64},"f"*64)) as seed:
                result=ci.plan_release()
                master.assert_not_called()
                generate.assert_called_once_with(["8.1.3"], master=None)
                catalog.assert_not_called()
                self.assertEqual(("x64-windows",),seed.call_args.args[0])
                self.assertEqual(2,len(result["jobs"]))
                self.assertEqual(result,json.loads(Path("ffbuild-plan.json").read_text()))
                self.assertNotIn("seed_master",result["request"])
                self.assertEqual(2,result["request"]["plan_attempt"])
                self.assertEqual("f"*64,result["request"]["download_specs"])
                outputs=dict(line.split("=",1) for line in (root/"output").read_text().splitlines())
                prepare=json.loads(outputs["matrix"])
                self.assertEqual(result["jobs"],[job for group in prepare for job in group["jobs"]])
                self.assertEqual(1,len(prepare))
                self.assertEqual("x64-windows",prepare[0]["triplet"])
                self.assertEqual({"triplet","abi","seed_key","prefix","jobs"},set(prepare[0]))
                self.assertEqual("ffbuild-downloads-2031.02.03-",outputs["download_prefix"])
                self.assertEqual("ffbuild-seed-2031.02.03-x64-windows-"+"a"*64,prepare[0]["seed_key"])
                self.assertTrue(all("seed_key" not in j for j in result["jobs"]))
                self.assertEqual("ffbuild-downloads-2031.02.03-"+"f"*64+"-"+"c"*64,outputs["download_key"])
                self.assertNotIn("matrix",result)
                self.assertNotIn("seed_keys",result)
                self.assertNotIn("download_cache",result)
                self.assertEqual("2",outputs["plan_attempt"])
                self.assertNotIn("seed_keys",outputs)
                self.assertNotIn("download_specs",outputs)
                self.assertNotIn("count",outputs)
                self.assertNotIn("triplets",outputs)

    def test_architecture_groups_cover_every_requested_worker_once(self):
        keys = {triplet: char*64 for triplet,char in zip(
            ("arm-windows","arm64-windows","x86-windows","x64-windows"),"abcd")}
        for filtered in (False, True):
            with self.subTest(filtered=filtered), tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                env=self.env(root,TRIPLETS=" ".join(keys),FFBUILD_TARGET_ARCH="",
                             FFBUILD_TARGET_LICENSE="",FFBUILD_FORCE="false" if filtered else "true")
                state=Mock()
                state.find_abi.side_effect=lambda version,triplet,abi,**kw: (
                    {"published":True} if triplet in ("arm64-windows","x86-windows") or
                    (triplet=="x64-windows" and abi in {
                        hashlib.sha256(p.encode()).hexdigest() for p in
                        ("ffmpeg[all-gpl]","ffmpeg[all-gpl,static]")}) else None)
                with contextlib.chdir(root),patch.dict(os.environ,env,clear=True), \
                     patch("ffbuild.master.master_metadata",return_value=PIN), \
                     patch("ffbuild.versions.generate_ports"), \
                     patch("ffbuild.native_abi.scan_native_abis",side_effect=self.native), \
                     patch.object(ci,"patch_arm_sdk"), \
                     patch("ffbuild.state.PublishedState",return_value=state), \
                     patch.object(ci,"version_seed_plan",return_value=(keys,"f"*64)):
                    result=ci.plan_release()
                groups=json.loads(dict(line.split("=",1) for line in (root/"output").read_text().splitlines())["matrix"])
                expected={job["id"]:job for job in result["jobs"]}
                flattened=[job for group in groups for job in group["jobs"]]
                self.assertEqual(len(expected),len(flattened))
                self.assertEqual(expected,{job["id"]:job for job in flattened})
                self.assertEqual({"arm-windows","x64-windows"} if filtered else set(keys),
                                 {group["triplet"] for group in groups})
                for group in groups:
                    self.assertTrue(group["jobs"])
                    self.assertEqual({group["triplet"]},{job["triplet"] for job in group["jobs"]})
                    self.assertEqual(keys[group["triplet"]],group["abi"])
                self.assertEqual(6 if filtered else 16,len(flattened))

    def test_production_catalog_validation_and_empty_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            env=self.env(root,FFBUILD_PRODUCTION="true",FFBUILD_FORCE="false",
                         FFBUILD_TARGET_ARCH="",FFBUILD_TARGET_LICENSE="")
            def scan(requests,**kwargs):
                rows=self.native(requests,**kwargs)
                state.latest_release.return_value={"variants":rows}
                return rows
            state=Mock()
            state.find_abi.return_value={"published":True}
            with contextlib.chdir(root),patch.dict(os.environ,env,clear=True), \
                 patch("ffbuild.master.master_metadata",return_value=PIN) as master, \
                 patch("ffbuild.versions.generate_ports") as generate, \
                 patch("ffbuild.native_abi.scan_native_abis",side_effect=scan), \
                 patch("ffbuild.catalog.validate_catalog") as catalog, \
                 patch("ffbuild.state.PublishedState",return_value=state), \
                 patch.object(ci,"version_seed_plan") as seed:
                result=ci.plan_release()
                catalog.assert_called_once_with(Path("data"))
                self.assertTrue(state.find_abi.called)
                seed.assert_not_called()
                master.assert_not_called()
                generate.assert_called_once_with(["8.1.3"], master=None)
                self.assertNotIn("seed_master",result["request"])
                self.assertFalse(result["publication_required"])
                self.assertEqual([],result["jobs"])
                outputs=dict(line.split("=",1) for line in (root/"output").read_text().splitlines())
                self.assertEqual([],json.loads(outputs["matrix"]))
                self.assertEqual("",outputs["download_key"])
                self.assertEqual("false",outputs["publication_required"])

    def test_incomplete_native_matrix_never_emits_plan_or_cache_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with contextlib.chdir(root),patch.dict(os.environ,self.env(root),clear=True), \
                 patch("ffbuild.master.master_metadata",return_value=PIN), \
                 patch("ffbuild.versions.generate_ports"), \
                 patch("ffbuild.native_abi.scan_native_abis",return_value=[]), \
                 patch.object(ci,"version_seed_plan") as seed:
                with self.assertRaisesRegex(ValueError,"Incomplete CI target matrix"):
                    ci.plan_release()
                seed.assert_not_called()
                self.assertFalse(Path("ffbuild-plan.json").exists())
                self.assertFalse((root/"output").exists())

    def test_production_cannot_select_subset_even_when_forced(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with patch.dict(os.environ,self.env(root,FFBUILD_PRODUCTION="true"),clear=True), \
                 patch("ffbuild.versions.generate_ports") as generate:
                with self.assertRaisesRegex(ValueError,"Production requires"):
                    ci.plan_release()
                generate.assert_not_called()

    def test_forced_production_and_master_seed_pin(self):
        for version in ("8.1.3", "master"):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                env = self.env(root, FFBUILD_VERSION=version, FFBUILD_PRODUCTION="true",
                               FFBUILD_TARGET_ARCH="", FFBUILD_TARGET_LICENSE="")
                if version == "master":
                    env.update({f"FFBUILD_{k.upper()}": v for k,v in PIN.items()})
                with (contextlib.chdir(root), patch.dict(os.environ, env, clear=True),
                     patch("ffbuild.master.master_metadata") as upstream,
                     patch("ffbuild.versions.generate_ports") as generate,
                     patch("ffbuild.native_abi.scan_native_abis", side_effect=self.native),
                     patch("ffbuild.catalog.validate_catalog") as catalog,
                     patch("ffbuild.state.PublishedState.find_abi", side_effect=AssertionError("forced lookup")),
                     patch.object(ci, "version_seed_plan", return_value=({"x64-windows":"a"*64,"arm64-windows":"b"*64},"f"*64))):
                    result = ci.plan_release()
                    catalog.assert_called_once_with(Path("data"))
                    upstream.assert_not_called()
                    pin = PIN if version == "master" else None
                    calls=[unittest.mock.call([version], master=pin)]
                    if version == "master":
                        from ffbuild.master import recipe_snapshot
                        calls.insert(0,unittest.mock.call([version],master=recipe_snapshot()))
                        self.assertTrue(all("recipe_abi" in row for row in result["jobs"]))
                    self.assertEqual(calls, generate.call_args_list)
                    self.assertTrue(result["publication_required"])
                    self.assertEqual(8, len(result["jobs"]))
                    self.assertEqual(PIN if version == "master" else None, result["request"].get("seed_master"))

    def test_automatic_master_unchanged_recipe_stops_before_source_and_seed(self):
        from ffbuild.master import recipe_snapshot
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            env=self.env(root,FFBUILD_VERSION="master",FFBUILD_PRODUCTION="true",FFBUILD_FORCE="false",
                         FFBUILD_TARGET_ARCH="",FFBUILD_TARGET_LICENSE="",FFBUILD_AUTOMATIC="d"*40)
            state=Mock()
            state.master_recipe_matches.return_value=True
            with (contextlib.chdir(root),patch.dict(os.environ,env,clear=True),
                  patch("ffbuild.catalog.validate_catalog"),
                  patch("ffbuild.state.PublishedState",return_value=state),
                  patch("ffbuild.versions.generate_ports") as generate,
                  patch("ffbuild.native_abi.scan_native_abis",side_effect=self.native) as scan,
                  patch("ffbuild.master.master_metadata") as upstream,
                  patch.object(ci,"version_seed_plan") as seed):
                result=ci.plan_release()
                upstream.assert_not_called()
                seed.assert_not_called()
                state.find_abi.assert_not_called()
                generate.assert_called_once_with(["master"],master=recipe_snapshot())
                scan.assert_called_once()
                self.assertEqual(8,len(state.master_recipe_matches.call_args.args[0]))
                self.assertEqual([],result["jobs"])
                self.assertFalse(result["publication_required"])
                self.assertFalse((root/"ffbuild-source.json").exists())
                outputs=dict(line.split("=",1) for line in (root/"output").read_text().splitlines())
                self.assertEqual([],json.loads(outputs["matrix"]))
                self.assertEqual("false",outputs["publication_required"])

    def test_automatic_master_changed_recipe_resolves_and_records_real_source_once(self):
        from ffbuild.master import recipe_snapshot
        for prior in (False,True):
            with self.subTest(prior=prior),tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                env=self.env(root,FFBUILD_VERSION="master",FFBUILD_PRODUCTION="true",FFBUILD_FORCE="false",
                             FFBUILD_TARGET_ARCH="",FFBUILD_TARGET_LICENSE="",FFBUILD_AUTOMATIC="d"*40,
                             GITHUB_RUN_ATTEMPT="2" if prior else "1")
                if prior:
                    env.update({f"FFBUILD_{k.upper()}":v for k,v in PIN.items()})
                state=Mock()
                state.master_recipe_matches.return_value=False
                state.find_abi.return_value=None
                def scan(requests,**kw):
                    rows=self.native(requests,**kw)
                    # Distinguish real source ABI from normalized recipe ABI.
                    for row in rows:
                        row["abi_hash"]=hashlib.sha256((row["source_ref"]+row["package"]).encode()).hexdigest()
                    return rows
                with (contextlib.chdir(root),patch.dict(os.environ,env,clear=True),
                      patch("ffbuild.catalog.validate_catalog"),
                      patch("ffbuild.state.PublishedState",return_value=state),
                      patch("ffbuild.versions.generate_ports") as generate,
                      patch("ffbuild.native_abi.scan_native_abis",side_effect=scan) as scanner,
                      patch("ffbuild.master.master_metadata",return_value=PIN) as upstream,
                      patch.object(ci,"version_seed_plan",return_value=({"x64-windows":"a"*64,"arm64-windows":"b"*64},"f"*64))):
                    result=ci.plan_release()
                    self.assertEqual(0 if prior else 1,upstream.call_count)
                    self.assertEqual(2,scanner.call_count)
                    self.assertEqual(PIN["commit"],result["request"]["commit"])
                    self.assertEqual(8,len(result["jobs"]))
                    self.assertTrue(all(j["recipe_abi"]!=j["abi_hash"] and j["source_ref"]==PIN["commit"] for j in result["jobs"]))
                    self.assertEqual([unittest.mock.call(["master"],master=recipe_snapshot()),
                                      unittest.mock.call(["master"],master=PIN)],generate.call_args_list)
                    if not prior:
                        source=json.loads((root/"ffbuild-source.json").read_text())
                        self.assertEqual(PIN["commit"],source["commit"])
                        self.assertEqual("d"*40,source["repository_commit"])


    def test_deferred_master_retry_reuses_prior_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = self.env(root, FFBUILD_VERSION="master", FFBUILD_PRODUCTION="true",
                           FFBUILD_FORCE="false", FFBUILD_AUTOMATIC="d"*40,
                           FFBUILD_TARGET_ARCH="", FFBUILD_TARGET_LICENSE="")
            state = Mock()
            state.master_recipe_matches.return_value = False
            state.find_abi.return_value = None
            prior = dict(version="master", date=env["FFBUILD_DATE"], production="true", **PIN)
            with (contextlib.chdir(root), patch.dict(os.environ, env, clear=True),
                  patch("ffbuild.versions.generate_ports"), patch("ffbuild.catalog.validate_catalog"),
                  patch("ffbuild.state.PublishedState", return_value=state),
                  patch("ffbuild.native_abi.scan_native_abis", side_effect=self.native),
                  patch("ffbuild.release_trigger.prior_source_pin", return_value=prior) as previous,
                  patch("ffbuild.master.master_metadata") as upstream,
                  patch.object(ci, "version_seed_plan", return_value=({"x64-windows":"a"*64,"arm64-windows":"b"*64},"f"*64))):
                result = ci.plan_release()
                previous.assert_called_once()
                upstream.assert_not_called()
                self.assertEqual(PIN["commit"], result["request"]["commit"])


class SharedSeedReleasePlan(unittest.TestCase):
    """The Build All Seed is consumed, not recomputed, by version plans."""
    env = ReleasePlan.env
    native = staticmethod(ReleasePlan.native)

    def test_global_seed_is_prepared_once_without_resolving_upstream_master(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.env(root)
            with (contextlib.chdir(root), patch.dict(os.environ, env, clear=True),
                  patch("ffbuild.versions.generate_ports", return_value=[root/"ffmpeg-deps"]) as generate,
                  patch("ffbuild.master.master_metadata") as upstream,
                  patch.object(ci, "aggregate_seed_plans", return_value=(
                      {"x64-windows": "a"*64, "arm64-windows": "b"*64}, "f"*64)) as seed):
                ci.plan_shared_seed()
            generate.assert_called_once_with(["deps"])
            seed.assert_called_once()
            self.assertEqual(root/"ffmpeg-deps", seed.call_args.args[0])
            upstream.assert_not_called()
            output = dict(line.split("=", 1) for line in (root/"output").read_text().splitlines())
            self.assertEqual("2", output["attempt"])
            self.assertEqual(2, len(json.loads(output["matrix"])))

    def test_shared_plan_reuse_and_real_dependency_coverage_fallback(self):
        from ffbuild.seed import seed_hash
        from ffbuild.versions import GENERATED_PORTS
        for production, mismatch in ((True, False), (True, True), (False, False), (False, True)):
            with self.subTest(production=production, mismatch=mismatch), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                overlay = root/"generated"
                env = self.env(root, FFBUILD_PRODUCTION=str(production).lower(), FFBUILD_TARGET_ARCH="",
                               FFBUILD_TARGET_LICENSE="", FFBUILD_SHARED_SEED_ATTEMPT="1",
                               GITHUB_WORKFLOW="Build All", GITHUB_EVENT_NAME="workflow_dispatch",
                               GITHUB_REF="refs/heads/main" if production else "refs/heads/ci/test")
                plans = {}
                for triplet in ("x64-windows", "arm64-windows"):
                    batch = {"abis": {f"zlib_{triplet}": "a"*64},
                             "specs": {f"zlib_{triplet}": f"zlib[core]:{triplet}"}}
                    plans[triplet] = {"triplet": triplet, "batches": [batch], "key": seed_hash([batch])}
                ci.write_json(root/"shared-seed/seed-plan.json", plans)

                def scan(requests, *, evidence, dependency_batches):
                    for row in requests:
                        t = row["triplet"]
                        abi = "b"*64 if mismatch and t == "x64-windows" else "a"*64
                        batch = {"abis": {f"zlib_{t}": abi},
                                 "specs": {f"zlib_{t}": f"zlib[core]:{t}"}}
                        dependency_batches[(row["yaml"], t, row["package"])] = batch
                        ci.write_json(evidence/row["yaml"]/t/(row["license"]+"-"+row["linkage"])/"graph.json",
                                      dict(batch["abis"], **{f"ffmpeg_{t}": "c"*64, f"ffmpeg-tester_{t}": "d"*64}))
                    return self.native(requests)

                with (contextlib.chdir(root), patch.dict(os.environ, env, clear=True),
                      patch("ffbuild.versions.GENERATED_PORTS", overlay),
                      patch("ffbuild.versions.generate_ports") as generate,
                      patch("ffbuild.catalog.validate_catalog"),
                      patch("ffbuild.native_abi.scan_native_abis", side_effect=scan) as native,
                      patch.object(ci, "seed_plans") as rescan):
                    result = ci.plan_release()
                native.assert_called_once()
                generate.assert_called_once_with(["8.1.3"], master=None)
                rescan.assert_not_called()
                output = dict(line.split("=", 1) for line in (root/"output").read_text().splitlines())
                self.assertEqual("" if mismatch else "1", output["shared_seed_attempt"])
                self.assertEqual(mismatch, (overlay/"seed-plan.json").exists())
                if mismatch:
                    self.assertNotIn("shared_seed_attempt", result["request"])
                    local = json.loads((overlay/"seed-plan.json").read_text())
                    self.assertEqual({"b"*64}, set(local["x64-windows"]["batches"][0]["abis"].values()))
                else:
                    self.assertEqual(1, result["request"]["shared_seed_attempt"])
                    self.assertEqual(ci.seed_plan_identity(plans)[1], result["request"]["download_specs"])

    def test_standalone_plan_uses_only_observed_target_graphs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            overlay = root/"generated"
            env = self.env(root)
            def scan(requests, *, evidence, dependency_batches):
                for row in requests:
                    t = row["triplet"]
                    batch = {"abis": {f"zlib_{t}": "a"*64},
                             "specs": {f"zlib_{t}": f"zlib[core]:{t}"}}
                    dependency_batches[(row["yaml"], t, row["package"])] = batch
                    ci.write_json(evidence/row["yaml"]/t/(row["license"]+"-"+row["linkage"])/"graph.json",
                                  dict(batch["abis"], **{f"ffmpeg_{t}": "c"*64, f"ffmpeg-tester_{t}": "d"*64}))
                return self.native(requests)
            with (contextlib.chdir(root), patch.dict(os.environ, env, clear=True),
                  patch("ffbuild.versions.GENERATED_PORTS", overlay),
                  patch("ffbuild.versions.generate_ports") as generate,
                  patch("ffbuild.native_abi.scan_native_abis", side_effect=scan) as native,
                  patch.object(ci, "seed_plans") as global_seed):
                result = ci.plan_release()
            generate.assert_called_once_with(["8.1.3"], master=None)
            native.assert_called_once()
            global_seed.assert_not_called()
            plans = json.loads((overlay/"seed-plan.json").read_text())
            self.assertEqual({"x64-windows"}, set(plans))
            self.assertEqual(1, len(plans["x64-windows"]["batches"]))
            self.assertEqual(ci.seed_plan_identity(plans)[1], result["request"]["download_specs"])

    def test_branch_seed_requires_full_forced_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self.env(Path(tmp), FFBUILD_SHARED_SEED_ATTEMPT="1",
                           GITHUB_WORKFLOW="Build All", GITHUB_EVENT_NAME="workflow_dispatch",
                           GITHUB_REF="refs/heads/ci/test", FFBUILD_TARGET_ARCH="", FFBUILD_TARGET_LICENSE="")
            for change in ({"FFBUILD_FORCE": "false"}, {"GITHUB_REF": "refs/heads/main"},
                           {"GITHUB_REF": "refs/tags/test"}, {"GITHUB_EVENT_NAME": "push"},
                           {"FFBUILD_TARGET_LICENSE": "lgpl"}, {"FFBUILD_TARGET_ARCH": "x64-windows"},
                           {"FFBUILD_SHARED_SEED_ATTEMPT": "3"}):
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "Invalid shared Seed generation"):
                    ci.plan_release(dict(env, **change))

    def test_shared_seed_cannot_be_injected_into_manual_or_pr_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self.env(Path(tmp), FFBUILD_SHARED_SEED_ATTEMPT="1", GITHUB_WORKFLOW="Validate")
            with self.assertRaisesRegex(ValueError, "Invalid shared Seed generation"):
                ci.plan_release(env)


class CacheExecution(unittest.TestCase):
    def test_prepare_incremental_and_repaired_cache_keys(self):
        base="ffbuild-seed-2031.02.03-x64-windows-"+"a"*64
        env={"FFBUILD_CACHE_DIR":"cache","VCPKG_TAG":"2031.02.03",
             "GITHUB_RUN_ID":"12","GITHUB_RUN_ATTEMPT":"3"}
        for matched,refreshed,expected in (
            (base,False,""),(base+"-11-1",False,""),
            ("",True,base+"-12-3"),("ffbuild-seed-2031.02.03-x64-windows-"+"b"*64,True,base+"-12-3"),
            ("ffbuild-seed-2031.02.03-x64-windows-"+"b"*64,False,""),
            (base,True,base+"-12-3"),(base+"-11-1",True,base+"-12-3")):
            with self.subTest(matched=matched,refreshed=refreshed),patch.dict(os.environ,env), \
                 patch("ffbuild.seed.load_seed_plan",return_value={"key":"a"*64}), \
                 patch("ffbuild.seed.populate_cache",return_value=refreshed) as populate, \
                 patch("ffbuild.seed.prune_seed_cache") as prune:
                self.assertEqual(expected,ci.prepare_cache("x64-windows","a"*64,matched_key=matched))
                self.assertNotIn("prefer_cache",populate.call_args.kwargs)
                prune.assert_not_called()
        with patch.dict(os.environ,env), \
             patch("ffbuild.seed.load_seed_plan",return_value={"key":"a"*64}), \
             patch("ffbuild.seed.populate_cache",side_effect=RuntimeError("ABI drift")), \
             patch("ffbuild.seed.prune_seed_cache") as prune:
            with self.assertRaisesRegex(RuntimeError,"ABI drift"):
                ci.prepare_cache("x64-windows","a"*64,matched_key=base)
            prune.assert_not_called()

    def test_older_exact_seed_is_used_only_when_rolling_cache_lacks_abi(self):
        from ffbuild.seed import CacheUnavailable
        key="ffbuild-seed-2031.02.03-x64-windows-"+"a"*64
        other="ffbuild-seed-2031.02.03-x64-windows-"+"b"*64
        env={"FFBUILD_CACHE_DIR":"cache","VCPKG_TAG":"2031.02.03",
             "GITHUB_RUN_ID":"12","GITHUB_RUN_ATTEMPT":"3"}
        with (patch.dict(os.environ,env), patch("ffbuild.seed.load_seed_plan",return_value={}),
              patch("ffbuild.seed.require_seed_archives") as require,
              patch("ffbuild.seed.populate_cache",return_value=False)):
            self.assertFalse(ci.seed_fallback_needed("x64-windows","a"*64,""))
            self.assertFalse(ci.seed_fallback_needed("x64-windows","a"*64,key+"-11-1"))
            self.assertFalse(ci.seed_fallback_needed("x64-windows","a"*64,other))
            require.side_effect=CacheUnavailable("missing")
            self.assertTrue(ci.seed_fallback_needed("x64-windows","a"*64,other))
            self.assertEqual(key+"-12-3",ci.prepare_cache("x64-windows","a"*64,matched_key=other,merged_key=key))

    def test_worker_uses_verified_run_artifact_even_if_persistent_cache_evicted(self):
        import yaml
        from ffbuild.versions import ROOT
        jobs=yaml.safe_load((ROOT/".github/workflows/build-triplet.yml").read_text(encoding="utf8"))["jobs"]
        prepare=yaml.safe_load((ROOT/".github/actions/seed-prepare/action.yml").read_text(encoding="utf8"))["runs"]["steps"]
        worker=jobs["build"]["steps"]
        seed=next(s for s in prepare if s.get("id")=="seed-cache")
        self.assertIn("inputs.seed_prefix",seed["with"]["restore-keys"])
        save=next(s for s in prepare if s.get("name")=="Save completed shared dependency cache")
        self.assertIn("steps.prepare-cache.outputs.save_key",save["if"])
        upload=next(s for s in prepare if s.get("name")=="Upload verified dependency Seed for this plan")
        restore=next(s for s in worker if s.get("name")=="Restore centrally prebuilt dependencies")
        self.assertTrue(restore["uses"].startswith("actions/download-artifact@"))
        self.assertEqual("ffbuild-seed-${{ inputs.scope }}-a${{ inputs.plan_attempt }}-${{ inputs.triplet }}",upload["with"]["name"])
        self.assertIn("inputs.shared_seed_attempt",restore["with"]["name"])
        self.assertIn("inputs.plan_attempt",restore["with"]["name"])
        self.assertIn("inputs.triplet",restore["with"]["name"])
        self.assertEqual("error",upload["with"]["if-no-files-found"])
        self.assertTrue(upload["with"]["overwrite"])
        self.assertNotIn("if",upload)
        self.assertLess(prepare.index(next(s for s in prepare if s.get("id")=="prepare-cache")),prepare.index(upload))
        self.assertLess(worker.index(restore),worker.index(next(s for s in worker if s.get("name")=="Require exact third-party binary cache coverage")))

    def test_download_lookup_skips_transfer_and_bootstrap_on_exact_hit(self):
        import yaml
        from ffbuild.versions import ROOT
        steps=yaml.safe_load((ROOT/".github/actions/seed-download/action.yml").read_text(encoding="utf8"))["runs"]["steps"]
        lookup=next(s for s in steps if s.get("id")=="download-lookup")
        restore=next(s for s in steps if s.get("id")=="download-cache")
        self.assertTrue(lookup["with"]["lookup-only"])
        self.assertNotIn("restore-keys",lookup["with"])
        self.assertEqual(lookup["with"]["path"],restore["with"]["path"])
        self.assertEqual(lookup["with"]["key"],restore["with"]["key"])
        for step in steps[steps.index(lookup)+1:]:
            self.assertIn("steps.download-lookup.outputs.cache-hit != 'true'",step["if"])

    def test_download_uses_only_planned_architectures_without_build(self):
        from ffbuild.seed import seed_hash
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"seed-plan.json"
            batch = {"abis": {"zlib_x64-windows": "a"*64},
                     "specs": {"zlib_x64-windows": "zlib[core]:x64-windows"}}
            plan = {"triplet": "x64-windows", "batches": [batch], "key": seed_hash([batch])}
            ci.write_json(path, {"x64-windows": plan})
            with (patch.dict(os.environ,{"TRIPLETS":"x64-windows arm64-windows"}),
                  patch("ffbuild.seed.DEFAULT_PLAN", path),
                  patch("ffbuild.seed.prepare_seed") as run):
                ci.download_sources()
                run.assert_called_once_with(triplet="x64-windows", plan=plan, only_downloads=True)
                ci.write_json(path, {"x86-windows": plan})
                with self.assertRaisesRegex(ValueError, "Invalid source download Seed triplets"):
                    ci.download_sources()
                self.assertEqual(1, run.call_count)

    def test_worker_package_gates_dry_run_before_sdk_upload(self):
        job={"port":"ffmpeg","triplet":"x64-windows"}
        with patch.dict(os.environ,{"VCPKG_ROOT":"root","FFBUILD_JOB":json.dumps(job)}), \
             patch("ffbuild.compliance.find_ffmpeg_source",return_value=Path("source")), \
             patch("ffbuild.package.package_job") as package, \
             patch("ffbuild.publication.publish") as publish:
            ci.worker_package()
            package.assert_called_once_with(Path("root/packages/ffmpeg_x64-windows"),job,Path("Release"),
                                         installed_root=Path("root/installed"),source_tree=Path("source"))
            publish.assert_called_once_with(artifacts_dir=Path("Release"),data_dir=Path("data"),dry_run=True)
            package.side_effect=RuntimeError("license violation")
            publish.reset_mock()
            with self.assertRaisesRegex(RuntimeError,"license violation"):
                ci.worker_package()
            publish.assert_not_called()

class CurrentCIContract(unittest.TestCase):
    def test_no_historical_cache_paths_keys_or_wrapper(self):
        import yaml
        from ffbuild.versions import ROOT
        workflow_files=list((ROOT/".github/workflows").glob("*.yml"))
        action_files=list((ROOT/".github/actions").glob("*/action.yml"))
        for path in workflow_files+action_files:
            body=path.read_text(encoding="utf-8")
            for marker in ("legacy-cache", "legacy_cache", "legacy-download", "legacy_download",
                           "legacy-path:", "legacy-prefix:", "download_legacy",
                           "move-legacy-cache", "vcpkg-restore-caches", "./.github/actions/restore-cache",
                           "vcpkg-seed-", "vcpkg-dl-all-"):
                self.assertNotIn(marker,body,str(path))
            doc=yaml.safe_load(body)
            for job in ([doc["runs"]] if path.name=="action.yml" else doc["jobs"].values()):
                for step in job.get("steps",[]):
                    if step.get("uses","").startswith("actions/cache/restore@"):
                        self.assertLessEqual(set(step["with"]),{"path","key","restore-keys","fail-on-cache-miss","lookup-only"})
                        if "restore-keys" in step["with"]:
                            self.assertTrue(any(x in step["with"]["restore-keys"] for x in ("prefix","inputs.seed_key")))
        self.assertFalse((ROOT/".github/actions/restore-cache/action.yml").exists())
        self.assertFalse(hasattr(ci,"move_legacy_cache"))
        for name in ("ci.py","autoheal/cli.py","autoheal/repair.py"):
            body=(ROOT/"scripts/ffbuild"/name).read_text(encoding="utf-8")
            for marker in ("FFBUILD_LEGACY_","vcpkg-seed-","vcpkg-dl-all-","ffbuild-native-{","legacy_prefix"):
                self.assertNotIn(marker,body)


    def test_worker_missing_native_graph_is_rejected_before_vcpkg(self):
        job={"yaml":"8.1.3","package":"ffmpeg[all-lgpl]","port":"ffmpeg",
             "tester_port":"ffmpeg-tester","triplet":"x64-windows","abi_hash":"a"*64}
        with patch.dict(os.environ,{"FFBUILD_JOB":json.dumps(job),"VCPKG_ROOT":"root","FFBUILD_CACHE_DIR":"cache"}), \
             patch("ffbuild.cache_guard.native_abi_query") as query:
            with self.assertRaisesRegex(ValueError,"native_graph_sha256"):
                ci.main(["restore-dependencies"])
            query.assert_not_called()

    def test_repair_requires_current_source_and_download_identity(self):
        from ffbuild.autoheal import repair
        from ffbuild.autoheal import build
        valid={"seed_master":PIN,"download_specs":"c"*64,"vcpkg_tag":"2031.02.03"}
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for key in valid:
                source={k:v for k,v in valid.items() if k!=key}
                with self.subTest(key=key),patch.dict(os.environ,{"VCPKG_TAG":"2031.02.03"}), \
                     patch.object(repair,"prepare_context",return_value={"source_snapshot":source}), \
                     patch.object(build,"runtime_dir",return_value=root), \
                     patch("ffbuild.versions.generate_ports") as generate:
                    with self.assertRaises(ValueError):
                        repair.prepare({},"master")
                    generate.assert_not_called()

    def test_stable_repair_without_master_pin(self):
        from ffbuild.autoheal import repair, build
        source = {"download_specs": "c"*64, "vcpkg_tag": "2031.02.03"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (contextlib.chdir(root), patch.dict(os.environ, {"VCPKG_TAG":"2031.02.03"}),
                 patch.object(repair, "prepare_context", return_value={"source_snapshot":source,"base_sha":"a"*40,"triplets":["x64-windows"]}),
                 patch.object(build, "runtime_dir", return_value=root),
                 patch.object(build, "contract", return_value={}),
                 patch("ffbuild.versions.generate_ports") as generate):
                (root/"agent_context.json").write_text("{}")
                repair.prepare({}, "8.1.3")
                generate.assert_called_once_with(master=None)

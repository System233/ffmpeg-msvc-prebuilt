"""Native vcpkg ABI migration regression; offline except the optional smoke."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from ffbuild.identity import variant_name
from ffbuild.targets import build_requests
from ffbuild.package import package_job
from native_fixture import recipe_fixture
from ffbuild.planner import plan_builds
from ffbuild.port import ffmpeg_port_name, generate_port
from ffbuild.state import PublishedState
from ffbuild.catalog import register_release
from ffbuild.targets import Target
from ffbuild.versions import ROOT, has_source, versions
from ffbuild.generation import generate_ports




class VersionedPorts(unittest.TestCase):
    def test_msvc_host_tool_paths_and_pkgconfig_are_generated(self):
        """The generated recipe must actually find tools during real builds."""
        with tempfile.TemporaryDirectory() as tmp:
            port = generate_port('8.1.3', destination=Path(tmp))
            wrapper = (port / 'portfile.cmake').read_text(encoding='utf-8')
            recipe = (port / 'builder/ffmpeg-portfile.cmake').read_text(encoding='utf-8')
            self.assertIn('builder/ffmpeg-portfile.cmake', wrapper)
            self.assertIn('list(APPEND prog_env "${MSYS_ROOT}/usr/bin"', recipe)
            self.assertIn('vcpkg_add_to_path(PREPEND ${prog_env})', recipe)
            self.assertIn('vcpkg_find_acquire_program(NASM)', recipe)
            self.assertIn('vcpkg_find_acquire_program(GASPREPROCESSOR)', recipe)
            self.assertIn('vcpkg_find_acquire_program(PKGCONFIG)', recipe)
            self.assertIn('ffmpeg_setup_native_pkgconfig(RELEASE)', recipe)
            self.assertIn('ffmpeg_setup_native_pkgconfig(DEBUG)', recipe)
            self.assertIn('z_vcpkg_setup_pkgconfig_path(CONFIG ${_config})', recipe)
            self.assertIn('z_vcpkg_restore_pkgconfig_path()', recipe)
            self.assertIn('manual-tools/ffmpeg-bin2c', recipe)
            self.assertIn('manual-tools/ffmpeg-opstool', recipe)
            self.assertIn('vcpkg_copy_tools(', recipe)
            self.assertIn('vcpkg_fixup_pkgconfig()', recipe)
            self.assertIn('vcpkg_host_path_list(PREPEND ENV{LIB}', recipe)
            self.assertIn('--extra-ldflags=-L', recipe)
            self.assertIn('"${CURRENT_PACKAGES_DIR}/debug/include"', recipe)

    def test_generator_compiles_all_source_backed_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            generated = generate_ports(output=directory)
            self.assertIn(directory / "ffmpeg-master", generated)
            self.assertIn(directory / "ffmpeg-deps", generated)
            ports = [port for port in generated if port.name != "ffmpeg-deps"]
            self.assertEqual(sum(has_source(name) for name in versions()) + 1, len(ports))
            self.assertEqual(len(ports), len({port.name for port in ports}))
            for port in ports:
                manifest = json.loads((port / 'vcpkg.json').read_text())
                self.assertEqual('ffmpeg', manifest['name'])
                self.assertEqual('ffmpeg-tester', json.loads(
                    (ROOT / 'ports/ffmpeg-tester/vcpkg.json').read_text())['name'])
                self.assertFalse((directory / port.name.replace('ffmpeg-', 'ffmpeg-tester-', 1)).exists())
                self.assertFalse(any('ffmpeg-' in str(dep)
                                     for part in manifest['features'].values()
                                     for dep in part.get('dependencies', [])))

    def test_master_source_pinned_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            port = generate_port('master', destination=Path(tmp),
                                 source_version='n9.1-12-gabcdef0', ref='a' * 40,
                                 sha512='b' * 128)
            self.assertEqual('ffmpeg-master', port.name)
            self.assertEqual('ffmpeg', json.loads(
                (port / 'vcpkg.json').read_text())['name'])
            self.assertIn('a' * 40, (port / 'portfile.cmake').read_text())
            self.assertFalse((port.parent / 'ffmpeg-tester-master').exists())

    def test_version_names_reject_malformed_input(self):
        self.assertEqual('ffmpeg-8-1-3', ffmpeg_port_name('8.1.3'))
        for name in ('../8.1.3', '8.1.3-test', '8.1.3/../../', 'a'):
            with self.assertRaises(ValueError):
                ffmpeg_port_name(name)


class NativePublication(unittest.TestCase):
    def test_abi_only_plan_and_package_are_rejected(self):
        jobs = build_requests(version="8.1.3",targets=(Target("x64-windows",("base",)),))
        job=jobs[0]
        job.update(abi_hash="a"*64,id=variant_name(job["version"],0,job["triplet"],
            job["linkage"],job["license"],abi_hash="a"*64))
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with self.assertRaises(ValueError):
                plan_builds({"schema":3,"jobs":[job]},force=True,state=PublishedState(directory=root/"data"))
            with self.assertRaisesRegex(ValueError,"recipe identity"):
                package_job(root,job,root/"output")


    def test_modern_build_rejects_observed_abi_as_input_and_never_reuses_abi_only_catalog(self):
        from ffbuild.native_build import load_job
        from native_fixture import scan_fixture, release_record
        job=scan_fixture(version="8.1.3",targets=(Target("x64-windows",("base",)),))["jobs"][0]
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            legacy=release_record(job)
            legacy["abi_hash"]=legacy.pop("recipe_hash")
            legacy.pop("source_pin")
            legacy["variant_id"]=variant_name(job["version"],0,job["triplet"],job["linkage"],
                job["license"],abi_hash=legacy["abi_hash"])
            register_release(root/"data",[legacy])
            state=PublishedState(directory=root/"data")
            self.assertEqual([job["id"]],plan_builds({"schema":3,"jobs":[job]},state=state)["jobs"])
            self.assertEqual(legacy["abi_hash"],state.latest_release(job)["variants"][0]["abi_hash"])
            for key,value in (("abi_hash","a"*64),("recipe_abi","b"*64),("revision",0)):
                invalid=dict(job,**{key:value})
                with self.subTest(field=key):
                    with self.assertRaisesRegex(ValueError,"not recipe inputs"):
                        plan_builds({"schema":3,"jobs":[invalid]},state=state,force=True)
                    with mock.patch.dict(os.environ,{"FFBUILD_JOB":json.dumps(invalid)}):
                        with self.assertRaisesRegex(ValueError,"not recipe inputs"):
                            load_job("FFBUILD_JOB")
            self.assertEqual(job["id"],plan_builds({"schema":3,"jobs":[job]},state=state)["jobs"][0])


    def test_recipe_packaging_and_data_dedup_ignore_observed_abi(self):
        requests = build_requests(
            version='8.1.3',
            targets=(Target('x64-windows', ('base',)),))

        job = requests[0]
        abi = 'a' * 64
        recipe_fixture(job,abi)
        scan = {'schema': 3, 'jobs': [job]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / 'package'
            (package / 'bin').mkdir(parents=True)
            (package / 'lib').mkdir()
            (package / 'include').mkdir()
            copyright = package / 'share' / 'ffmpeg' / 'copyright'
            copyright.parent.mkdir(parents=True)
            copyright.write_text(
                'GNU LESSER GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007\n',
                encoding='utf-8')
            (copyright.parent / 'vcpkg_abi_info.txt').write_text(
                'native ABI inputs for this simulated built package', encoding='utf-8')
            import hashlib
            actual_abi = hashlib.sha256(
                (copyright.parent / 'vcpkg_abi_info.txt').read_bytes()).hexdigest()
            (package / 'bin' / 'ffmpeg.exe').write_bytes(b'program')
            (package / 'lib' / 'avcodec.lib').write_bytes(b'library')
            (package / 'include' / 'avcodec.h').write_bytes(b'header')
            (package / 'CONTROL').write_text(
                f"Package: {'ffmpeg'}\nVersion: {job['version']}\n"
                f"Port-Version: {0}\n\n" +
                '\n\n'.join('Feature: ' + f for f in job['features'] + ['core']),
                encoding='utf-8')
            (package / 'BUILD_INFO').write_text('LibraryLinkage: dynamic\n',
                                                 encoding='utf-8')
            from compliance_fixture import make_compliance_fixture
            installed, source_tree = make_compliance_fixture(root, job, copyright)
            metadata = package_job(
                package, job, root / 'assets',
                installed_root=installed, source_tree=source_tree)
            record = yaml.safe_load(metadata.read_text(encoding='utf-8'))
            self.assertEqual(actual_abi, record['abi_hash'])
            self.assertEqual(abi, record['recipe_hash'])
            from ffbuild.publication import publish
            publish(artifacts_dir=root/'assets', data_dir=root/'data', dry_run=True)
            self.assertNotIn('build_hash', record)
            self.assertNotIn('feature_hash', record)
            self.assertEqual(1, len(plan_builds(scan, state=PublishedState(
                directory=root / 'data'))['jobs']))
            data_path = register_release(root / 'data', [dict(record, expected_variants=1)])
            self.assertEqual(record["version"] + ".json", data_path.name)
            self.assertNotIn("revision", record)
            self.assertTrue(record["assets"]["binary"]["file"].endswith(
                "-" + job["release_date"][2:].replace("-", "") + ".zip"))
            self.assertEqual([], plan_builds(scan, state=PublishedState(
                directory=root / 'data'))['jobs'])


if __name__ == '__main__':
    unittest.main()

"""Native regression for the simplified dependency cache (opt-in pinned vcpkg)."""
import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ffbuild import ci, dependency_cache, native_build
from ffbuild.deps import generate_dependency_manifest
from ffbuild.targets import Target
from ffbuild.versions import ROOT
import ffvcpkg


@unittest.skipUnless(os.environ.get("FFBUILD_TEST_VCPKG_BIN"), "Pinned native vcpkg required")
class NativeRecipeCache(unittest.TestCase):
    def test_seed_worker_cache_hit_and_fallback(self):
        binary = Path(os.environ["FFBUILD_TEST_VCPKG_BIN"]).resolve()
        with tempfile.TemporaryDirectory(prefix="ffbuild-cache-native-", ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            vcpkg = root / "vcpkg"
            vcpkg.mkdir()
            # Isolate all package/build/install output, retain the actual pinned tools.
            for name in ("scripts", "triplets"):
                shutil.copytree(binary.parent / name, vcpkg / name)
            for name in (binary.name, ".vcpkg-root"):
                shutil.copy2(binary.parent / name, vcpkg / name)
            (vcpkg / "ports").mkdir()
            ports = root / "ports"
            ports.mkdir()
            shutil.copytree(ROOT / "triplets", root / "triplets")
            markers = root / "markers"
            markers.mkdir()

            def make(name, **fields):
                directory = ports / name
                directory.mkdir()
                (directory / "vcpkg.json").write_text(json.dumps(dict(name=name, version="1.0.0", license="MIT", **fields)), encoding="utf-8")
                (directory / "copyright").write_text("MIT fixture", encoding="utf-8")
                (directory / "portfile.cmake").write_text(
                    'file(MAKE_DIRECTORY "${CURRENT_PACKAGES_DIR}/include")\n'
                    'file(WRITE "${CURRENT_PACKAGES_DIR}/include/${PORT}.h" "/* native fixture */")\n'
                    'file(INSTALL "${CMAKE_CURRENT_LIST_DIR}/copyright" DESTINATION "${CURRENT_PACKAGES_DIR}/share/${PORT}")\n'
                    f'file(APPEND "{(markers / name).as_posix()}" "build;${{FEATURES}}\\n")\n', encoding="utf-8")
                return directory

            make("recipe-fixture-dep", features={"extra": {"description": "extra"}})
            ffmpeg = make("ffmpeg", dependencies=[{"name": "recipe-fixture-dep", "default-features": False}],
                          features={"extra": {"description": "extra", "dependencies": [{"name": "recipe-fixture-dep", "default-features": False, "features": ["extra"]}]}})
            tester = make("ffmpeg-tester", dependencies=[{"name": "ffmpeg", "default-features": False}])
            dep = root / "generated" / "ffmpeg-deps"
            profiles = generate_dependency_manifest(
                [json.loads((ffmpeg / "vcpkg.json").read_text())], dep,
                targets=(Target("ffmpeg[extra]", "x64-windows", ("extra",)),),
                tester=json.loads((tester / "vcpkg.json").read_text()))
            env = dict(os.environ, VCPKG_ROOT=str(vcpkg), FFVCPKG_BIN=str(vcpkg / binary.name),
                       VCPKG_DOWNLOADS=str(binary.parent / "downloads"), VCPKG_BINARY_SOURCES=f"clear;files,{root / 'cache'},read")
            # ffmpeg needs its direct version port; the global overlay must not
            # also expose that same name through the parent.
            direct = root / "build-plan/ports/ffmpeg-8-1-3"
            direct.parent.mkdir(parents=True)
            ffmpeg.rename(direct)
            cache = root / "cache"
            marker = markers / "recipe-fixture-dep"
            from native_fixture import scan_fixture
            job = scan_fixture(version="8.1.3",targets=(Target("ffmpeg[base]","x64-windows",("base",)),))["jobs"][0]
            with patch.object(dependency_cache, "ROOT", root), patch.object(native_build, "ROOT", root), patch.object(ffvcpkg, "ROOT", root):
                dependency_cache.prepare_profiles(dep, job["triplet"], profiles[job["triplet"]], cache=cache,
                    env=env, install_root=root/"seed-roots")
                self.assertTrue(marker.is_file())
                initial = marker.read_text()
                self.assertFalse((markers/"ffmpeg").exists())
                self.assertFalse((markers/"ffmpeg-tester").exists())
                dependency_cache.prepare_profiles(dep, job["triplet"], profiles[job["triplet"]], cache=cache,
                    env=env, install_root=root/"seed-roots")
                self.assertEqual(initial, marker.read_text())
                # Exercise the actual CI worker entry point, not just its
                # invocation helper. Reset only this fixture's installed tree.
                for name, spec in (("warm", "ffmpeg[extra]"), ("cold-feature", "ffmpeg[core]")):
                    installed = vcpkg / "installed"
                    if installed.exists():
                        shutil.rmtree(installed)
                    with contextlib.chdir(root), patch.dict(os.environ, dict(env,
                            FFBUILD_JOB=json.dumps(dict(job, package=spec)), FFBUILD_CACHE_DIR=str(cache))):
                        ci.worker_build()
                    self.assertTrue((installed/"x64-windows/include/ffmpeg.h").is_file())
                    self.assertTrue((installed/"x64-windows/include/ffmpeg-tester.h").is_file())
                    if name == "warm":
                        self.assertEqual(initial, marker.read_text())
                self.assertGreater(len(marker.read_text()), len(initial))


@unittest.skipUnless(os.environ.get("FFBUILD_TEST_VCPKG_BIN") and os.environ.get("FFBUILD_TEST_NATIVE_MATRIX"),
                     "Opt-in native resolution of the complete maintained matrix")
class NativeRecipeMatrix(unittest.TestCase):
    def test_all_maintained_targets_and_seed_profiles_resolve(self):
        from ffbuild.deps import dependency_port_profiles
        from ffbuild.master import recipe_snapshot
        from ffbuild.release_trigger import maintained_stable_versions
        from ffbuild.targets import build_requests
        from ffbuild.generation import generate_ports
        binary=Path(os.environ["FFBUILD_TEST_VCPKG_BIN"]).resolve()
        env=ffvcpkg.environment(dict(os.environ,VCPKG_ROOT=str(binary.parent),
            VCPKG_DOWNLOADS=str(binary.parent/"downloads")))
        with tempfile.TemporaryDirectory(prefix="ffbuild-native-matrix-") as directory:
            root=Path(directory)
            available=[*maintained_stable_versions(),"master"]
            selected=os.environ.get("FFBUILD_TEST_NATIVE_MATRIX_VERSIONS")
            names=available if selected is None else selected.split(",")
            self.assertTrue(set(names) <= set(available))
            snapshot=recipe_snapshot()
            ports=generate_ports([*names,"deps"],output=root/"ports",master=snapshot if "master" in names else None)
            by_name=dict(zip(names,ports))
            count=0
            for name in names:
                rows,blocked=build_requests(version=name,snapshot=snapshot if name=="master" else None)
                self.assertFalse(blocked)
                for row in rows:
                    args=ffvcpkg.command(["install",row["package"],row["tester_port"],f"--triplet={row['triplet']}",
                        f"--overlay-ports={by_name[name]}",f"--overlay-ports={ROOT/'ports'}",
                        f"--x-install-root={root/'installed'}","--dry-run"],binary=binary,env=env)
                    result=subprocess.run(args,cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                        encoding="utf-8",errors="replace",timeout=45)
                    self.assertEqual(0,result.returncode,f"{name} {row['triplet']} {row['package']}\n{result.stdout[-6000:]}")
                    count+=1
                print(f"Native matrix {name}: {len(rows)} targets resolved",flush=True)
            dep=ports[-1]
            manifest=json.loads((dep/"vcpkg.json").read_text(encoding="utf-8"))
            profiles=dependency_port_profiles(dep)
            for triplet,features in profiles.items():
                for feature in features:
                    # Exercise both the dependency-only Port and the native
                    # manifest shape used by dependency submission. No GitHub
                    # credentials or dependencygraph upload are passed here.
                    args=ffvcpkg.command(["install",f"ffmpeg-deps[{feature}]",f"--triplet={triplet}",
                        f"--overlay-ports={dep}",f"--overlay-ports={ROOT/'ports'}",
                        f"--x-install-root={root/'installed'}","--dry-run"],binary=binary,env=env)
                    result=subprocess.run(args,cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                        encoding="utf-8",errors="replace",timeout=45)
                    self.assertEqual(0,result.returncode,result.stdout[-6000:])
                    project=root/"submission"
                    project.mkdir(exist_ok=True)
                    (project/"vcpkg.json").write_text(json.dumps({"dependencies":manifest["features"][feature]["dependencies"]}),encoding="utf-8")
                    args=ffvcpkg.command(["install",f"--triplet={triplet}",f"--overlay-ports={ROOT/'ports'}",
                        f"--x-manifest-root={project}",f"--x-install-root={root/'manifest-installed'}","--dry-run"],
                        binary=binary,env=env)
                    result=subprocess.run(args,cwd=project,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                        encoding="utf-8",errors="replace",timeout=45)
                    self.assertEqual(0,result.returncode,result.stdout[-6000:])
                    print(f"Native dependency profile {feature}: classic and manifest resolved",flush=True)
            print(f"Native matrix total: {count} targets, {sum(map(len,profiles.values()))} dependency profiles",flush=True)


if __name__ == "__main__":
    unittest.main()

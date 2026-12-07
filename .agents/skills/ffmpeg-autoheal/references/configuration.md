# Version recipe configuration

Read the effective inherited configuration:

    python -c "import json; from ffbuild.recipe import read_recipe; print(json.dumps(read_recipe('master'),indent=2))"

Use ffbuild gen VERSION to inspect the generated vcpkg.json, features.cmake,
constraints.cmake, portfile.cmake and copied builder. Use ffbuild scan VERSION
to inspect the planned Feature roots, closure, Triplet, license and linkage.
These declarations are not proof of the contents of a compiled binary.

For Master, the generator and scanner use a symbolic recipe. Native repair
uses the exact source_snapshot from agent_context.json. For baseline/candidate
comparison use read_recipe(version, directory=Path(...)) and
compile_version(version, destination, snapshot=pin, source_root=checkout).
Keep the same pinned source and compare the complete configured matrix.

Only change the authorized version YAML. Preserve inherited patches and
their order, and preserve the dependency, feature and license contract.
Use ffbuild validate for static checks; only native builds and independent
SDK consumer tests demonstrate actual build success.

# FFmpeg build tools

## Recipe planning

Build All, scheduled Master, explicit releases and automatic PR validation
call the same Build Release workflow. The root caller workflow path and event
select the authorized mode; display names do not grant production permissions.
One Ubuntu Plan runs per invocation. It generates each maintained FFmpeg Port once,
combines its content, selected Feature roots, repository Triplet declaration
and pinned resolver configuration into a SHA256 recipe identity, and compares
it with the published Data catalog. Third-party Overlay and registry Port
contents and host compiler fingerprints are not scanned by the recipe planner. Each pending variant is emitted once. The plan
and generated Ports travel together in one run/attempt artifact. Build Version
consumes them without replanning. Matrix entries contain only target IDs.
Each native Worker loads its complete target from that immutable Plan, and
loads cache configuration separately from the dependency plan. Cache routing
is not part of the target or its acceptance evidence.

Unchanged recipes skip both dependency preparation and Workers. The automatic
Master plan first compares the normalized project recipe; only a changed recipe
resolves the upstream pin. Scheduled Master and explicitly selected Master use
the real upstream commit and source checksum. A retry retains its source pin.

    python -m ffbuild gen 8.1.3
    python -m ffbuild scan 8.1.3 --output ffbuild-recipes.json
    python -m ffbuild plan 8.1.3 --state-dir data
    python -m ffbuild plan --recipe-file ffbuild-recipes.json --state-dir data

Scan and Plan do not invoke vcpkg. Explicit recipe-only Master inventories
are not buildable; the Master workflow resolves the real pin. Use --history
to include historical source-backed versions and --force to select published
recipes again. Target filters are intended for validation.

## Dependency cache

When variants need building, Plan derives global dependency profiles from
the version manifests and generates ffmpeg-deps. Compatible declaration
profiles are deduplicated; incompatible requests remain separate.

- Download cache: vcpkg tag and dependency declarations.
- Binary cache: vcpkg tag, triplet, dependency profiles and local overlay inputs.
- FFmpeg source or patch changes alone do not invalidate dependency caches.

Exact cache hits skip installation in Prepare; cache misses restore a
same-tag prefix and install the dependency profiles in isolated native roots.
Workers restore the persistent cache, then invoke ordinary vcpkg installation
for the FFmpeg and Tester packages. Native vcpkg resolves the actual ABI and
decides whether a cached package is reusable. Missing cache entries may be
compiled. Dependency preparation is an optimization, not a publication gate.
Plan owns both cache keys and their restore prefixes; Seed and Workers consume
those values rather than reconstructing them. If Seed fails, Workers can still
attempt native installation; the failed Seed job remains visible in CI.

    python -m ffbuild gen deps
    python -m ffbuild prepare --triplet x64-windows

## Local CI regression tests

Run the ordinary Python suite, then explicitly enable the native cache and
matrix tests using the vcpkg executable at the repository-pinned tag:

```powershell
python -m unittest discover -s tests
$env:FFBUILD_TEST_VCPKG_BIN = "<pinned-vcpkg-root>/vcpkg.exe"
$env:FFBUILD_TEST_NATIVE_MATRIX = "1"
python -m unittest discover -s tests -p test_recipe_native_cache.py -v
```

The cache fixture installs real native packages in isolated directories and
checks both cache reuse and a missing-feature rebuild through the Worker.
The matrix test resolves every maintained version and dependency profile with
native vcpkg, without compiling the entire matrix or submitting dependency
metadata to GitHub. For smaller local batches, set
`FFBUILD_TEST_NATIVE_MATRIX_VERSIONS` to comma-separated version names.
These opt-in checks are not production planning steps. Native FFmpeg builds,
packaging, and extracted SDK acceptance remain distinct from resolution tests.

## Packaging and publication

Build Version runs the complete requested matrix, validates installed
architecture and feature/linkage/license results, verifies the native Tester,
packages the existing distribution format and performs SDK acceptance.
A production publication must collect the exact successful planned workers
and verify distribution digests, license evidence and the complete matrix.

New records carry recipe_hash and the exact source pin. Native ABI metadata
remains informational. Historical records without matching recipe and source
identities stay readable but cannot satisfy current deduplication.
New plans, native Worker inputs and fresh publications require an exact
source pin and a project recipe hash. Historical ABI-only releases remain
readable in the catalog but never satisfy modern build lookup. Native
vcpkg ABI input files remain in the internal audit archive; an observed
ABI is not a build request or a deduplication key. A Plan must explicitly
contain the complete required matrix partitioned into scheduled and
reused rows.

The immutable distribution metadata projection and current public asset
names are shared by packaging, SDK verification, publication and the
release index. Worker history, artifact selection and exact-byte download
verification are shared by fresh publication and cross-run reuse.
Skipped executions do not replace actual Worker outcomes; any newer
root Plan prevents publication using the older Plan generation.

Recipe compilation is shared by production planning, independent PR
verification and failure reconstruction. It accepts recipe data and an
optional Master source pin, without depending on published state or
GitHub. The catalog exposes a single build lookup for the complete target
record; the planner, verifier, collector and publisher do not reconstruct
the lookup key independently.
The recipe identity combines the generated Port tree, pinned vcpkg tag and
registry configuration, requested Feature roots and selected Triplet name
and normalized CMake contents in a canonical JSON SHA256. External Overlay
content is an input to the dependency Seed cache, not an FFmpeg recipe input.
Changes only to external Overlay content do not schedule a new FFmpeg
publication automatically; explicitly force a rebuild when desired. There
is no previous-hash fallback or dual recipe identity. It contains no
ARM SDK selection, ABI tool switches, CI or test implementation. The
current verifier checks actual worker evidence against the required cases.
Master uses a non-buildable symbolic "master" Port with a version-string
manifest and zero source placeholders. Its offline Feature graph models
the open-ended development line and retains version-conditioned policy.
Actual Master builds still resolve the real numeric version, commit and
source SHA512; those exact pins remain separate from the recipe. Recent completed production runs on main may
supply individually successful workers, even when the overall run failed.
The plan retains complete required coverage, schedules only missing targets,
and records the exact worker acceptance evidence. Publication rechecks
provenance and artifact digests, retaining the original artifact build date.
Expired or mismatched evidence is a cache miss during planning; expiration
after planning requires replanning, rather than publishing incomplete assets.
Public ZIP filenames and catalog format 1 are unchanged.

    python -m ffbuild package --job-env FFBUILD_JOB --port-dir <package> --installed-root <installed> --source-tree <source>
    python -m ffbuild publish --dry-run

Ordinary PRs validate build-tool recipes and unit tests. Automatic version PRs
validate their complete version matrix without publishing or repeating the
global tool suite. A successful repair retains the original audited source
and complete build results.

### Supplemental license declarations

The root `licenses/` directory contains one standard SPDX 2.3 JSON document
per Port with missing metadata. The package `versionInfo` follows vcpkg
(version plus #port-version if nonzero), `licenseConcluded` records our
conclusion, `licenseDeclared` remains NOASSERTION, and `sourceInfo` and
`licenseComments` retain the evidence source and scope. Nonstandard terms
carry their actual text in `hasExtractedLicensingInfos`. Unresolved
terms remain NOASSERTION and block packaging. Original SPDX/copyright files
remain in the internal CI audit archive; the public ZIP contains the merged
copyright and generated SPDX SBOM. The applied declaration is recorded in
build provenance. Native known/conflicting/partially unknown expressions are not
overwritten. Existing exact-copyright pkgconf approval remains scoped.
No third-party Port or vcpkg ABI changes are needed.

A correction to a known native expression is allowed only when the local SPDX package's licenseDeclared matches the same SPDX syntax tree (ignoring AND/OR ordering), the Port version matches, and the installed copyright SHA256 matches the SPDX file checksum. The original SPDX is preserved; the normal compatibility gate still applies. glslang is the initial correction.

The reviewed Windows opengl SDK import-only Port is classified as an external system dependency only when its native SPDX has the exact reviewed recipe checksum, matching SDK notice and import-only installed payload. Its license remains NOASSERTION; SDK headers, import libraries and DLLs themselves are prohibited in release archives. Unknown system packages are not exempted.

## Release presentation

Dated Release titles include the UTC date and optional R sequence. Master is
explicitly identified in its title. The English notes describe the actual package
types, architectures, licenses, upstream source and CI run; individual asset
names and hashes remain in GitHub asset metadata and the Data catalog.


### Operational recovery

- Master retention deletes only expired public prerelease assets/Release entries,
  never Git tags. The catalog is modified only after remote deletion is confirmed;
  a failed deletion aborts the Data commit. Missing Releases are checked using
  authenticated listing, not inferred from a failed delete command.
- An interrupted upload may leave an unpublished staging session if the
  Runner is forcibly stopped or GitHub is unavailable during cleanup. Only
  the identical verified batch may resume that session. A tag written after
  complete asset verification can survive a failed final publication request.
- A publication tag includes the verified canonical batch record and its SHA256.
  The Recover Release index workflow verifies an existing public Release and
  restores its exact index row without rebuilding or uploading anything.
  Tags lacking recovery metadata and deleted/draft Releases are rejected.
- A partial GitHub job rerun consumes the same successful plan generation.
  Successful workers may contribute archives from earlier attempts of that
  generation; later failed workers or a new plan invalidate those artifacts.
  Every downloaded archive still passes the normal publisher checks.
- Same-day R2 through R99 are compared numerically throughout the catalog,
  reuse selection, and snapshot retention.

Public SPDX source information includes the pinned FFmpeg upstream identity and
checksum, CI recipe commit when available, and public dependency resource URLs
and checksums from native vcpkg SPDX. These durable pointers improve source
traceability without adding new ZIP members. They are not a corresponding
source delivery mechanism or certification of LGPL relinking obligations.

## CMake regression tests

The shared Port still uses FFmpeg's normalized vcpkg pkg-config metadata,
per-module dependency graph and topological cleanup. The installed Find module
contains only relocatable module metadata. Native MSVC package dependencies
are pinned to the matching configuration directory; bare system-library names
remain the linker's responsibility. A public Shared Binary may use the Release
DLLs for Debug, while an installed complete Debug Add-on selects Debug for
every module. A native Static Port cannot fall back between configurations.

The lightweight tests invoke production CMake (no full FFmpeg build).
Use the strict parallel runner rather than serial unittest discovery:

```powershell
$env:PYTHONPATH = "scripts"
python tests/run_cmake_contracts.py --tier quick
```

CMake and Ninja are required for consumer configuration tests; pkgconf is
required for the actual production dependency-pipeline tests. Set
`FFBUILD_TEST_PKGCONF` to a host pkgconf executable if it is not on PATH.
On a Windows host with Visual Studio 2022, opt into a small real MSVC test:

```powershell
# Set the native prerequisites described in cmake-contract-baseline.md.
python tests/run_cmake_contracts.py --tier native
```

It builds real /MT and /MTd archives, links and executes all three consumer
modes in both configurations, checks that a wrong CRT archive produces a
linker error, and checks that a missing Debug dependency cannot silently
resolve from Release. The full FFmpeg Native Tester and ZIP consumer checks
remain separate end-to-end gates. No public Static SDK is introduced.
The local static install retains its full third-party dependency graph.
Independent ARM32 Visual Studio consumers require CMake 3.27 or later and
select the exact ARM_WINDOWS_SDK through the generator platform version field.
The generated MSBuild projects must confirm that SDK before native linking.
All independent SDK discovery modes are eligible to run concurrently.
CMake delegates parallelism to the native build tool without a numeric
worker quota. Every executable is verified and its output directory released;
there is no project-defined execution deadline.
Shared SDK private link/package/compile flags are removed without changing
public requirements. The paired Port checks actual feature and license
evidence; the explicit version3 switch requires GPLv3/LGPLv3 (or nonfree
when selected). Windows pkgconf variable-path quoting is normalized for
FFmpeg's own .pc files and producer-side library resolution also handles
the quoting in existing dependency .pc files.

The parallel runner isolates each independent fixture group without a worker
quota or a project-defined deadline. Worker failures and missing cases are
unsuccessful evidence. SDK archive validation uses a space-containing
extraction path and non-interactive subprocesses.
Third-party packages' own pkg-config files are not rewritten: a direct
PkgConfig consumer of a static install still depends on their metadata
being valid. The generated CMake Config interface does not invoke pkgconf.

New SDKs also support `find_package(FFmpeg CONFIG REQUIRED)` with
`-DCMAKE_PREFIX_PATH=<sdk>`. CMake's generated version file preserves
minimum-version matching and checks target pointer width when known.
The Config and Module entries share the same target implementation;
the Native Tester and extracted SDK consumer exercise both entry points.
Previously released SDKs keep the original Find Module invocation.

See [CMake black-box contract baseline](cmake-contract-baseline.md) for the
pre-fix test matrix, native prerequisites, and deliberately failing contracts.

### Build target and batch ownership

A native BuildTarget describes exactly one recipe, source pin, and native
Feature selection. Matrix cardinality is not a build input or an immutable
Worker property. The publisher derives batch size from the required Plan
matrix, including verified reused Workers and published variants; original
artifact dates and bytes remain unchanged. The Plan reader rejects conflicting
dates and invalid target fields. Historical catalog records stay readable;
pre-contract Worker Plans with removed fields must be replanned rather than
interpreted by a compatibility path.

Version enumeration and Port-set generation are separate. CLI generation,
production planning and Repair use the same global dependency declaration
collector. Workers verify cache namespaces against the configured vcpkg Tag
and Triplet before cache restoration. The shared artifact reader rejects
creation timestamps outside known job execution bounds.

The offline architecture regression checks the static runtime import graph,
including imports inside functions. Pure version selection, artifact
reading, source-delta verification and deterministic projection no longer
import their orchestration consumers. TYPE_CHECKING-only imports are not
runtime edges.

BuildTarget now stores one exact source_pin and the resolved upstream version.
The requested Feature roots are parsed from the canonical package spec; they
are not serialized a second time. The native Worker re-derives the Feature
closure from its bound checkout before building. Source provenance consumes
the planned pin and checks tagged releases against the authored declaration.
The request date is authoritative for a version Plan, while each portable
target retains its original build date. There is no duplicate top-level
Plan date. The internal worker proof digest covers all target fields except
the derived variant ID and build date. Previous transient proofs must be
replanned; published recipe identities and archive naming remain unchanged.

### Publication boundaries

Native Workers call the offline distribution verifier directly. It verifies
ZIP layout, audit provenance, source/recipe identity, exact catalog records
and reuse bindings before the publisher is allowed to perform network
operations. Publication authorization independently compares the complete
planned target request against the configured recipe declarations, not just
the architecture/license slots. The publisher handles immutable remote
release transactions and catalog updates. There is no non-strict public
create/upload path: a partial public release or a foreign staging draft is
rejected, rather than filled in or overwritten.
Plan version counts are derived by CLI display, not stored or updated in
the acceptance contract.


The Plan's required collection is the sole owner of complete BuildTargets.
Scheduled jobs are variant IDs; reuse entries reference the same IDs with
either a published record or a Worker proof. Every target must occur exactly
once in the scheduled/reused partition. Execution and evidence consumers
resolve those references locally. Old object-shaped job/reuse plans are
rejected; the recipe inventory and public catalog formats are unchanged.


GitHub Release transport (list, find, read, JSON writes, upload, delete)
is owned by the shared GitHub module. Retention and publication use those
same operations; transaction ownership and authorization remain with their
callers. Git object reads and Git text execution use the shared process
module, with exact byte reads for pinned audit blobs and credential-filtered
environments where required. Human PR validation runs pinned Ruff lint checks over scripts and tests,
and Mypy checks build tooling for Windows and Linux (including unannotated
function bodies). Static analysis tools are not native build dependencies.
Local and remote retention share a single catalog selection and pruning
implementation; remote deletion is confirmed before any catalog mutation.


Plan generation stages the next generation separately and replaces only
the generated output namespaces after successful calculation. Replanning a
subset or an empty selection cannot retain old version Plans, Ports or
dependency seed declarations. Failed replacement restores the previous
generation; if restoration itself fails, its backup is retained for recovery.
A version Plan requires its complete request,
including the vcpkg version; the shared runtime validator is used for
artifact reads, Worker acceptance and collected repair evidence. The
native Worker recompiles its target using the trusted checkout and compares
both the complete identity and native Port tree before native execution.
This does not invoke upstream resolution, vcpkg or native ABI probes.
Packaging and local Repair share the same native CONTROL/BUILD_INFO contract,
and installed and public SDK acceptance share the exact case verifier.


Generated Ports contain one CMake policy file, constraints.cmake. The
native builder includes this file directly; Auto-Heal reads the same file.
Historical published records remain immutable; current recipe and cache
identities use only the current input contracts.


Scan, Generate, CI and local Repair use the same VersionRecipe compiler.
The compiler retains the symbolic Master recipe hash in memory and
materializes its selected source snapshot in the normal version Port
directory; a separate normalized output directory is unnecessary. CLI
and workflow output generation share the same staged directory replacement
operation. Native package names are fixed declarations, not BuildTarget
fields. The public distribution record continues to identify the package
as ffmpeg. Scheduled targets and reuse evidence are resolved together from
a single Plan index.


Target declarations contain only a Triplet and Feature roots; the native
package specification is derived from those roots. Compilation consumes a
resolved Feature graph. Invalid targets fail compilation immediately, before
a Plan is written, so successful scan and Plan records have no redundant
blocked-target collection. Version selection belongs to the CLI or workflow,
not the single-version target compiler.


### CI execution

Build All, Build Master, explicit Release dispatch and automatic PR
validation use one Plan → Seed → version-build workflow. Planning and
dependency cache preparation are visible in their respective workflows,
not hidden behind single-use composite actions. Shared Python and vcpkg
setup remain reusable actions.

Each native worker loads its target and prepares the host, restores
dependency caches, runs the native vcpkg build/test, then packages and
tests the SDK. Packaging performs installed static SDK acceptance, archive
verification and public SDK/CLI acceptance in that order. The successful
worker evidence contains the complete reports; separate SDK failure
reports are uploaded only on failure. Distribution upload, acceptance
record binding and publication remain separate operations because the
record must bind the actual uploaded artifact identity.

The sole validation-mode switch is dry_run. It disables publication, not
compilation, packaging or consumer tests. Production still requires the
complete authorized matrix and successful worker evidence.


Auto-Heal preparation, cache restore and source preflight are explicit steps
in its repair job. Preparation exports the supervisor binding once through
GITHUB_ENV; only cache settings are step outputs. Preflight verifies the
already generated baseline Port contract rather than regenerating Ports.
Workflow orchestration commands automatically emit outputs when
GITHUB_OUTPUT is present. Delivery uses the same command with --check for
the read-only approval gate, like merge and refresh. Downstream jobs use
the actual upload-artifact ID rather than reconstructing artifact names.

The four native cache restores remain explicit: GitHub's restore-keys are
fallback candidates, not a list of caches to merge. Repair needs all
selected architectures in one environment, so collapsing these into one
restore would discard useful dependency cache coverage.


Publication has one remote execution mode: a complete, authorized,
single-version production Plan. The publisher reads its verified archives
and reuse evidence, allocates the dated release tag, uploads and verifies
all assets, then publishes and records the release. The former local
partial-matrix publication path and unbound draft mode have been removed.
The publish command defaults to artifacts/, data/ and ffbuild-plan.json;
--dry-run verifies a Plan without publishing.

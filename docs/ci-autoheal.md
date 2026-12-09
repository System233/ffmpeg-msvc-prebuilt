# FFmpeg CI automatic repair

The Auto-Heal workflow is built from native GitHub Actions jobs. It does not implement a separate agent runtime or build scheduler.

| Job | Responsibility |
| --- | --- |
| Collect | Read failed patch checks or native FFmpeg jobs, original artifacts and logs from trusted runs. Record the exact repository and upstream source identities. |
| Repair | Run Pi in an isolated Windows environment, generate the selected Port, and compile representative affected variants using native vcpkg and the CMake consumer. |
| Audit | Check the complete main-relative candidate using a temporary Git index. A separate Pi instance with read-only tools reviews the actual diff, original diagnostics and repair feedback. |
| Deliver | Verify the approved candidate and original source context, then create one commit on the recorded main and replace the scoped PR head with a lease. |
| Merge | Require the current bot PR head, current main base, successful Validate gate, and trusted Git diff scope. Repaired PRs also require the delivery receipt and independent audit. If the effective recipe changed, renew the independent review before requesting a normal rebase merge. |
| Publish | Publish the original complete PR build matrix at the actual merged commit, without rebuilding. |

The repair agent has no GitHub write credentials. The native Pi extension writes assistant messages (including any reasoning text actually exposed by the provider), tool arguments, partial tool output and final results to the Actions log on stderr; print-mode stdout remains the final response. The repair agent states its evidence and decision rationale in visible progress messages. No raw provider requests or credentials are logged. A missing or empty repair report fails the job; a clean no-fix result requires an explicit `Decision: no_safe_fix`. Failed repairs retain available native build feedback as a separate artifact. The audit does not execute the candidate; it independently reviews the shared acceptance checklist and additional security requirements. Only the delivery and merge jobs request write credentials after their gates succeed. Patches already in main and every non-target YAML must remain unchanged. Unmerged patches can be edited or removed; the final candidate contains only the referenced new patches. Repair starts at the failed head but exports the complete diff from main. Each delivery replaces the PR with a single commit and the current complete report, not incremental repair history. Compatibility settings can change if the generated dependency/feature contract and required behavior are preserved. The upstream source pin must not change; Master validation uses the original failed snapshot. The approval binds input and candidate evidence. The repair commit references its exact audit run and attempt. Delivery retains the approval, verdict, PR text, commit, cumulative diff hash, source pin and normal CI recipe hashes in `repair-delivery-ATTEMPT`. Input, candidate, audit and delivery artifacts are retained for 30 days. A failed-job rerun can retain references to input artifacts from an earlier attempt.

Automatic repair processes one failed CI run and one target version at a time. Only Master build failures on main, or failed authenticated PRs adding a new stable version (or adapting Master), are eligible. A stable YAML already in main is never repaired automatically. Every eligible failed native target from the run is collected together. A failed patch check provides one version-level incident with the verified source identity, optional Master pin and ordered patch diagnostics; it does not invent failed native targets. Download and checksum errors are not source repairs. A manual dispatch with a run ID can retry the same collection; scheduled dispatch only refreshes stale proposals. Refresh uses Git's three-way merge without executing the candidate, preserving the final patch and one commit message, and requires full PR CI again. The merge gate requires exactly one commit directly on the current main; rebase merge preserves this clean history. If the inherited effective recipe changes, the successful PR CI triggers a renewed read-only audit of the actual new configuration; missing or rejected review evidence blocks automatic merge. Conflicting or changed patches require renewed repair/review. Open Master proposals are deduplicated by source pin. A branch left behind before PR creation can be recovered with a lease after checking its scope and provenance.

## Publication after merge

Bot PR validation retains its original complete build plan, date, actual checkout commit and tree in the `publication-plan` artifact. Each target artifact records the actual build checkout identity. Before merging, the existing acceptance gate checks the exact successful Validate run and attempt, verifies the plan against the accepted PR tree, and resolves all 16 unexpired target artifact IDs. Old validation runs without this evidence must run Validate again with the updated workflow.

The Publish job runs only after automatic merge on main. It resolves the actual rebased commit, downloads the recorded artifact IDs from the original Validate run, verifies the plan digest, checks that the merged commit is on main with the accepted parent and identical tree, and calls the existing release script. The source pin, build date, recipe hashes and asset sizes/digests must match. The release tag points to the merged commit, and the release notes link to the Validate run. No rebuild, extra workflow dispatch, or periodic stable-version publication scan is needed. Master remains a prerelease, including its pinned repair builds.

Publication shares the existing data-branch concurrency group. No tag or Release is created until all assets pass validation. If Publish fails after merge, rerun the failed Publish job while the original artifacts are available (five days); the existing publication batch identity supports retry without a duplicate revision. Expired or mismatched artifacts fail closed; rebuild explicitly if the original artifacts can no longer be used. Manual builds and scheduled Master builds keep their existing publication behavior.

## Dry run

Run `gh workflow run build-release.yml --ref ci -f yaml=master -f dry_run=true` to plan and check patches without compiling. A failed dry-run build triggers Auto-Heal in dry-run mode. To retry a recorded failure, use `gh workflow run auto-heal.yml --ref ci -f run=RUN_ID -f dry_run=true`; the target is taken from the failure evidence. Repair validates the ordered patches against the original source and Audit reviews the candidate. Delivery, merge and publication do not run. Existing candidate and audit artifacts retain the results. Setup and cache actions have no special dry-run configuration. Without dry_run, a non-main build still compiles but does not publish. Normal bot PR validation always compiles the full matrix.

GitHub workflow_run uses the default branch's workflow definition; automatic tests use the failed dry-run checkout, while manual retries use the selected ref. For runs with multiple failed versions, dry-run collection selects one target, as in production.

Local investigation uses the same independent scripts as normal builds:

```powershell
python scripts/generate.py 8.1.3
python scripts/generate.py master --pin pin.json
& "$env:VCPKG_ROOT/vcpkg.exe" install "ffmpeg[all-gpl]" --triplet=x64-windows --overlay-ports=_work/generated-ports/ffmpeg-8-1-3 --overlay-ports=ports --overlay-triplets=triplets --x-abi-tools-use-exact-versions
```

Use separate native install, package and buildtree directories for each representative variant. The repair report explains actual results and unresolved failures. The independent full PR CI, not the agent's report, is the build acceptance gate.

The rewritten workflow requires remote end-to-end validation before deployment.

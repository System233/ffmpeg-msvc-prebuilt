# FFmpeg CI Auto-Heal

## Workflow

Auto-Heal repairs failed FFmpeg source builds. It reuses the existing ffbuild
planner, native vcpkg dependency Seed, and MSVC build helpers. Standard PR CI
is the independent build and test gate; there is no second verification matrix.

| Job | Responsibility | Output |
| --- | --- | --- |
| Triage | Identify the exact failed version, build plan, variant and logs. | Triage report |
| Repair | Investigate errors, modify the allowed recipe/patches, and build representative variants with Pi. | Candidate diff, local feedback, repair report |
| Audit | Independently review scope, upstream patches, dependency/feature/license contracts and security. | Approval or rejection, audit report |
| Deliver | Apply only the approved diff to the matching PR branch; create a PR only when no automatic PR owns the version. | PR commit |
| Merge | After ordinary PR Validate passes the complete matrix, check the exact head, current main inputs and matching audit, then squash merge. | Merged PR |

The first four jobs form the repair path. Merge runs separately after a
successful Validate event; it is not a prerequisite for Repair.

Build Release invokes Auto-Heal for its own failed production version, without
waiting for sibling versions. Automatic version PRs trigger it after Validate
completes. Manual dispatch identifies a completed run and version. Human/fork
PRs and failures in shared planning, downloads, Seed, runner infrastructure,
packaging or publication do not enter source repair on their own. A separately diagnosed source failure in another variant is still eligible; retain all other failures in the report, and require every variant to pass normal PR CI.

New-version proposals first run ordinary PR CI. If compilation fails, Repair
updates that existing proposal; no new PR containing the same broken version
is created. Production failures are repaired and audited before creating a
repair PR. Failed PR CI may trigger another scoped repair round; the existing
two-repair limit counts only actual bot repair commits, not merges from main.
Repair also stops after three incomplete Agent turns. The normal GitHub Actions limits apply; Auto-Heal adds no job timeout.

## Repair constraints

The Agent may modify only the failed version YAML and newly added,
version-exclusive FFmpeg patches. Existing patches, inherited recipes,
third-party Ports, CI/workflow code, and unrelated versions are outside scope.
The existing dependency/feature/license contract must be preserved.

Repair starts from the exact authenticated failed checkout (the CI merge tree
for a PR), restores the pinned dependency environment, and performs actual
native builds. The final candidate must match the tree of a successful
representative build. Local feedback is not independent approval; no additional
validation-plan or self-issued verification receipt is required. Standard PR CI
proves all variants pass.

If the failure cannot be fixed within scope, the Agent restores the baseline
and reports Decision: no_safe_fix. Nothing is delivered.

Audit runs with trusted repository code in a separate read-only job. It
replays the candidate as inert Git data, checks the actual changes and
contract, and uses an independent model to review the whole PR diff. It
does not execute candidate code or rebuild it. Approval binds the exact source
build, candidate tree, patch and report. Rejection/inconclusive prevents
delivery. Repair and Audit have no GitHub write credentials.

Delivery checks approval before requesting an App token, verifies the
destination head and applies the exact patch without executing candidate code.
It pushes normally, never force-pushes, and cannot overwrite a moved PR. A retry reuses an existing commit only when its parent, message, bot author and actual tree match the approved patch. A pushed branch without a PR can resume PR creation.
Commit messages retain only source-run and audit-run pointers. PR comments
explain the fix; they are not state or authorization records. Ordinary Git
history and GitHub run/PR state replace the old ledger. Main sync merges
do not consume repair rounds or require a linear commit chain.

Merge always uses squash. The independent Audit Agent writes the concrete repair title and final body from the cumulative PR diff, and Deliver uses that title for its repair commit. Merge reads the verified audit record, not the PR title or intermediate commit messages. New versions use feat(ffmpeg): add VERSION; their repaired proposals retain the audited technical body. An untouched version proposal has no repair body. Missing or invalid audit messages block delivery and merge; no generic fallback is generated. Internal repair history stays in the PR, not main. Merge requires the complete standard PR matrix, exact validated head and
compatible current main inputs. For a repair, it loads the independent audit
artifact referenced by the latest repair commit and checks the audited diff.
An untouched trusted version proposal needs ordinary CI, not a repair audit.
If build inputs changed or the audit artifact is unavailable, automatic merge
is withheld. After merge, production builds and publication continue under
the existing release rules.

## Observing a repair

Open the Auto-Heal run in GitHub Actions:

- Triage prints failed target counts, classification, eligibility and next step.
- Repair prints Agent tool actions and selected live build feedback, and exports
  a progress log plus each native attempt's helper, compiler and result logs. Private model transcripts,
  arbitrary tool arguments and credentials are not published.
- Audit reads the attempt-specific native logs as untrusted supporting evidence and prints scope/contract checks and the independent verdict.
- Deliver prints whether a candidate was submitted. Full PR CI is still pending.
- Merge runs only after full successful PR CI.

Download the attempt-specific artifacts:

- autoheal-triage: original failed run, target and diagnostic references.
- autoheal-proposal: repair.patch, manifest.json and repair-report.md.
- autoheal-repair-log: progress.log and per-attempt native build/helper snapshots; diagnostic only. Missing log uploads or individual context reads do not automatically reject a candidate; the auditor must assess whether the remaining evidence is sufficient.
- autoheal-audit: audit.json and audit-report.md; retained for 30 days.

Source build logs remain in the original run. A failed explanatory comment
does not block repair or validation. If a new branch was pushed but PR creation failed, rerun Deliver; it verifies the existing commit and resumes PR creation without pushing again.

## Commands

    python -m ffbuild autoheal triage --run-id RUN --yaml VERSION --attempt N
    python -m ffbuild autoheal inspect --triage autoheal-triage.json

Inside a prepared Repair Runner:

    python -m ffbuild autoheal status
    python -m ffbuild autoheal build "ffmpeg[all-gpl]:x64-windows"
    python -m ffbuild autoheal check-worktree

The Agent uses build, test and smoke for local feedback. The workflow owns
prepare, repair, audit, audit-gate, deliver and merge. Never use those steps to
publish an unverified release or bypass normal PR CI.

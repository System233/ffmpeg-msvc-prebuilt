# FFmpeg CI Auto-Heal

## Workflow

Auto-Heal collects current failed version builds after completed Build All,
Build Release, Build Master and Validate runs. Manual dispatch and a periodic
scan use the same entry point. One global concurrency lock protects the scan
and repair transaction; events are wake-ups, not a durable task ledger.

| Job | Responsibility |
| --- | --- |
| Collect | Read current main, open automatic PRs and recent CI; retain complete Plan identities, individual failures, original logs and successful sibling evidence. |
| Repair | Prepare one shared dependency environment, reproduce all authorized versions, and let one Agent commit the feasible repairs. |
| Audit | Reconstruct the authenticated baseline and project candidate commits onto their real PR destinations; review the complete exact sequence independently. |
| Deliver | Verify the audited sequence before acquiring write credentials, and push only the exact approved heads. |
| Merge | Require the latest successful complete PR acceptance, exact head and current base, strict main protection and rebase merge. |
| Refresh Audit | Reproject an approved stale PR without changing its commit deltas. Reuse the prior audit only for identical effective recipes and control inputs; otherwise independently review the new context. |
| Refresh | Verify the exact read-only refresh record, update the leased head and require a new Validate run. |

The original build and test contract stays independent. A four-version PR
has four complete acceptance matrices but only targets lacking current
accepted evidence are scheduled. Shared dependency Seed runs only when native
workers are needed. A regenerated Plan can reuse successful Workers from
earlier attempts of the same run, including forced retries. The last actual
execution is authoritative; a newer failed execution cannot be replaced by
an older success. Each hit remains bound to its original Plan generation,
source and artifact digests. A new force dispatch does not reuse other runs. Ordinary human PRs continue tool validation.

## Repair constraints

Only authorized version YAML declarations and newly added source patches may
change. Existing patches and source pins are immutable. Shared new patches
must be introduced by an owning version before dependent version commits.
The existing dependency, feature and license contract must be preserved.
CI code, third-party Ports, testers and unrelated versions are outside scope.

One final linear commit per completed version; the Agent owns its actual
technical title and body. It may amend or rebase its local commits. Build and
consumer evidence is specific to the pinned effective recipe and target,
not unrelated sibling commits. Each version/triplet/feature selection has
an isolated native install and build directory. The ordinary cache may fill
missing dependencies without changing their recipes.

The Agent continues while source or native evidence progresses. Unresolved
versions and their blockers must be reported. A partial result can include
only completed commits with current native feedback. If no authorized fix
is possible, restore the baseline and report Decision: no_safe_fix.

Audit never executes candidate code or repeats native builds. It reviews the
exact projected commit chain, original failure evidence, representative
feedback, cumulative diff, dependency/feature/license contract and security.
Rejected patch owners block their dependent commits. A partial stable batch
is independently reviewed again after dependency-closed reprojection.

Existing PR ownership is preserved. New stable repairs share one batch PR;
Master retains its own pinned proposal. Delivery does not create replacement
commit messages. Updates use an exact force-with-lease, so an independently
moved branch is never silently overwritten. A pushed branch can be reused
only if its head already equals the exact approved candidate. The PR audit
link locates an immutable trusted workflow artifact; the PR text itself is
not approval authority.

Merge uses rebase and the exact accepted head. It requires readable strict
main branch protection, enforcement for administrators, GitHub Actions'
all-checks-passed required check, and no configured PR bypass allowances.
If these settings cannot be established or the base/head moves, the writer
does not merge. This workflow does not modify repository protection settings.

Refresh reconstructs the exact commit sequence without executing it. It checks
old and new heads again before the leased update. A clean byte-identical
projection with changed effective recipes or control inputs is reviewed
independently in its new context. Historical native results are not claimed
as current evidence. Full PR CI must validate all invalidated targets.
Conflicting deltas, changed source pins or failed policy/audit checks are
deferred. Scanner proposals with changed inputs must be regenerated from
their trusted source, rather than automatically altering their declaration.

After a Master repair is merged, Build All resolves the source pin from the
merged proposal and its independently accepted Plan, before ordinary upstream
resolution. Available accepted Worker artifacts are reused byte-for-byte;
compliance provenance must match the original Worker commit, not a fabricated
main build. Once the repaired recipe has been published, ordinary periodic
Master refresh resumes. A missing required acceptance or audit record blocks
this promotion. Historical single-version repair protocols are not accepted.

## Evidence

Attempt-specific artifacts:
- autoheal-collect: full collected Plan/log evidence and collection index.
- autoheal-candidate: candidate.bundle, series.json, repair.json and repair-report.md.
- autoheal-repair-logs: progress and native helper/compiler evidence, not private model transcripts.
- autoheal-audit: audit.json and audit-report.md, retained for 30 days.

The original failed worker logs remain part of the collection even when a
later build succeeds. Candidate and audit digests are supplied by separate
trusted workflow stages. Expired or changed evidence is not a cache hit or
merge authorization.

## Commands

    python -m ffbuild autoheal collect --output collection

Inside a prepared Repair Runner:

    python -m ffbuild autoheal status
    python -m ffbuild autoheal build 8.1.3 "ffmpeg[all-gpl]:x64-windows"
    python -m ffbuild autoheal check-worktree

The workflow owns prepare, repair, audit, audit-gate, deliver, merge, refresh-audit and refresh.
Never use those steps to publish unverified releases or bypass PR CI.

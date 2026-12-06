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

## Acceptance contract

A PR's final gate uses the trusted base checkout to regenerate the exact
required rows from the verified merge commit's YAML and patch blobs. It
does not execute candidate scripts. The expected Feature closure, native
target matrix, recipe identity and upstream pin must
match the Plan, including an independently approved Master pin.

The compact worker acceptance record contains the SDK case results, not
just a report hash or a count. The producer and final verifier both require
the exact public archive case set (Binary, Debug overlay, removed Debug,
and requested CLI) plus the installed SDK cases for static targets.
Missing, duplicate, unexpected, failed or unsupported runtime results are
rejected. x86/x64 runtime execution cannot be skipped; cross-architecture
runtime skips must explicitly state host incompatibility. The record
also requires the exact Binary/Debug, metadata and internal audit assets.

Public archive validation checks the distribution metadata against the
planned target before running the native consumer. Each archive stage has
its own CMake build tree. A failed pre-build cleanup cannot turn a stale
executable into a passing result; best-effort cleanup after validation
still does not invalidate completed evidence.

These gates use the same production recipe compiler and native consumer
implementation, with independent inputs and independently enumerated
case-oracle tests. They do not provide OS-level isolation from malicious
code running inside a native Worker. A scoped source audit and separate
trusted PR gate remain essential. Native consumer probes validate SDK
integration, not full FFmpeg codec/filter behavior.

The GitHub API adapter owns production workflow identity and bounded
run discovery. Display names are not used to authenticate production
runs. Required execution steps use stable workflow IDs; the verifier
maps them to REST-visible names using the authenticated producer commit's
workflow definition. The final PR gate uses the authenticated base commit.
Historical Git blobs are read as data and never executed. Missing producer
objects or stable step IDs fail closed, without a fallback name table.
All version Plan readers share structural, generation and path checks;
authorization and repository-commit checks remain specific to each caller.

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
- autoheal-repair-logs: live progress, structured Agent trace, and native helper/compiler evidence; not raw model transcripts.
- autoheal-audit: audit.json and audit-report.md, retained for 30 days.

### Debugging a repair

In GitHub Actions, open FFmpeg Auto-Heal → repair → Investigate, build and
commit with Pi. The step shows the actual shell commands, file operation
paths, incremental command output, status, elapsed time, and public Agent
updates. Responses public reasoning summaries are labeled `[Summary]` when
the configured model provides them. Raw or encrypted reasoning, private
session state, and file-write payloads are not published.

Download `autoheal-repair-logs-a<attempt>` after the run (including failed
repairs) for:

- `progress.log`: the human-readable timeline across all Pi turns.
- `agent-trace.jsonl`: UTC timestamp, turn, event, tool call identity, actual
  command/path, output, status and exit code when Pi supplies it. Output
  events either append to or replace the previous tool output; a
  `tool_result` event contains Pi's larger final structured result, if
  different from its streaming result.
- `repair-report.md` and `build-logs/`: repair conclusions and native
  compiler evidence.

The trace recognizes common credential formats without reading secret values, neutralizes
terminal control sequences and workflow commands, and marks tool output
truncated by Pi. It is diagnostic evidence, not an acceptance certificate.
Do not print secrets during repair.

### Credential boundary

The repair uses the existing `OPENAI_BASE_URL`, `OPENAI_MODEL` and Actions
secret `OPENAI_API_KEY`. No gateway, additional provider or service is needed.
The Python supervisor starts one native Pi RPC process using OS environment
inheritance and removes credential variables from its own environment by
name before running Git or native helpers. It never reads, copies, compares
or logs the key value. The trusted Pi extension registers the Responses
provider in memory and immediately removes the key from its process
environment before model/tool execution. Subsequent turns use the same Pi
process through JSONL RPC, without re-injecting credentials.
No literal credential is written to the provider configuration or session
artifacts. Shell tools and their child processes inherit an environment
without the API key. The separate trusted audit HTTP client is unchanged.

This is an environment and application-level boundary, not an OS sandbox:
arbitrary code running as the same OS user is not isolated from other
processes' memory. Never inspect credentials or authentication state during
repair. The log reader recognizes credential syntax without consulting
any secret value or store.

For supported GPT-5 and o-series models the Responses extension requests the
public reasoning summary automatically. Set the repository Actions variable
`OPENAI_REASONING_SUMMARY` to `auto` to opt in for a compatible custom model,
or `off` if the provider rejects the summary parameter. The existing reasoning
effort is unchanged. Public Agent technical updates are recorded even if the
provider does not return a summary.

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

The workflow owns prepare, preflight, repair, audit, deliver, merge, refresh-audit and refresh. Deliver, merge and refresh use --check for their read-only gates.
Never use those steps to publish unverified releases or bypass PR CI.

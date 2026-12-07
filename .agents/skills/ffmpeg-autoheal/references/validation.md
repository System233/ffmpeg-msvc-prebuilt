# Candidate acceptance and reporting

## Evidence and validation methods

The [acceptance checklist](../SKILL.md) defines the required outcomes. The methods below explain how to establish evidence; they are not a prescribed execution sequence. Equivalent evidence is acceptable where it establishes the same result, but actual native build and applicable consumer validation remain required.

- Reproduce or explain the causal source/build failures. Account for every failed variant, identify independent out-of-scope errors and missing evidence explicitly; do not claim those variants passed. For source/patch edits, establish the baseline patch state up to the error and verify the complete candidate chain from pristine verified source. Ordered replay or equivalent native-build evidence may establish patch applicability; preserve the still-required patch semantics.
- Regenerate the target Port with the original pin. Check actual options, manifest dependencies, constraints, all target closures, and patch order against baseline. Confirm the change preserves requested capabilities, license, linkage, architecture and upstream identity. New feature names alone are not evidence of correctness.
- `python scripts/generate.py VERSION` validates generation of the selected Port. For Master pass `--pin` with the incident's recorded snapshot. Generation is not proof that the patch series compiles.
- Check `git diff` against the authorized recipes and newly added patches; never edit the incident context or validation scripts.
- `git diff` and `git diff --check` help verify the exact candidate; leave only authorized source changes in the working tree. Retain actual native build logs. The workflow exports the final patch and Delivery submits only the independently audited candidate. If checks fail, correct within scope or restore only your own candidate changes to the original baseline and decline.

## Native verification

Use native vcpkg install with the recorded package specification, generated overlay Port, declared Triplet and separate installed, packages and buildtrees for each representative variant. Run scripts/sdk.py against the installed SDK.
Prefer GPL or nonfree shared, static for static-only failure groups, and LGPL
only when needed for an LGPL-specific failure. Select an affected architecture; prefer x64 for architecture-independent failures when available. Nonfree may require dependencies not present in the shared cache. Avoid rebuilding the entire production matrix.
Explain representative coverage in the repair report. Select enough actual builds to address each distinct observed failure; do not run the entire matrix merely for local feedback. The standard PR CI independently tests the complete matrix.

Tester compile/link and PE/COFF inspection apply to all targets. Execute
Tester/CLI and encoding smoke tests only when the host supports the target
machine. A skipped cross-architecture runtime is not a runtime pass.

## Repair report

Write an untracked fix_report.md in English. Use a concise natural-language report including observed root cause, source identity, affected variants, changed files, rationale, actual native build/test commands and results, and limitations. The report is explanatory evidence, not an approval receipt. No exact field schema or validation-plan.json is required. Full PR CI is pending until GitHub completes it.

If no authorized repair exists, restore the baseline and write Decision: no_safe_fix with the observed blockers and investigation. Do not leave candidate changes. Native vcpkg may compile cache-missing dependencies. Do not modify third-party dependencies. No remote push, PR creation, merge or publication is allowed in Repair. Independent audit checks the actual patch before Delivery; the complete configured PR matrix and consumer tests remain the merge gate.

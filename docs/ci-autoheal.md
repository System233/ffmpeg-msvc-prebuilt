# FFmpeg CI automatic repair

The Auto-Heal workflow is built from native GitHub Actions jobs. It does not implement a separate agent runtime or build scheduler.

| Job | Responsibility |
| --- | --- |
| Collect | Read failed native FFmpeg jobs, original artifacts and logs from trusted runs. Record the exact repository and upstream source identities. |
| Repair | Run Pi in an isolated Windows environment, generate the selected Port, and compile representative affected variants using native vcpkg and the CMake consumer. |
| Audit | Check the candidate patch against the trusted base using a temporary Git index. A separate Pi instance with read-only tools reviews the actual diff, original diagnostics and repair feedback. |
| Deliver | Verify the approved candidate and original source context, then use the bot credentials to create or update a scoped PR. |
| Merge | Require the current bot PR head, current main base, successful Validate gate, and trusted Git diff scope before requesting a normal rebase merge. |

The repair agent has no GitHub write credentials. The audit does not execute the candidate. Only the delivery and merge jobs request write credentials after their gates succeed. Existing patches must remain unchanged. The upstream source pin must not change; Master validation uses the original failed snapshot.

Main build failures and current authenticated bot proposal failures are collected. A scheduled scan covers current main failures. Scheduled refresh uses Git's three-way merge to rebase a stale proposal without executing it. Only byte-identical cumulative patches are refreshed automatically, then full PR CI runs again. Conflicting or changed patches require renewed review.

Local investigation uses the same independent scripts as normal builds:

```powershell
python scripts/generate.py 8.1.3
python scripts/generate.py master --pin pin.json
& "$env:VCPKG_ROOT/vcpkg.exe" install "ffmpeg[all-gpl]" --triplet=x64-windows --overlay-ports=_work/generated-ports/ffmpeg-8-1-3 --overlay-ports=ports --overlay-triplets=triplets --x-abi-tools-use-exact-versions
```

Use separate native install, package and buildtree directories for each representative variant. The repair report explains actual results and unresolved failures. The independent full PR CI, not the agent's report, is the build acceptance gate.

The rewritten workflow requires remote end-to-end validation before deployment.

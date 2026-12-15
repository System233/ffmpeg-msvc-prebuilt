# Licenses and redistribution

## Choosing a license

Choose GPL or LGPL according to your application's linking and distribution model.

| Build | Meaning |
|---|---|
| GPL | May include GPL components such as x264 and x265; comply with applicable GPL terms. |
| LGPL | Excludes components incompatible with LGPL, for applications requiring LGPL libraries. |
| Nonfree | For local builds only; resulting binaries are unredistributable. |

Run `ffmpeg -buildconf` to inspect configuration and `ffmpeg -encoders` to inspect available encoders.

## Historical LGPL builds

Historical LGPL builds have license compatibility issues involving LAME's MPGLIB decoder, Lensfun, and OpenSSL support in FFmpeg 3.4. If your project requires LGPL libraries, choose a corrected build and avoid archives carrying a license warning. See the [licensing notice in the update history](../history/#legacy-lgpl-builds) for the fixes.

The [November 28 CI rebuild](../history/#historical-ci-rebuild) did not resolve these known licensing issues. Updated checksums identify the current archives; they do not establish license compliance.

## Redistribution checklist

When embedding FFmpeg or distributing its binaries with your application:

1. Identify the actual build, components and applicable licenses.
2. Preserve required license texts, copyright notices and other attribution.
3. Meet applicable corresponding-source obligations, including relevant modifications and build materials.
4. Evaluate the linking and distribution model; where applicable, meet LGPL requirements for library replacement or relinking.
5. Review independent third-party license requirements.

## License files in archives

Updated build artifacts include:

| File | Purpose |
|---|---|
| `LICENSE.txt` | Primary license |
| `share/ffmpeg/copyright` | Combined copyright notices |
| `share/ffmpeg/sbom.spdx.json` | SPDX 2.3 dependency information |

Publication checks the license compatibility of FFmpeg and its dependencies. The SBOM lists installed dependencies and their licenses.

For custom components, see the [feature reference](../reference/) and [self-build guide](../self-build/).

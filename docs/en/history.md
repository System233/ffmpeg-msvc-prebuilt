# Update history

## 2026-12-11

- Added a vcpkg wrapper to build a selected FFmpeg version with one command and automatically isolate its installation directory.

## 2026-11-27

- Added license warnings to historical LGPL builds.

## 2026-11-26

- Replaced complete Shared Develop archives with differential Debug add-ons to reduce duplicate distribution.
- Added SDK integration tests and debug symbol matching checks.
- Reworked automated build repair to improve failure diagnosis and repair strategies.

## 2026-11-25

- Reworked the build and publication system to support independent builds of multiple versions, incremental publication and dependency cache reuse.
- Added license compatibility and publication artifact checks, with third-party copyright notices and SPDX dependency information for build artifacts.

## 2026-11-22

### Legacy LGPL builds

- **LAME / MPGLIB:** The FFmpeg 8.1.3 x64 Shared LGPL build included code from the GPL MPGLIB decoder. The fix removes this decoder while retaining MP3 encoding.
- **Lensfun:** Restricted the lensfun filter to GPL builds.
- **FFmpeg 3.4 / OpenSSL:** Corrected the historical 3.4.14 LGPL build configuration by excluding OpenSSL support requiring nonfree.

Choose a corrected build for projects requiring LGPL libraries. See [Licenses and redistribution](../licenses/).

## 2026-11-20

- Added FFmpeg 9.1 build support.

## 2026-11-06

- Fixed commit reference resolution when downloading Master source code.

## 2026-11-05

- Fixed static operation table generation during Master ARM64 cross-compilation.

## 2026-10-23

- Adapted Master builds to the removal of the OpenGL configuration option.

## 2026-09-21

- Added FFmpeg 8.1.3 build support.

## 2026-09-19

- Added FFmpeg 9.0.2 build support.

## 2026-08-12

- Added FFmpeg 9.0.1 build support.

## 2026-06-23

- Added FFmpeg compilation and linking integration tests.

## 2026-06-22

- Added FFmpeg 4.4.8, 5.1.7, 5.1.9, 5.1.10 and 6.1.6 build support.
- Introduced automated build repair.

## 2026-06-21

- Migrated the build pipeline to a vcpkg-based build system.
- Added FFmpeg 7.1.5 and 8.1.2 build support.

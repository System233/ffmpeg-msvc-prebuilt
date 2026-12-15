# Integration

## Automatic integration (recommended)

Open the [home page](../), select a shared SDK, and choose CMake, vcpkg or Meson as the acquisition method. The Developer integration section on version and build detail pages also provides configuration for the exact build. Add the generated configuration to your existing project to obtain the selected prebuilt SDK automatically, with SHA256 verification of downloaded archives.

- **CMake**: Use CMake 3.24 or later. Create the generated `cmake/FFmpegConfig.cmake` in your project root, add the `CMakeLists.txt` fragment to your existing project, and link your target to `FFmpeg::FFmpeg`. CMake obtains, verifies and loads the SDK during configuration. Match the target architecture to the selected SDK.
- **vcpkg / Visual Studio**: For a new project, initialize the manifest and default registry baseline with `vcpkg new --application --single-file`. Merge the generated configuration into `vcpkg.json`, adding the FFmpeg registry, dependency and version override while preserving the existing default registry and baseline. For an existing manifest without a default registry baseline, run `vcpkg x-update-baseline --add-initial-baseline` before merging. If using a separate `vcpkg-configuration.json`, put the registry entry there instead of embedding it. Installing manifest dependencies automatically obtains and installs the selected SDK. Your project's target triplet determines the architecture.
- **Meson**: Install CMake 3.24 or later. Create the generated `cmake/FFmpegConfig.cmake` in your project root, add the `meson.build` fragment to your existing project, and add `ffmpeg` to your target's `dependencies`. Meson uses CMake to obtain, verify and load the SDK during configuration. Match the target architecture to the selected SDK. Run with `meson devenv -C build`.

The home page provides integration fragments, not complete application projects. The example build below shows how to consume the dependency. For automatic acquisition, use the generated configuration and dependency fragment instead of manually setting an SDK prefix.

Generated integration configurations include FFmpeg's debug libraries and symbols by default. Clear the Debug option next to the affected file name to generate a configuration that obtains only Binary. The application's Debug build configuration alone does not request the add-on. Direct downloads still offer Binary and Debug separately. For customized or Nonfree builds, [build from source](../self-build/).

## Manual integration

The following instructions apply to projects that already have an extracted SDK.

## Prerequisites

Download **Shared Binary** for the target application's architecture, [verify the ZIP](../guide/#verifying-downloads), and extract it, for example to `C:\Tools\ffmpeg`. The SDK root should contain `bin/`, `lib/`, `include/` and `share/ffmpeg/`. A complete static SDK is too large to distribute, so Static archives contain command-line tools only. For static linking, [build from source](../self-build/).

## Minimal version

Use CMake 3.21+ and MSVC. Create these two files in your project directory.

**CMakeLists.txt**

```cmake
cmake_minimum_required(VERSION 3.21)
project(myapp C)

find_package(FFmpeg CONFIG REQUIRED)

add_executable(myapp main.c)
target_link_libraries(myapp PRIVATE FFmpeg::FFmpeg)
```

**main.c**

```c
#include <stdio.h>
#include <libavutil/avutil.h>

int main(void) {
    puts(av_version_info());
    return 0;
}
```

Configure, build and run in PowerShell (Visual Studio multi-config generator, x64):

```powershell
cmake -S . -B build -A x64 "-DCMAKE_PREFIX_PATH=C:/Tools/ffmpeg"
cmake --build build --config Release
$env:Path = "C:\Tools\ffmpeg\bin;$env:Path"
.\build\Release\myapp.exe
```

For older archives without `FFmpegConfig.cmake`, see [the original discovery method](#how-it-works).

The program should print the FFmpeg version. For ARM64, x86 or ARM, select the matching generator platform (Win32 for x86). With Ninja or similar generators, use the matching MSVC toolchain environment and omit `-A`.

## With DLL deployment (Windows shared builds)

Append this to the CMakeLists.txt above. It copies matching DLLs after building, so you need not change PATH at runtime, and includes them on installation.

```cmake
add_custom_command(TARGET myapp POST_BUILD
    COMMAND ${CMAKE_COMMAND} -E copy_if_different
        "$<TARGET_RUNTIME_DLLS:myapp>" "$<TARGET_FILE_DIR:myapp>"
    COMMAND_EXPAND_LISTS
)
install(TARGETS myapp RUNTIME DESTINATION bin)
install(FILES $<TARGET_RUNTIME_DLLS:myapp> DESTINATION bin)
```

```powershell
cmake --build build --config Release
cmake --install build --config Release --prefix dist
.\dist\bin\myapp.exe
```

Before distributing your application, read [Licenses and redistribution](../licenses/).

## Debug builds and symbols

1. Extract Debug from the same build batch, architecture, license and linkage over Shared Binary. An older complete Develop archive can be used directly instead.
2. Reconfigure and run `cmake --build build --config Debug`. If automatic deployment is enabled, run the application from the Debug output directory.
3. In Visual Studio, open Debug > Windows > Modules and verify the loaded DLLs and PDBs match.

The updated CMake module selects Debug libraries when a complete Debug library/DLL set is available; otherwise it uses Release libraries. The Debug archive supplies Release DLL PDBs in `bin/` and Debug DLLs/PDBs in `debug/bin/`. Never mix libraries or symbols from unrelated builds.

## Other linking methods

To link only selected modules, replace the link command with:

```cmake
target_link_libraries(myapp PRIVATE
    FFmpeg::avformat FFmpeg::avcodec FFmpeg::avutil
)
```

Legacy projects can use `${FFMPEG_INCLUDE_DIRS}` and `${FFMPEG_LIBRARIES}`. Without CMake, add `include/` and `lib/` to your compiler/linker configuration, link the required import libraries, and deploy matching DLLs from `bin/`. Variable-based linking does not provide imported-target DLL discovery; deploy DLLs manually.

## How it works

`CMAKE_PREFIX_PATH` points to the SDK root; CMake locates its `FFmpegConfig.cmake`. Both discovery modes use the same imported targets and configuration-selection logic. `TARGET_RUNTIME_DLLS` resolves DLLs from those targets. Reconfigure after changing SDKs.

For older SDKs without `FFmpegConfig.cmake`, use Module Mode and pass `-DFFMPEG_ROOT=C:/Tools/ffmpeg`:

```cmake
list(APPEND CMAKE_MODULE_PATH "${FFMPEG_ROOT}/share/ffmpeg")
find_package(FFmpeg MODULE REQUIRED)
```

## Available targets

| Target | Purpose |
|---|---|
| `FFmpeg::FFmpeg` | All available modules |
| `FFmpeg::avutil` | Common utilities |
| `FFmpeg::avcodec` | Codecs |
| `FFmpeg::avformat` | Muxing and demuxing |
| `FFmpeg::avfilter` | Filters |
| `FFmpeg::avdevice` | Device I/O |
| `FFmpeg::swresample` | Audio resampling |
| `FFmpeg::swscale` | Scaling and color conversion |

Legacy names such as `FFMPEG::ffmpeg` and `FFMPEG::avcodec` remain supported. Availability depends on version and build configuration.

## Available variables

| Variable | Description |
|---|---|
| `FFmpeg_FOUND` / `FFmpeg_VERSION` | Standard discovery result / version |
| `FFMPEG_FOUND` / `FFMPEG_VERSION` | Legacy aliases when the package is loaded |
| `FFMPEG_INCLUDE_DIRS` | Header search paths |
| `FFMPEG_LIBRARY_DIRS` | Library search paths |
| `FFMPEG_LIBRARIES` / `FFMPEG_LIBRARY` | Library list |

Per-module variables use the prefix `FFMPEG_lib<name>_`, e.g. `FFMPEG_libavcodec_LIBRARY_RELEASE`. Suffixes include `FOUND`, `INCLUDE_DIRS`, `LIBRARY`, `LIBRARY_RELEASE`, `LIBRARY_DEBUG`, `VERSION`, `DLL_RELEASE`, `DLL_DEBUG` and `DEPS_LIBRARY`, depending on the module and build.

See the [repository examples](https://github.com/System233/ffmpeg-msvc-prebuilt/tree/main/examples) for a complete media information application.

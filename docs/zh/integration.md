# 开发集成

## 自动集成（推荐）

打开[首页](../)，选择共享库 SDK，再选择 CMake、vcpkg 或 Meson 获取方式。版本及构建详情页的「开发集成」区域也提供对应发行批次的配置。将生成的配置加入现有项目，即可自动获取指定批次的预编译 SDK，下载时校验 SHA256。

- **CMake**：使用 CMake 3.24 或更高版本。在项目根目录创建生成的 `cmake/FFmpegConfig.cmake`，将 `CMakeLists.txt` 片段加入现有项目，并将应用目标链接到 `FFmpeg::FFmpeg`。配置项目时自动获取、校验并加载 SDK，目标架构须与所选 SDK 一致。
- **vcpkg / Visual Studio**：新项目先执行 `vcpkg new --application --single-file` 初始化清单及默认注册表基线。将生成的配置合并至项目根目录的 `vcpkg.json`，添加 FFmpeg 注册表、依赖及版本覆盖，保留项目原有的默认 Registry 和 Baseline。已有清单未指定默认注册表基线时，可在合并前执行 `vcpkg x-update-baseline --add-initial-baseline`。若已有独立 `vcpkg-configuration.json`，则将注册表条目合并至该文件，不重复内嵌。使用清单模式安装依赖时自动获取并安装所选 SDK，目标架构由项目使用的 Triplet 决定。
- **Meson**：安装 CMake 3.24 或更高版本。在项目根目录创建生成的 `cmake/FFmpegConfig.cmake`，将 `meson.build` 片段加入现有项目，并将 `ffmpeg` 加入应用目标的 `dependencies`。Meson 配置项目时通过 CMake 自动获取、校验并加载 SDK，目标架构须与所选 SDK 一致。通过 `meson devenv -C build` 运行。

首页提供的是集成片段，而不是完整的应用工程。下文是示例构建，用于演示如何消费依赖。采用自动获取时，使用生成的配置和依赖片段，无需手动指定 SDK 路径。

生成的集成配置默认包含 FFmpeg 调试库与符号。取消文件名旁的 Debug 选项即可生成仅获取二进制包的配置；应用使用 Debug 构建配置本身不会自动获取额外调试包。直接下载时仍可分别选择二进制包和调试包。裁剪组件或 Nonfree 请[自行构建](../self-build/)。

## 手动集成

以下说明适用于已经下载并解压 SDK 的项目。

## 前置条件

下载与目标应用架构一致的 **共享库二进制**，按[使用指南](../guide/#下载完整性校验)校验后解压。例如 `C:\Tools\ffmpeg`，该目录应包含 `bin/`、`lib/`、`include/` 和 `share/ffmpeg/`。完整静态 SDK 体积过大，静态库构建仅分发命令行工具；静态链接开发请[自行构建](../self-build/)。

## 最小版本

使用 CMake 3.21+ 和 MSVC。在项目目录创建以下两个文件。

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

在 PowerShell 中配置、编译并运行（以下以 Visual Studio 多配置生成器、x64 为例）：

```powershell
cmake -S . -B build -A x64 "-DCMAKE_PREFIX_PATH=C:/Tools/ffmpeg"
cmake --build build --config Release
$env:Path = "C:\Tools\ffmpeg\bin;$env:Path"
.\build\Release\myapp.exe
```

历史压缩包如果没有 `FFmpegConfig.cmake`，请参见[原有查找方式](#工作原理)。

程序应输出 FFmpeg 版本。ARM64、x86、ARM 需选择对应生成器平台（x86 使用 Win32）；Ninja 等生成器需要在相应 MSVC 工具链环境中配置，不传 `-A`。

## 带 DLL 自动部署（Windows 共享构建）

在上述 `CMakeLists.txt` 末尾追加以下代码，构建完成后自动复制匹配的 DLL，无需修改运行时 PATH。安装时也一并复制 DLL。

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

随应用分发前，请阅读[许可证与再分发](../licenses/)。

## 调试构建与符号

1. 下载同一构建批次、架构、许可证和链接方式的调试库，覆盖解压到共享库二进制目录。旧版完整 Develop 包可直接使用。
2. 重新配置并执行 `cmake --build build --config Debug`；如采用自动部署，运行 Debug 输出目录中的程序。
3. 在 Visual Studio「调试 → 窗口 → 模块」检查实际加载的 DLL 与 PDB 是否匹配。

新版 CMake 模块在完整 Debug 库和 DLL 可用时选择 Debug 配置，否则使用 Release 库。调试包中的 Release DLL PDB 位于 `bin/`，Debug DLL/PDB 位于 `debug/bin/`。不要混用不同构建的库和符号。

## 其他链接方式

按需链接时，将 `target_link_libraries` 替换为：

```cmake
target_link_libraries(myapp PRIVATE
    FFmpeg::avformat FFmpeg::avcodec FFmpeg::avutil
)
```

旧项目也可使用 `${FFMPEG_INCLUDE_DIRS}` 和 `${FFMPEG_LIBRARIES}`；不使用 CMake 时，手动添加 `include/`、`lib/`，链接所需的导入库，并部署 `bin/` 中的匹配 DLL。变量方式不提供导入目标的自动 DLL 解析，需自行部署。

## 工作原理

`CMAKE_PREFIX_PATH` 指向 SDK 根目录，CMake 自动查找 `FFmpegConfig.cmake`。两种查找方式共用导入目标与配置选择逻辑。`TARGET_RUNTIME_DLLS` 根据导入目标解析运行时 DLL。更换 SDK 后重新配置。

对于未提供 `FFmpegConfig.cmake` 的旧版 SDK，请使用 Module 模式，并传入 `-DFFMPEG_ROOT=C:/Tools/ffmpeg`：

```cmake
list(APPEND CMAKE_MODULE_PATH "${FFMPEG_ROOT}/share/ffmpeg")
find_package(FFmpeg MODULE REQUIRED)
```

## 可用目标

| 目标 | 用途 |
|---|---|
| `FFmpeg::FFmpeg` | 所有可用模块 |
| `FFmpeg::avutil` | 通用工具 |
| `FFmpeg::avcodec` | 编解码 |
| `FFmpeg::avformat` | 封装与解封装 |
| `FFmpeg::avfilter` | 滤镜 |
| `FFmpeg::avdevice` | 设备输入输出 |
| `FFmpeg::swresample` | 音频重采样 |
| `FFmpeg::swscale` | 图像缩放及色彩转换 |

兼容旧命名 `FFMPEG::ffmpeg` 和 `FFMPEG::avcodec` 等。模块是否可用取决于版本及构建配置。

## 可用变量

| 变量 | 说明 |
|---|---|
| `FFmpeg_FOUND` / `FFmpeg_VERSION` | 标准查找结果 / 版本 |
| `FFMPEG_FOUND` / `FFMPEG_VERSION` | 加载包后的兼容变量 |
| `FFMPEG_INCLUDE_DIRS` | 头文件搜索路径 |
| `FFMPEG_LIBRARY_DIRS` | 库搜索路径 |
| `FFMPEG_LIBRARIES` / `FFMPEG_LIBRARY` | 库列表 |

模块级变量使用 `FFMPEG_lib<name>_` 前缀，例如 `FFMPEG_libavcodec_LIBRARY_RELEASE`。后缀包括 `FOUND`、`INCLUDE_DIRS`、`LIBRARY`、`LIBRARY_RELEASE`、`LIBRARY_DEBUG`、`VERSION`、`DLL_RELEASE`、`DLL_DEBUG` 和 `DEPS_LIBRARY`，具体取决于模块和构建。

完整媒体信息工具示例见[仓库 examples](https://github.com/System233/ffmpeg-msvc-prebuilt/tree/main/examples)。

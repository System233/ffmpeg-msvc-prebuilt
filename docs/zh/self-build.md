---
title: 自行构建
description: 使用本项目的 vcpkg 构建脚本，在 Windows 上从源码生成 MSVC 版本。
---

# 自行构建

使用本项目的构建脚本，可以指定 FFmpeg 版本、目标架构和组件，从源码生成命令行工具及 SDK。

## 环境准备

- Windows、Visual Studio 或 Visual Studio Build Tools，安装“使用 C++ 的桌面开发”工作负载及 Windows SDK。构建 ARM 或 ARM64 时还需要对应的 MSVC 工具集。
- Git、Python 3.11 或更新版本、PowerShell。
- 可访问源码及依赖下载源，并预留足够的磁盘空间。

在 PowerShell 中执行一次：

```powershell
git clone https://github.com/System233/ffmpeg-msvc-prebuilt.git
cd ffmpeg-msvc-prebuilt
python -m pip install -r requirements.txt
```

## 构建指定版本

```powershell
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-gpl]"
```

在仓库根目录执行。上述命令选择 GPL 共享库，架构遵循 vcpkg 默认 Triplet。脚本自动生成对应版本的 Port，配置 Overlay 环境并按版本隔离安装目录。版本号之后的参数均原样传给 vcpkg。如果未设置 `VCPKG_ROOT` 且 PATH 中没有 vcpkg，脚本会下载并初始化项目 CI 使用的固定版本。

已有 vcpkg 时，可通过 `VCPKG_ROOT` 指定兼容的安装目录。vcpkg 自动管理依赖、编译及二进制缓存。

## 选择构建变体

```powershell
# ARM64
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-gpl]:arm64-windows"

# LGPL 共享库
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-lgpl]"

# GPL 静态库
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-gpl,static]"

# LGPL 静态库
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-lgpl,static]"
```

支持的 Triplet：`x64-windows`、`x86-windows`、`arm64-windows`、`arm-windows`。ARM32 构建建议使用 `.github/ci.env` 中 `ARM_WINDOWS_SDK` 指定的 Windows SDK。

方括号内使用原生 vcpkg 特性名称，组件可用性随源码版本及架构变化，详见[功能参考](../reference/)。

可以直接传入原生 vcpkg 选项，例如预览安装计划：

```powershell
python scripts/vcpkg.py 8.1.3 install "ffmpeg[all-gpl]" --dry-run
```

包装器的 `--help` 说明版本参数的用法；版本号之后的 `help` 则由原生 vcpkg 处理：

```powershell
python scripts/vcpkg.py --help
python scripts/vcpkg.py 8.1.3 help
python scripts/vcpkg.py 8.1.3 help install
```

## 构建 Master 快照

```powershell
python scripts/vcpkg.py master install "ffmpeg[all-gpl]"
```

脚本解析当前上游提交并生成对应的 Port。

## 使用构建结果

安装树按 FFmpeg 版本自动隔离，架构由 vcpkg 管理。以 8.1.3 的 x64 构建为例，安装前缀为：

```text
_work/installed/8.1.3/x64-windows/
```

验证构建结果：

```powershell
& "_work/installed/8.1.3/x64-windows/tools/ffmpeg/ffmpeg.exe" -version
```

SDK 位于安装前缀下的 `bin/`、`lib/`、`include/` 等目录。将安装前缀传给 CMake 的 `CMAKE_PREFIX_PATH` 即可使用 SDK，详见[开发集成](../integration/)。

同版本的不同特性组合共用安装树，Master 快照共用 `master` 安装树。切换特性或修改配方、更新快照时，按 vcpkg 原生语义管理已安装的软件包。包装器自动提供 `--x-install-root`，无需重复指定。

本地构建不会创建 GitHub Release 或上传产物。公开 ZIP 的打包与发布流程见[项目构建工具文档](https://github.com/System233/ffmpeg-msvc-prebuilt/blob/main/docs/build-tools.md)。

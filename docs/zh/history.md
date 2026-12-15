# 更新历史

## 2026-12-11

- 新增 vcpkg 包装器，支持一条命令构建指定 FFmpeg 版本并自动隔离安装目录。

## 2026-11-28

### 历史 CI 重建

定时工作流 [Build All #218](https://github.com/System233/ffmpeg-msvc-prebuilt/actions/runs/46156421113) 重新构建了历史 FFmpeg 版本，并意外覆盖了原有 Release 下已经发布的归档。文件名和下载地址未变，但文件内容及 SHA-256 校验值已经改变。下载索引已更正为当前可下载归档的校验值和大小，原始发布日期保持不变。

| Release 标签 | 重新构建的归档 |
|---|---:|
| [ffmpeg-9.1](https://github.com/System233/ffmpeg-msvc-prebuilt/releases/tag/ffmpeg-9.1) | 24 |
| [ffmpeg-9.0.2](https://github.com/System233/ffmpeg-msvc-prebuilt/releases/tag/ffmpeg-9.0.2) | 24 |
| [ffmpeg-8.1.3](https://github.com/System233/ffmpeg-msvc-prebuilt/releases/tag/ffmpeg-8.1.3) | 24 |
| [ffmpeg-8.0.1-r3](https://github.com/System233/ffmpeg-msvc-prebuilt/releases/tag/ffmpeg-8.0.1-r3) | 24 |
| [ffmpeg-7.1.5](https://github.com/System233/ffmpeg-msvc-prebuilt/releases/tag/ffmpeg-7.1.5) | 24 |
| [ffmpeg-7.0.2-r2](https://github.com/System233/ffmpeg-msvc-prebuilt/releases/tag/ffmpeg-7.0.2-r2) | 24 |
| [ffmpeg-6.1.6](https://github.com/System233/ffmpeg-msvc-prebuilt/releases/tag/ffmpeg-6.1.6) | 24 |
| [ffmpeg-5.1.10](https://github.com/System233/ffmpeg-msvc-prebuilt/releases/tag/ffmpeg-5.1.10) | 24 |
| [ffmpeg-4.4.8](https://github.com/System233/ffmpeg-msvc-prebuilt/releases/tag/ffmpeg-4.4.8) | 16 |
| [ffmpeg-3.4.14](https://github.com/System233/ffmpeg-msvc-prebuilt/releases/tag/ffmpeg-3.4.14) | 24 |
| **合计** | **232** |

FFmpeg 4.4.8 仅 Shared Binary 和 Develop 归档被覆盖，Static 归档保持不变。此前下载的归档可能与当前文件不同；固定旧校验值的项目应核查变更后的产物再更新校验值。本次重建未解决已知的历史 LGPL 许可证问题，详见[历史 LGPL 构建](#历史-lgpl-构建)。后续将使用不可变发布，防止任何已发布文件被修改。

## 2026-11-27

- 为历史 LGPL 构建补充许可证警告。

## 2026-11-26

- 将共享库完整开发包改为差分调试扩展包，减少重复分发的文件。
- 增加 SDK 集成测试和调试符号匹配验证。
- 重构自动修复机制，改进构建失败诊断与修复策略。

## 2026-11-25

- 重构构建与发布系统，支持多版本独立构建，增量发布和依赖缓存复用。
- 增加许可证兼容性检查和发布产物验证，为构建产物提供第三方版权声明及 SPDX 依赖信息。

## 2026-11-22

### 历史 LGPL 构建

- **LAME / MPGLIB：** 在 FFmpeg 8.1.3 x64 共享库 LGPL 构建中发现 GPL 解码器 MPGLIB 的代码。修复后移除该解码器，保留 MP3 编码功能。
- **Lensfun：** 将 lensfun 滤镜调整为 GPL 专属功能。
- **FFmpeg 3.4 / OpenSSL：** 修复历史 3.4.14 LGPL 构建配置，排除该版本要求 nonfree 的 OpenSSL 功能。

需要 LGPL 库的项目请选择修复后的构建。详见[许可证与再分发](../licenses/)。

## 2026-11-20

- 新增 FFmpeg 9.1 构建支持。

## 2026-11-06

- 修复 Master 源代码下载时的提交引用解析问题。

## 2026-11-05

- 修复 Master ARM64 交叉构建中的静态操作表生成问题。

## 2026-10-23

- 适配 Master 移除 OpenGL 配置选项后的构建。

## 2026-09-21

- 新增 FFmpeg 8.1.3 构建支持。

## 2026-09-19

- 新增 FFmpeg 9.0.2 构建支持。

## 2026-08-12

- 新增 FFmpeg 9.0.1 构建支持。

## 2026-06-23

- 增加 FFmpeg 编译与链接集成测试。

## 2026-06-22

- 新增 FFmpeg 4.4.8、5.1.7、5.1.9、5.1.10 和 6.1.6 构建支持。
- 引入自动构建修复机制。

## 2026-06-21

- 将构建流程迁移至基于 vcpkg 的构建系统。
- 新增 FFmpeg 7.1.5 和 8.1.2 构建支持。

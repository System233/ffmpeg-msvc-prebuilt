import { describe, expect, it } from "vitest";
import type { Entry, Variant } from "../app/domain/catalog";
import {
  cmakeIntegration,
  mesonIntegration,
  supportsIntegration,
  vcpkgIntegration,
} from "../app/domain/integration";

const asset = (file: string, hash: string) => ({
  file,
  size: 1,
  url: "https://example.com/ffmpeg-9.1-261201/" + file,
  sha256: hash.repeat(64),
});
const variant = {
  format: 1,
  binary: asset("ffmpeg-9.1_x64-windows-shared-lgpl-261201.zip", "a"),
  debug: asset("ffmpeg-9.1_x64-windows-shared-lgpl-debug-261201.zip", "b"),
} as Variant;
const entry = { tag: "ffmpeg-9.1-261201", upstream: "9.1" } as Entry;

describe("integration configuration", () => {
  it("only offers supported shared SDKs", () => {
    expect(supportsIntegration(variant, "shared", "lgpl")).toBe(true);
    expect(
      supportsIntegration(
        { ...variant, note: "ordinary-notice" },
        "shared",
        "lgpl",
      ),
    ).toBe(true);
    expect(supportsIntegration(variant, "static", "lgpl")).toBe(false);
    expect(supportsIntegration(variant, "shared", "nonfree")).toBe(false);
    expect(
      supportsIntegration({ ...variant, format: undefined }, "shared", "lgpl"),
    ).toBe(false);
  });
  it("pins CMake assets without creating an application", () => {
    const binary = cmakeIntegration(variant, false)[0].code;
    const debug = cmakeIntegration(variant, true)[0].code;
    expect(binary).toContain(variant.binary.url);
    expect(binary).toContain(variant.binary.sha256);
    expect(binary).not.toContain(variant.debug!.url);
    expect(debug).toContain(variant.debug!.url);
    expect(debug).toContain(variant.debug!.sha256);
    expect(debug).toContain("file(COPY");
    expect(debug).not.toContain("ffmpeg_root");
    expect(binary).toContain(
      'SOURCE_DIR "${FETCHCONTENT_BASE_DIR}/ffmpeg-9.1_x64-windows-shared-lgpl-261201"',
    );
    expect(debug).toContain(
      'SOURCE_DIR "${FETCHCONTENT_BASE_DIR}/ffmpeg-9.1_x64-windows-shared-lgpl-261201-with-debug"',
    );
    expect(binary).toContain(
      'include("${ffmpeg_SOURCE_DIR}/share/ffmpeg/FFmpegConfig.cmake")',
    );
    expect(cmakeIntegration(variant, false)[1].code).toContain(
      'set(FFmpeg_DIR "${CMAKE_CURRENT_SOURCE_DIR}/cmake")',
    );
    expect(cmakeIntegration(variant, false)[1].code).toContain(
      "find_package(FFmpeg CONFIG REQUIRED NO_DEFAULT_PATH)",
    );
    expect(cmakeIntegration(variant, false)[1].code).toContain(
      "# target_link_libraries(myapp PRIVATE FFmpeg::FFmpeg)",
    );
    expect(cmakeIntegration(variant, false)[1].code).not.toMatch(
      /project\(|add_executable\(|add_custom_command\(/,
    );
    for (const snippet of [binary, debug])
      expect(snippet).not.toMatch(
        /myapp|main\.c|add_executable|add_custom_command|target_link_libraries/,
      );
  });
  it("pins the registered revision without changing the user's default registry", () => {
    const registry = {
      baseline: "c".repeat(40),
      releases: { [entry.tag]: { version: "9.1", "port-version": 2 } },
    };
    const files = vcpkgIntegration(
      entry,
      "gpl",
      true,
      registry,
      "https://github.com/example/repo",
    );
    expect(files).toHaveLength(1);
    expect(JSON.parse(files[0].code)).toEqual({
      dependencies: [{ name: "ffmpeg", features: ["gpl", "debug"] }],
      overrides: [{ name: "ffmpeg", version: "9.1#2" }],
      "vcpkg-configuration": {
        registries: [
          {
            kind: "git",
            repository: "https://github.com/example/repo",
            reference: "vcpkg-registry",
            baseline: registry.baseline,
            packages: ["ffmpeg"],
          },
        ],
      },
    });
    expect(
      vcpkgIntegration(
        { ...entry, tag: "unregistered" },
        "lgpl",
        false,
        registry,
        "https://github.com/example/repo",
      ),
    ).toEqual([]);
  });
  it("reuses CMake FetchContent for Meson SDK acquisition", () => {
    for (const debug of [false, true]) {
      const [fetch, meson] = mesonIntegration(variant, debug);
      expect(fetch.name).toBe("cmake/FFmpegConfig.cmake");
      expect(meson.name).toBe("meson.build");
      expect(fetch).toEqual(cmakeIntegration(variant, debug)[0]);
      expect(fetch.code).toContain(variant.binary.sha256);
      expect(fetch.code.includes(variant.debug!.sha256)).toBe(debug);
      expect(meson.code).toContain("-DCMAKE_PREFIX_PATH=");
      expect(meson.code).toContain("-DFFmpeg_DIR=");
      expect(meson.code).toContain("-DCMAKE_FIND_PACKAGE_PREFER_CONFIG=ON");
      expect(meson.code).toContain("get_variable(cmake: 'FFmpeg_SDK_DIR')");
      expect(meson.code).toContain("dependency('FFmpeg'");
      expect(meson.code).toContain("method: 'cmake'");
      expect(meson.code).toContain("FFmpeg::FFmpeg");
      expect(meson.code).toContain(
        "# executable('myapp', 'main.c', dependencies: ffmpeg)",
      );
      expect(meson.code).not.toMatch(/^project\(|^executable\(/m);
      expect(meson.code).not.toMatch(
        /run_command|find_program|powershell|patch_url|\.wrap|find_library|declare_dependency|compile_args/,
      );
    }
  });
});

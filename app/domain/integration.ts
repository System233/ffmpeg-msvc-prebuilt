import {
  architectures,
  licenses,
  variantKey,
  type Entry,
  type Variant,
} from "./catalog";

export type RegistryIndex = {
  baseline: string;
  releases: Record<string, { version: string; "port-version": number }>;
};
export type IntegrationFile = {
  name: string;
  language: string;
  code: string;
  supportsDebug?: boolean;
};

export function supportsIntegration(
  variant: Variant,
  linkage: string,
  license: string,
) {
  return (
    linkage === "shared" &&
    variant.format === 1 &&
    !variant.note &&
    (license === "lgpl" || license === "gpl")
  );
}

export function integrationVariants(entry: Entry) {
  return architectures.flatMap((arch) =>
    licenses.flatMap((license) => {
      const variant = entry.variants[variantKey(arch, "shared", license)];
      return variant && supportsIntegration(variant, "shared", license)
        ? [{ arch, license, variant }]
        : [];
    }),
  );
}

function cmakeFetchContent(variant: Variant, debug: boolean) {
  const addon = debug ? variant.debug : undefined;
  const directory =
    variant.binary.file.replace(/\.zip$/i, "") + (addon ? "-with-debug" : "");
  const fetch = (name: string, asset: Variant["binary"], sourceDir = "") =>
    `FetchContent_Declare(${name}
    URL "${asset.url}"
    URL_HASH SHA256=${asset.sha256}
    TLS_VERIFY ON
    DOWNLOAD_EXTRACT_TIMESTAMP TRUE${sourceDir}
)
FetchContent_MakeAvailable(${name})`;
  const binary = fetch(
    "ffmpeg",
    variant.binary,
    `\n    SOURCE_DIR "\${FETCHCONTENT_BASE_DIR}/${directory}"`,
  );
  const extra = addon
    ? `\n\n${fetch("ffmpeg_debug", addon)}
file(COPY "\${ffmpeg_debug_SOURCE_DIR}/" DESTINATION "\${ffmpeg_SOURCE_DIR}")`
    : "";
  return `include(FetchContent)

${binary}${extra}`;
}

function cmakeConfig(variant: Variant, debug: boolean): IntegrationFile {
  return {
    name: "cmake/FFmpegConfig.cmake",
    supportsDebug: true,
    language: "cmake",
    code: `${cmakeFetchContent(variant, debug)}

include("\${ffmpeg_SOURCE_DIR}/share/ffmpeg/FFmpegConfig.cmake")
set(FFmpeg_SDK_DIR "\${ffmpeg_SOURCE_DIR}")`,
  };
}

export function cmakeIntegration(
  variant: Variant,
  debug: boolean,
): IntegrationFile[] {
  return [
    cmakeConfig(variant, debug),
    {
      name: "CMakeLists.txt",
      language: "cmake",
      code: `set(FFmpeg_DIR "\${CMAKE_CURRENT_SOURCE_DIR}/cmake")
find_package(FFmpeg CONFIG REQUIRED NO_DEFAULT_PATH)

# Example: link your existing target
# target_link_libraries(myapp PRIVATE FFmpeg::FFmpeg)`,
    },
  ];
}

export function vcpkgIntegration(
  entry: Entry,
  license: string,
  debug: boolean,
  registry: RegistryIndex,
  repository: string,
): IntegrationFile[] {
  const registered = registry.releases[entry.tag];
  if (!registered) return [];
  const features = [
    ...(license === "gpl" ? ["gpl"] : []),
    ...(debug ? ["debug"] : []),
  ];
  const version =
    registered.version +
    (registered["port-version"] ? "#" + registered["port-version"] : "");
  return [
    {
      name: "vcpkg.json",
      supportsDebug: true,
      language: "json",
      code: JSON.stringify(
        {
          dependencies: [
            features.length ? { name: "ffmpeg", features } : "ffmpeg",
          ],
          overrides: [{ name: "ffmpeg", version }],
          "vcpkg-configuration": {
            registries: [
              {
                kind: "git",
                repository,
                reference: "vcpkg-registry",
                baseline: registry.baseline,
                packages: ["ffmpeg"],
              },
            ],
          },
        },
        null,
        2,
      ),
    },
  ];
}

export function mesonIntegration(
  variant: Variant,
  debug: boolean,
): IntegrationFile[] {
  const addon = debug ? variant.debug : undefined;
  return [
    cmakeConfig(variant, debug),
    {
      name: "meson.build",
      supportsDebug: true,
      language: "meson",
      code: `ffmpeg = dependency('FFmpeg',
  method: 'cmake',
  modules: ['FFmpeg::FFmpeg'],
  cmake_args: [
    '-DCMAKE_PREFIX_PATH=' + (meson.project_source_root() / 'cmake'),
    '-DFFmpeg_DIR=' + (meson.project_source_root() / 'cmake'),
    '-DCMAKE_FIND_PACKAGE_PREFER_CONFIG=ON',
  ],
)

ffmpeg_dir = ffmpeg.get_variable(cmake: 'FFmpeg_SDK_DIR')
ffmpeg_bindir = ffmpeg_dir / 'bin'${
        addon
          ? `
if get_option('buildtype') == 'debug'
  ffmpeg_bindir = ffmpeg_dir / 'debug/bin'
endif`
          : ""
      }

ffmpeg_env = environment()
ffmpeg_env.prepend('PATH', ffmpeg_bindir)
meson.add_devenv(ffmpeg_env)

# Example: add ffmpeg to your target's dependencies
# executable('myapp', 'main.c', dependencies: ffmpeg)`,
    },
  ];
}

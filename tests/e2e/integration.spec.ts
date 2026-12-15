import { test, expect } from "@playwright/test";
import {
  allEntries,
  localRegistry,
  entries,
} from "../../app/domain/catalog.server";
import { integrationVariants } from "../../app/domain/integration";

test("home download and integration share tabs synchronized with the selected variant", async ({
  page,
}) => {
  const entry = allEntries().find((item) => {
    const v = item.variants["x64-windows-shared-lgpl"];
    return item.channel === "release" && v?.format === 1 && !v.note && v.debug;
  });
  test.skip(!entry, "No supported shared release");
  const selected = entry!;
  const registered = localRegistry()?.releases[selected.tag];
  const version = registered
    ? registered.version +
      (registered["port-version"] ? "#" + registered["port-version"] : "")
    : selected.upstream + "#2";
  const asset = selected.variants["x64-windows-shared-lgpl"];
  await page.route("**/vcpkg-registry/releases.json", (route) =>
    route.fulfill({
      json: {
        baseline: "a".repeat(40),
        releases: {
          [selected.tag]: { version: selected.upstream, "port-version": 2 },
        },
      },
    }),
  );
  await page.goto(
    "./?version=" +
      encodeURIComponent(selected.tag) +
      "&arch=x64&linkage=shared&license=lgpl",
  );
  const downloads = page.locator(".quick-result a.download-link");
  const methods = page.getByRole("tablist", { name: "Acquisition method" });
  await expect(downloads.first()).toHaveAttribute("href", asset.binary.url);
  const section = page.getByRole("region", {
    name: "Acquisition method",
  });
  await expect(section).toBeVisible();
  await expect(
    section.getByRole("heading", { name: "Download and integration" }),
  ).toHaveCount(0);
  await expect(methods).toBeVisible();
  await expect(methods.locator("button img")).toHaveCount(2);
  await expect(methods.locator("button svg")).toHaveCount(2);
  await expect(
    methods
      .getByRole("tab", { name: "Meson", exact: true })
      .locator("svg.lucide-cog"),
  ).toBeVisible();
  await expect(methods.locator(".integration-separator")).toHaveCount(0);
  await expect(methods.getByRole("link")).toHaveCount(0);
  expect(
    await methods
      .locator("img")
      .evaluateAll((nodes) =>
        nodes.every(
          (node) =>
            (node as HTMLImageElement).complete &&
            (node as HTMLImageElement).naturalWidth > 0,
        ),
      ),
  ).toBe(true);
  await expect(
    methods.getByRole("tab", { name: "CMake", exact: true }),
  ).toHaveCSS("text-decoration-line", "none");

  const direct = methods.getByRole("tab", { name: "Direct download" });
  await expect(direct).toHaveAttribute("aria-selected", "true");
  await expect(section.getByRole("tabpanel")).toContainText("Debug");
  await expect(page.locator(".integration-file")).toHaveCount(0);
  await methods.getByRole("tab", { name: "CMake", exact: true }).click();
  await expect(
    methods.getByRole("tab", { name: "CMake", exact: true }),
  ).toHaveAttribute("aria-selected", "true");

  expect(
    await section.evaluate((node) => node.closest(".quick") !== null),
  ).toBe(true);
  await expect(section.locator(".integration-context")).toContainText(
    selected.upstream,
  );
  await expect(downloads.first()).not.toBeVisible();
  await expect(page.locator(".integration-file").nth(1)).toContainText(
    "# target_link_libraries(myapp PRIVATE FFmpeg::FFmpeg)",
  );
  await expect(page.locator(".integration-file pre").first()).toContainText(
    asset.binary.sha256,
  );
  await expect(page.locator(".integration-file pre").first()).toContainText(
    asset.debug!.sha256,
  );
  await expect(page.locator(".integration-file pre").first()).not.toContainText(
    "myapp",
  );
  const files = page.locator(".integration-file");
  const debug = files.first().getByRole("checkbox", {
    name: "Include FFmpeg debug libraries and symbols",
  });
  await expect(debug).toBeChecked();
  await expect(debug).toHaveAccessibleDescription("");
  await expect(files.nth(1).getByRole("checkbox")).toHaveCount(0);
  await expect(section.locator(".integration-debug")).toHaveCount(1);
  await expect(files.first().locator(".section-head")).toContainText(
    "cmake/FFmpegConfig.cmake",
  );
  await expect(
    files.first().locator(".section-head").getByRole("checkbox"),
  ).toBeChecked();
  const help = section.locator(".integration-help");
  await expect(help).toContainText(
    "Create cmake/FFmpegConfig.cmake in your project root",
  );
  await expect(help.locator("code")).toHaveText([
    "cmake/FFmpegConfig.cmake",
    "CMakeLists.txt",
    "FFmpeg::FFmpeg",
  ]);
  await expect(help.locator("code").first()).toHaveCSS("border-radius", "4px");
  await debug.uncheck();
  await expect(files.first().locator("pre")).not.toContainText(
    asset.debug!.sha256,
  );
  await debug.check();
  await expect(files.first().locator("pre")).toContainText(asset.debug!.sha256);
  const cmakeConfig = await page
    .locator(".integration-file pre")
    .first()
    .innerText();
  await methods.getByRole("tab", { name: "vcpkg", exact: true }).click();
  await expect(help).toContainText("vcpkg new --application --single-file");
  await expect(help.locator("code")).toHaveText([
    "vcpkg new --application --single-file",
    "vcpkg.json",
    "vcpkg-configuration.json",
  ]);
  await expect(page.locator(".integration-files")).toContainText(version);
  await expect(
    page.locator(".integration-file code.language-json .hljs-attr").first(),
  ).toBeVisible();
  await expect(page.locator(".integration-file pre").first()).not.toContainText(
    '"builtin-baseline"',
  );
  await expect(page.locator(".integration-files")).toContainText(
    "vcpkg new --application --single-file",
  );
  await expect(page.locator(".integration-files")).toContainText('"debug"');
  await expect(page.locator(".integration-file")).toHaveCount(1);
  await expect(
    files.first().locator(".section-head").getByRole("checkbox"),
  ).toBeChecked();
  await expect(page.locator(".integration-file pre")).toContainText(
    '"vcpkg-configuration"',
  );
  await methods.getByRole("tab", { name: "Meson", exact: true }).click();
  await expect(help).toContainText("add ffmpeg to your target’s dependencies");
  await expect(help.locator("code")).toHaveText([
    "cmake/FFmpegConfig.cmake",
    "meson.build",
    "ffmpeg",
    "dependencies",
    "meson devenv",
  ]);
  await expect(page.locator(".integration-file")).toHaveCount(2);
  await expect(page.locator(".integration-file pre").first()).toHaveText(
    cmakeConfig,
  );
  await expect(page.locator(".integration-file pre").first()).toContainText(
    asset.binary.sha256,
  );
  await expect(page.locator(".integration-file pre").first()).toContainText(
    asset.debug!.sha256,
  );
  await expect(page.locator(".integration-file pre").first()).not.toContainText(
    "patch_url",
  );
  await expect(page.locator(".integration-file").first()).toContainText(
    "cmake/FFmpegConfig.cmake",
  );
  await expect(page.locator(".integration-file pre").nth(1)).toContainText(
    "FFmpeg_DIR",
  );
  await expect(page.locator(".integration-file pre").nth(1)).not.toContainText(
    "run_command",
  );
  await expect(
    page.locator(".language-meson .hljs-built_in").first(),
  ).toBeVisible();
  await expect(
    page.locator(".language-meson .hljs-string").first(),
  ).toBeVisible();
  await expect(page.locator(".package-integration a.subtle-link")).toHaveText(
    "Integration guide",
  );
  const mesonDebug = files
    .nth(1)
    .locator(".section-head")
    .getByRole("checkbox");
  await expect(debug).toBeChecked();
  await expect(mesonDebug).toBeChecked();
  await expect(files.nth(1).locator("pre")).toContainText("debug/bin");
  await mesonDebug.uncheck();
  await expect(debug).not.toBeChecked();
  await expect(files.first().locator("pre")).not.toContainText(
    asset.debug!.sha256,
  );
  await expect(files.nth(1).locator("pre")).not.toContainText("debug/bin");
  await expect(page.locator(".integration-file")).toHaveCount(2);
  await expect(page.locator(".integration-file pre").nth(1)).toContainText(
    "# executable('myapp', 'main.c', dependencies: ffmpeg)",
  );
  await expect(page.locator(".integration-files")).not.toContainText(
    "meson compile -C build",
  );
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(methods).toBeVisible();
    const buttons = await methods
      .getByRole("tab")
      .evaluateAll((nodes) =>
        nodes.map((node) => node.getBoundingClientRect().top),
      );
    expect(new Set(buttons).size).toBe(1);
    await expect(page.locator(".integration-files")).toBeVisible();
    await expect(downloads.first()).not.toBeVisible();
    await expect(page.locator(".package-integration .subtle-link")).toHaveCSS(
      "text-decoration-line",
      "underline",
    );
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    ).toBeTruthy();
  }
  // Change to another supported build, including the uncached data-loading path.
  const other = allEntries().find((item) => {
    const v = item.variants["x64-windows-shared-lgpl"];
    return (
      item.tag !== selected.tag &&
      item.channel === "release" &&
      v?.format === 1 &&
      !v.note &&
      v.debug
    );
  });
  if (other) {
    await debug.check();
    await page.locator(".version-trigger").click();
    await page.locator(".version-popup").getByRole("combobox").fill(other.tag);
    await page
      .locator(".version-popup")
      .locator('[data-tag="' + other.tag + '"]')
      .click();
    await expect(section).toBeVisible();
    await expect(
      methods.getByRole("tab", { name: "Meson", exact: true }),
    ).toHaveAttribute("aria-selected", "true");
    await expect(debug).toBeChecked();
    await expect(page.locator(".integration-file pre").first()).toContainText(
      other.variants["x64-windows-shared-lgpl"].binary.url,
    );
    await page.locator(".version-trigger").click();
    await page
      .locator(".version-popup")
      .getByRole("combobox")
      .fill(selected.tag);
    await page
      .locator(".version-popup")
      .locator('[data-tag="' + selected.tag + '"]')
      .click();
    await expect(page.locator(".integration-file pre").first()).toContainText(
      asset.binary.url,
    );
  }
  for (const theme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme: theme as "light" | "dark" });
    const links = page.locator(
      ".quick > .section-head > a, .quick-bottom a, .hero-release a, .faq-footer a, .package-integration .subtle-link",
    );
    const styles = await links.evaluateAll((nodes) =>
      nodes.map((node) => {
        const style = getComputedStyle(node);
        return [
          style.color,
          style.textDecorationLine,
          style.textUnderlineOffset,
        ];
      }),
    );
    expect(styles.length).toBeGreaterThanOrEqual(5);
    expect(new Set(styles.map((style) => JSON.stringify(style))).size).toBe(1);
    expect(styles[0][1]).toBe("underline");
  }
  await direct.click();
  await expect(downloads.first()).toBeVisible();
  await expect(downloads.first()).toHaveAttribute("href", asset.binary.url);
});

test("version and build details integrate the exact selected shared SDK independently of the download matrix", async ({
  page,
}) => {
  const entry = allEntries().find(
    (e) =>
      e.channel === "release" &&
      integrationVariants(e).length > 1 &&
      entries("releases/" + e.upstream)[0]?.tag === e.tag,
  );
  test.skip(!entry, "No eligible release with multiple SDK variants");
  const sdks = integrationVariants(entry!);
  for (const path of [
    "releases/" + entry!.upstream + "/",
    "build/" + entry!.tag + "/",
  ]) {
    await page.goto("./" + path);
    const section = page.getByRole("region", { name: "Developer integration" });
    await expect(section).toBeVisible();
    await expect(page.locator(".build-matrix")).toBeVisible();
    const beforeJump = page.url();
    await page.locator('.meta-line a[href="#integration"]').click();
    await expect(page).toHaveURL(beforeJump);
    await expect(section.locator("h2")).toBeInViewport();
    const architecture = section.getByRole("group", {
      name: "SDK architecture",
    });
    const license = section.getByRole("group", { name: "SDK license" });
    const methods = section.getByRole("group", { name: "Build system" });
    const first = section.locator(".integration-file pre").first();
    await expect(section.getByRole("checkbox")).toBeChecked();
    await expect(
      section.locator(".integration-file").nth(1).getByRole("checkbox"),
    ).toHaveCount(0);
    for (const sdk of sdks) {
      await architecture
        .getByRole("button", { name: sdk.arch.toUpperCase(), exact: true })
        .click();
      await license
        .getByRole("button", { name: sdk.license.toUpperCase(), exact: true })
        .click();
      await expect(first).toContainText(sdk.variant.binary.url);
      await expect(first).toContainText(sdk.variant.binary.sha256);
      await expect(section.locator(".integration-context")).toContainText(
        sdk.arch.toUpperCase(),
      );
      if (sdk.variant.debug) {
        const debug = section.getByRole("checkbox");
        await debug.check();
        await expect(first).toContainText(sdk.variant.debug.sha256);
        await debug.uncheck();
      }
    }
    await methods.getByRole("button", { name: "Meson", exact: true }).click();
    await expect(section.locator(".language-meson")).toBeVisible();
    for (const width of [1440, 390, 320]) {
      await page.setViewportSize({ width, height: 900 });
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= innerWidth,
        ),
      ).toBe(true);
      await expect(architecture).toBeVisible();
      await expect(section.locator(".integration-file")).toHaveCount(2);
    }
  }
});

test("unsupported builds do not offer integration", async ({ page }) => {
  const entry = allEntries().find((e) => !integrationVariants(e).length);
  test.skip(!entry, "No unsupported build in catalog");
  await page.goto("./build/" + entry!.tag + "/");
  await expect(page.locator(".build-matrix")).toBeVisible();
  await expect(page.locator("#integration")).toHaveCount(0);
  await expect(page.locator('.meta-line a[href="#integration"]')).toHaveCount(
    0,
  );
});

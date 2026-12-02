import { test, expect } from "@playwright/test";

test("document navigation adapts without pushing the article below two menus", async ({
  page,
}) => {
  for (const width of [320, 390, 820, 1440]) {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("./guide/");
    const title = page.locator(".prose h1");
    await expect(title).toBeVisible();
    const bounds = await title.boundingBox();
    if (width <= 390) {
      expect(bounds!.y).toBeLessThan(240);
      await expect(page.locator(".doc-nav")).toBeHidden();
      await expect(page.locator(".doc-toc")).toBeHidden();
      await expect(
        page.getByRole("button", { name: "Browse documentation" }),
      ).toBeVisible();
      await expect(
        page.getByRole("button", { name: "Page contents" }),
      ).toBeVisible();
    } else if (width <= 1050) {
      await expect(page.locator(".doc-nav")).toBeVisible();
      await expect(
        page.getByRole("button", { name: "Page contents" }),
      ).toBeVisible();
    } else {
      await expect(page.locator(".doc-nav")).toBeVisible();
      await expect(page.locator(".doc-toc")).toBeVisible();
    }
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(width);
  }
});

test("mobile document sheets close and preserve navigation and anchors", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("./guide/");
  const docs = page.getByRole("button", { name: "Browse documentation" });
  await docs.click();
  const drawer = page.getByRole("dialog", { name: "Documentation" });
  await expect(drawer).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(drawer).not.toBeVisible();
  await expect(docs).toBeFocused();
  await docs.click();
  await drawer.getByRole("link", { name: "Integration" }).click();
  await expect(page).toHaveURL(/integration\/$/);
  const contents = page.getByRole("button", { name: "Page contents" });
  await contents.click();
  const toc = page.getByRole("dialog", { name: "On this page" });
  const first = toc.getByRole("link").first();
  const href = await first.getAttribute("href");
  await first.click();
  await expect(toc).not.toBeVisible();
  expect(new URL(page.url()).hash).toBe(href);
  await expect(contents).toBeFocused();
});

test("copying document commands reports success without modifying code", async ({
  page,
  context,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.goto("./guide/");
  const code = page.locator(".doc-code").first();
  const spacing = await code.evaluate((block) => {
    const pre = block.querySelector("pre")!;
    const copy = block.querySelector(".doc-copy")!;
    return {
      height: block.getBoundingClientRect().height,
      preMarginTop: getComputedStyle(pre).marginTop,
      preMarginBottom: getComputedStyle(pre).marginBottom,
      copyPosition: getComputedStyle(copy).position,
    };
  });
  expect(spacing.preMarginTop).toBe("0px");
  expect(spacing.preMarginBottom).toBe("0px");
  expect(spacing.copyPosition).toBe("absolute");
  expect(spacing.height).toBeLessThan(70);
  const original = await code.locator("pre code").innerText();
  await code.getByRole("button", { name: "Copy" }).click();
  await expect(code.getByRole("button", { name: "Copied" })).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
    original,
  );
});

test("mobile main menu overlays content and language choices use native names", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("./");
  const before = (await page.locator(".home-hero").boundingBox())!.y;
  const menu = page.getByRole("button", { name: "Menu" });
  await menu.click();
  await expect(menu).toHaveAttribute("aria-expanded", "true");
  expect((await page.locator(".home-hero").boundingBox())!.y).toBe(before);
  await page.keyboard.press("Escape");
  await expect(menu).toHaveAttribute("aria-expanded", "false");
  const language = page.locator(".language-menu summary");
  await expect(language).toHaveAttribute("aria-label", "Language: English");
  await language.click();
  await page.getByRole("link", { name: "简体中文", exact: true }).click();
  await expect(page.locator("html")).toHaveAttribute("lang", "zh-CN");
  await expect(page.locator(".language-menu summary")).toHaveAttribute(
    "aria-label",
    "语言: 简体中文",
  );
});

test("mobile documentation remains navigable without JavaScript", async ({
  browser,
  baseURL,
}) => {
  const context = await browser.newContext({
    baseURL,
    javaScriptEnabled: false,
    viewport: { width: 390, height: 844 },
  });
  try {
    const page = await context.newPage();
    await page.goto("./guide/");
    await expect(page.locator(".doc-toolbar")).toBeHidden();
    const docs = page.locator(".doc-nojs-docs");
    await expect(docs).toBeVisible();
    await docs.locator("summary").click();
    await docs.getByRole("link", { name: "Integration" }).click();
    await expect(page).toHaveURL(/integration\/$/);
    const toc = page.locator(".doc-nojs-toc");
    await toc.locator("summary").click();
    const first = toc.getByRole("link").first();
    const href = await first.getAttribute("href");
    await first.click();
    expect(new URL(page.url()).hash).toBe(href);
  } finally {
    await context.close();
  }
});

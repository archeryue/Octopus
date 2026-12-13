import { expect, test } from "@playwright/test";

// The interface's fonts are served by Octopus itself (web/src/main.tsx). They
// used to come from Google Fonts, which mainland China cannot reach: there the
// page waited on a request that never finished, and Chinese text never got its
// font; here, an e2e run once timed out waiting for the page's load event on a
// font host that did not answer. So: no request leaves for a font host, and the
// faces the interface names are the ones it draws with.

const TOKEN = "changeme";

test("the fonts come from Octopus, and the interface draws with them", async ({ page }) => {
  const outside: string[] = [];
  page.on("request", (r) => {
    const host = new URL(r.url()).hostname;
    if (host !== "localhost" && host !== "127.0.0.1") outside.push(r.url());
  });
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");

  // Every face the interface uses, loaded from this origin: Latin text, code,
  // and Chinese text (which loads only the ranges it needs).
  const loaded = await page.evaluate(async () => {
    await Promise.all([
      document.fonts.load('400 16px "Hanken Grotesk"'),
      document.fonts.load('600 16px "Hanken Grotesk"'),
      document.fonts.load('400 13px "IBM Plex Mono"'),
      document.fonts.load('400 16px "Noto Sans SC"', "章鱼"),
    ]);
    await document.fonts.ready;
    return {
      sans: document.fonts.check('400 16px "Hanken Grotesk"'),
      mono: document.fonts.check('400 13px "IBM Plex Mono"'),
      cjk: document.fonts.check('400 16px "Noto Sans SC"', "章鱼"),
      family: getComputedStyle(document.body).fontFamily,
    };
  });
  expect(loaded).toMatchObject({ sans: true, mono: true, cjk: true });
  expect(loaded.family).toContain("Hanken Grotesk");
  expect(outside).toEqual([]);
});

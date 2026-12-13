/**
 * Monitor (docs/plans/polish-2026-09.md §9) — an application that ships with
 * Octopus, for whoever operates the install, since 2026-12-13 (it was a page
 * under Manage).
 *
 * The case it exists for is in this repo's own history: the Gmail connector
 * was unavailable for eleven consecutive days, a daily schedule failed on each
 * of them, and nothing counted it. So what matters is that the collected data
 * reaches a human — an empty section must say "nothing recorded" rather than
 * render blank, because a blank panel reads as a clean bill of health.
 *
 * It also carries the only continuous check that §4 B1 stayed done:
 * `mcp_sidecar_count` is sampled from this process's own descendants, and it
 * must be 0 now that the MCP namespaces are served in-process rather than
 * spawned seven-per-session.
 */

import { expect, test, type Page } from "@playwright/test";

const TOKEN = "changeme";

async function login(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
}

/** Monitor ships pinned for the operator: opened from the sidebar, it is
 *  drawn in its application frame. Not under Manage any more. */
async function openMonitor(page: Page) {
  await login(page);
  await expect(page.locator(".btn-manage-monitor")).toHaveCount(0);
  await page.locator(".application-item", { hasText: "Monitor" }).click();
  const app = page.frameLocator(".application-frame");
  await expect(app.locator("#meta")).toContainText("last 24h");
  return app;
}

test.describe("Monitor", () => {
  test("reaches the page from the sidebar and renders every section", async ({
    page,
  }) => {
    const app = await openMonitor(page);
    for (const title of ["activity", "turns", "top errors", "resources"]) {
      // The section's heading: "turns" is also a row's name in "activity".
      await expect(app.getByRole("heading", { name: title, exact: true })).toBeVisible();
    }
  });

  test("records the browser's own requests, so the page proves the hook", async ({
    page,
  }) => {
    const app = await openMonitor(page);
    // The HTTP hook timed the requests this very page made to load itself.
    // Named in words, not the server's "http" (interaction-review.md §2.7).
    await expect(app.locator("tr", { hasText: "web requests" }).first()).toBeVisible();
  });

  test("no section is silently blank — a table, or an explicit notice", async ({
    page,
  }) => {
    // A blank panel reads as a clean bill of health when it means "nothing
    // recorded", so every section owes the reader one or the other.
    //
    // Asserted per section rather than as "some section is empty": which
    // sections have rows depends on what the rest of the suite happened to do
    // before this spec ran, and a test whose premise is "nothing has happened
    // yet" is only true on the first run of the day.
    const app = await openMonitor(page);
    const sections = app.locator("section");
    // `openMonitor` waits for the header, which renders before the overview
    // fetch returns; the sections arrive with the data. Wait for them — a
    // `.count()` does not retry, so on a slow fetch a page that is merely
    // still loading reads as a page with no sections at all. All four render
    // in one commit, so once the first is up the rest are too.
    await expect(sections.first()).toBeVisible();
    const count = await sections.count();
    expect(count).toBeGreaterThan(0);
    for (let i = 0; i < count; i++) {
      const section = sections.nth(i);
      const rows = await section.locator("table").count();
      const notice = await section
        .getByText(/Nothing recorded in this window/)
        .count();
      const heading = await section.locator("h2").textContent();
      expect(rows + notice, `section "${heading?.trim()}" said nothing`).toBeGreaterThan(0);
    }
  });

  test("changing the window refetches", async ({ page }) => {
    const app = await openMonitor(page);
    const seven = app.getByRole("button", { name: "7d", exact: true });
    // In the page, with a button a finger can hit (interaction-review.md §2.14).
    expect((await seven.boundingBox())!.height).toBeGreaterThanOrEqual(36);
    await seven.click();
    await expect(app.locator("#meta")).toContainText("last 7d");
    await expect(seven).toHaveAttribute("aria-pressed", "true");
  });

  test("no MCP sidecars are running — B1 stayed done", async ({ page }) => {
    const app = await openMonitor(page);
    const row = app.locator("tr", { hasText: "connector helpers running" });
    // The sampler runs on a 60s interval, so on a short run the gauge may not
    // have a reading yet; when it does, it must be zero.
    if (await row.isVisible()) {
      // Last cell is `latest`. Read the cell, not the row: the columns render
      // without separators, so a regex over the row's text concatenates them
      // ("connector helpers running" + count + avg + peak + latest) and matches the
      // wrong number.
      const latest = await row.locator("td").last().textContent();
      expect(Number(latest?.trim())).toBe(0);
    }
  });
});

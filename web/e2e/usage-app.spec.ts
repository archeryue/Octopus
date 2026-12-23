/**
 * Usage (docs/plans/usage.md §9) — an application that ships with Octopus and
 * shows each person what their engines and Agents spent.
 *
 * The pure-UI half opens it from the sidebar and drives its filters, which
 * live in the address (`#/<range>/<by>/<per>/<weekday>-<hour>`), so a
 * reload or a link keeps the view. The real half is the point of the feature:
 * a real Claude turn is counted the moment it ends, and the person sees it
 * — engine, cost and conversation — without anything being configured.
 */

import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;

async function login(page: Page, at = "/") {
  await page.goto(at);
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
}

async function openUsage(page: Page) {
  await page.locator(".application-item", { hasText: "Usage" }).click();
  const app = page.frameLocator(".application-frame");
  await expect(app.locator("h1")).toHaveText("Usage");
  // The tiles arrive with the data, not with the page.
  await expect(app.locator(".tile").first()).toBeVisible();
  return app;
}

test.describe("Usage", () => {
  test("opens from the sidebar with its totals, and its filters are the address", async ({ page }) => {
    await login(page);
    const app = await openUsage(page);
    for (const label of ["List-price equivalent", "Input tokens", "Output tokens", "Model calls"]) {
      await expect(app.locator(".tile .label", { hasText: label })).toBeVisible();
    }
    // Every amount says what it is: an equivalent, not a bill.
    await expect(app.locator(".basis")).toContainText("not a bill");

    await app.getByRole("button", { name: "Agent", exact: true }).click();
    await expect(app.getByRole("button", { name: "Agent", exact: true })).toHaveAttribute("aria-pressed", "true");
    await app.getByRole("button", { name: "Day", exact: true }).click();
    await expect(app.locator(".week")).toHaveCount(0); // a week's start means nothing per day
    await app.getByRole("button", { name: "Week", exact: true }).click();
    await app.locator(".week select").first().selectOption("thu");
    await app.locator(".week select").nth(1).selectOption("3");
    await expect(app.getByRole("button", { name: "Week", exact: true })).toHaveAttribute("aria-pressed", "true");
    const src = await page.locator(".application-frame").evaluate((f) => (f as HTMLIFrameElement).contentWindow!.location.hash);
    expect(src).toBe("#/30d/agent/week/thu-3");
  });
});

async function createSession(request: APIRequestContext, name: string): Promise<string> {
  const res = await request.post(`${API}/sessions`, {
    headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
    data: { name, working_dir: "/tmp" },
  });
  expect(res.ok()).toBeTruthy();
  return (await res.json()).id;
}

test.describe("Usage with a real turn @llm", () => {
  test.describe.configure({ timeout: 180_000 });

  test("a Claude turn is counted when it ends, under its engine and its conversation", async ({ page, request }) => {
    const name = `Usage probe ${Date.now()}`;
    const id = await createSession(request, name);
    await login(page, `/?session=${id}`);
    await page.locator(".chat-input-bar textarea").fill("Reply with exactly: USAGE-PROBE-OK");
    await page.locator("button.btn-send").click();
    await expect(page.locator(".msg-assistant", { hasText: "USAGE-PROBE-OK" }).first()).toBeVisible({ timeout: 120_000 });

    // Recorded from the turn's own result, with the engine's money figure.
    // The whole list, not the default top 20: in a full run the turns of the
    // tests before this one cost more than this probe's.
    type Spent = { session_id: string; name: string | null; cost_usd: number };
    const spent = async (since: string): Promise<Spent[]> => {
      const r = await request.get(`${API}/v1/usage/sessions?since=${since}&limit=200`, {
        headers: { Authorization: `Bearer ${TOKEN}` },
      });
      return (await r.json()) as Spent[];
    };
    await expect
      .poll(
        async () => (await spent("1d")).filter((s) => s.session_id === id && s.cost_usd > 0).length,
        { timeout: 30_000 }
      )
      .toBe(1);

    const app = await openUsage(page);
    await app.getByRole("button", { name: "7 days", exact: true }).click();
    await expect(app.locator("tr", { hasText: "Claude Code" }).first()).toBeVisible();
    await expect(app.locator("svg.chart path.seg").first()).toBeVisible();
    // The app lists the conversations that spent most over the range it
    // shows; whichever is first, its row says what it spent and its name is a
    // way back to it.
    const [top] = (await spent("7d")).filter((s) => s.name);
    const row = app.locator("tr", { hasText: top.name! }).first();
    await expect(row).toBeVisible();
    await expect(row).toContainText("$");
    await row.locator("a.session").click();
    await expect(page.locator(".chat-header")).toContainText(top.name!);
  });
});

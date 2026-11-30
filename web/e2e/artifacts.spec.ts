/**
 * Artifacts (docs/plans/apps-in-the-conversation.md §6), in a real browser:
 * a file the user sends is an artifact the moment it lands; a working-dir file
 * opened in the viewer is saved with "Save as artifact" and opens in the
 * bundled Artifacts app beside the conversation; the app's list searches and
 * filters, its artifact page renders by kind — HTML inside a sandboxed frame
 * that can't reach Octopus — and "Open the conversation" goes back to the
 * session the artifact came from.
 *
 * Pure UI. The one model call on the way — `/showme`'s resolver, which turns
 * what the user typed into a path — is answered by the test, so the bucket
 * needs no CLI; everything after it (the viewer, the save, the app) is real.
 */

import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const TOKEN = "changeme";
const API = "http://localhost:8765/api";
const headers = { Authorization: `Bearer ${TOKEN}` };
const jsonHeaders = { ...headers, "Content-Type": "application/json" };

// Unique per run: the e2e backend's data outlives a run, and the app lists
// every artifact the account has.
const RUN = Math.random().toString(36).slice(2, 8);
const SESSION_NAME = `Artifacts Probe ${RUN}`;
const UPLOAD = `brief-${RUN}.txt`;
const REPORT = `report-${RUN}.md`;
const PAGE = `page-${RUN}.html`;

let wd: string;
let sessionId: string;

test.describe.configure({ mode: "serial" });

test.beforeAll(async ({ request }) => {
  wd = fs.mkdtempSync(path.join(os.tmpdir(), "octopus-artifacts-e2e-"));
  fs.writeFileSync(path.join(wd, REPORT), "# Quarterly report\n\nRevenue is **up**.\n");
  // A page that, were it run on Octopus's origin, would read the app's
  // cookie and the parent's DOM. Sandboxed, it can do neither.
  fs.writeFileSync(
    path.join(wd, PAGE),
    `<!doctype html><html><body><h1 id="hello">Hello from the page</h1>
<p id="probe"></p>
<script>
  var out = [];
  try { out.push("cookie:" + (document.cookie ? "read" : "none")); } catch (e) { out.push("cookie:blocked"); }
  try { out.push("parent:" + (parent.document ? "reached" : "none")); } catch (e) { out.push("parent:blocked"); }
  document.getElementById("probe").textContent = out.join(" ");
</script></body></html>`
  );

  const created = await request.post(`${API}/sessions`, {
    headers: jsonHeaders,
    data: { name: SESSION_NAME, working_dir: wd },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  sessionId = (await created.json()).id;

  const sent = await request.post(`${API}/sessions/${sessionId}/attachments`, {
    headers,
    multipart: {
      file: { name: UPLOAD, mimeType: "text/plain", buffer: Buffer.from("the brief, as sent\n") },
    },
  });
  expect(sent.ok(), await sent.text()).toBeTruthy();
});

test.afterAll(async ({ request }) => {
  if (sessionId) {
    await request.delete(`${API}/sessions/${sessionId}`, { headers, timeout: 5_000 }).catch(() => {});
  }
  if (wd) fs.rmSync(wd, { recursive: true, force: true });
});

async function openSession(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
  const menu = page.locator(".btn-menu").first();
  if (await menu.isVisible()) await menu.click();
  const row = page.locator(".agent-item", { hasText: "Octo" });
  if ((await row.locator(".agent-fold.rotate-90").count()) === 0) await row.click();
  await page.locator(".session-item .session-name", { hasText: SESSION_NAME }).click();
  await expect(page.locator(".chat-header .crumb-current")).toHaveText(SESSION_NAME);
}

/** `/showme <name>` with the resolver answered by the test: the viewer opens
 *  on that working-dir file exactly as it would after a real resolve. */
async function showme(page: Page, name: string) {
  await page.route(`**/api/sessions/${sessionId}/showme/resolve`, (route) =>
    route.fulfill({ json: { path: path.join(wd, name) } })
  );
  await page.locator(".chat-input-bar textarea").fill(`/showme ${name}`);
  await page.locator("button.btn-send").click();
  const viewer = page.locator('[role="dialog"][data-state="open"]');
  await expect(viewer).toContainText(name);
  return viewer;
}

const panel = (page: Page) => page.getByTestId("app-panel");
const frame = (page: Page) => page.frameLocator(".app-panel-frame");

test("an upload is an artifact, and the app lists it with its conversation", async ({ request, page }) => {
  const listed = (await (
    await request.get(`${API}/artifacts?session_id=${sessionId}`, { headers })
  ).json()) as { name: string; origin: string; exists: boolean }[];
  expect(listed.map((a) => [a.name, a.origin, a.exists])).toEqual([[UPLOAD, "upload", true]]);

  await openSession(page);
  // Artifacts ships pinned, so it is in the sidebar of every account.
  const row = page.locator(".application-item", { hasText: "Artifacts" });
  await row.hover();
  await row.getByRole("button", { name: "Open Artifacts beside the conversation" }).click();
  await expect(panel(page)).toBeVisible();

  const app = frame(page);
  await app.getByLabel("Search artifacts").fill(RUN);
  const item = app.locator(".item", { hasText: UPLOAD });
  await expect(item).toHaveCount(1);
  await expect(item).toContainText(SESSION_NAME);
  await expect(item).toContainText("Sent by you");

  await item.click();
  await expect(app.locator("h1")).toHaveText(UPLOAD);
  await expect(app.locator(".viewer pre")).toHaveText("the brief, as sent");
  // The app reports where it is; the panel's header follows.
  await expect(panel(page).locator(".app-panel-title")).toContainText(UPLOAD);
});

test("Save as artifact from the viewer opens it in Artifacts beside the conversation", async ({ page }) => {
  await openSession(page);
  const viewer = await showme(page, REPORT);
  const save = viewer.getByTestId("save-artifact");
  await expect(save).toHaveAccessibleName("Save as artifact");
  await save.click();
  await expect(save).toHaveAccessibleName("Saved — open it in Artifacts");
  await save.click();

  await expect(page.locator('[role="dialog"][data-state="open"]')).toHaveCount(0);
  await expect(panel(page)).toBeVisible();
  const app = frame(page);
  await expect(app.locator(".heading h1")).toHaveText(REPORT);
  // Markdown, rendered — not the source.
  await expect(app.locator(".md h1")).toHaveText("Quarterly report");
  await expect(app.locator(".md strong")).toHaveText("up");

  // It is a reference: what the file says now is what the app shows.
  fs.writeFileSync(path.join(wd, REPORT), "# Quarterly report\n\nRevenue is **flat**.\n");
  await app.locator("a.back").click();
  await app.getByLabel("Search artifacts").fill(REPORT);
  await app.locator(".item", { hasText: REPORT }).click();
  await expect(app.locator(".md strong")).toHaveText("flat");

  // Saving the same file again is the same artifact, not a second one.
  const again = await showme(page, REPORT);
  await again.getByTestId("save-artifact").click();
  await expect(again.getByTestId("save-artifact")).toHaveAccessibleName("Saved — open it in Artifacts");
  const listed = (await (
    await page.request.get(`${API}/artifacts?session_id=${sessionId}`, { headers })
  ).json()) as { name: string }[];
  expect(listed.filter((a) => a.name === REPORT)).toHaveLength(1);
});

test("an HTML artifact runs in a sandbox that can't reach Octopus", async ({ page }) => {
  await openSession(page);
  const viewer = await showme(page, PAGE);
  const save = viewer.getByTestId("save-artifact");
  await save.click();
  await expect(save).toHaveAccessibleName("Saved — open it in Artifacts");
  await save.click();

  const page_ = frame(page).frameLocator(".html-frame");
  await expect(page_.locator("#hello")).toHaveText("Hello from the page");
  // An opaque origin: no cookie of Octopus's, no way into the app around it.
  await expect(page_.locator("#probe")).toHaveText("cookie:blocked parent:blocked");
  // Its source is one toggle away.
  await frame(page).getByRole("button", { name: "Source" }).click();
  await expect(frame(page).locator(".html pre")).toContainText('<h1 id="hello">');
});

test("a missing file says so, and Open the conversation returns to it", async ({ page }) => {
  fs.rmSync(path.join(wd, REPORT));
  await openSession(page);
  // Full width this time: the app's own view, away from the session.
  await page.locator(".application-item", { hasText: "Artifacts" }).click();
  await expect(page.locator(".application-view")).toBeVisible();
  const app = page.frameLocator(".application-frame");
  await app.getByLabel("Search artifacts").fill(REPORT);
  const item = app.locator(".item", { hasText: REPORT });
  await expect(item.locator(".badge.warn")).toHaveText("Missing");
  await item.click();
  await expect(app.locator(".notice-title")).toHaveText("This file no longer exists");

  await app.getByRole("button", { name: "Open the conversation" }).click();
  await expect(page.locator(".chat-header .crumb-current")).toHaveText(SESSION_NAME);
  await expect(page.locator(".application-view")).toHaveCount(0);
});

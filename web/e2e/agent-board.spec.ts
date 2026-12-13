/**
 * AgentBoard and the Ledger (docs/plans/ledger-and-agentboard.md §7, §8), in
 * a real browser: the bundled app lists every Agent's work by lane, filters by
 * agent and text, opens an item's detail and timeline, asks Octopus to open its
 * session, and follows work as it starts and ends without a reload; the agent
 * page's two Ledger settings persist.
 *
 * Pure UI. The work is made without a model: a rename and a background task
 * are what the Ledger records here (the turn path is pinned by the hermetic
 * and real-CLI suites), so the bucket needs no CLI.
 */

import { agentMenu, appMenu } from "./agentMenu";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const headers = { Authorization: `Bearer ${TOKEN}` };
const jsonHeaders = { ...headers, "Content-Type": "application/json" };

// Unique per run: the e2e backend's data outlives a run, and the board shows
// all of it.
const RUN = Math.random().toString(36).slice(2, 8);
const AGENT = `Board Agent ${RUN}`;
const OCTO_WORK = `Board Octo ${RUN}`;
const AGENT_WORK = `Board Work ${RUN}`;

// Where the background task runs: a session's working directory must exist.
let wd: string;
let agentId: string;
let octoSession: string;
let agentSession: string;

test.describe.configure({ mode: "serial" });

async function session(request: import("@playwright/test").APIRequestContext, name: string, agent?: string) {
  const made = await request.post(`${API}/sessions`, {
    headers: jsonHeaders,
    data: { name: `${name} (new)`, working_dir: wd, ...(agent ? { agent_id: agent } : {}) },
  });
  expect(made.ok(), await made.text()).toBeTruthy();
  const id = (await made.json()).id as string;
  // A rename is work the Ledger records: it makes the item without a model.
  const renamed = await request.patch(`${API}/sessions/${id}`, { headers: jsonHeaders, data: { name } });
  expect(renamed.ok(), await renamed.text()).toBeTruthy();
  return id;
}

test.beforeAll(async ({ request }) => {
  wd = fs.mkdtempSync(path.join(os.tmpdir(), "octopus-board-e2e-"));
  const agent = await request.post(`${API}/agents`, { headers: jsonHeaders, data: { name: AGENT } });
  expect(agent.ok(), await agent.text()).toBeTruthy();
  agentId = (await agent.json()).id;
  octoSession = await session(request, OCTO_WORK);
  agentSession = await session(request, AGENT_WORK, agentId);
  // The Ledger writes off the turn's path; wait until both items are there.
  await expect
    .poll(async () => {
      const r = await request.get(`${API}/v1/ledger`, { headers, params: { q: RUN } });
      return ((await r.json()).items as { title: string }[]).map((i) => i.title).sort();
    })
    .toEqual([AGENT_WORK, OCTO_WORK].sort());
});

test.afterAll(async ({ request }) => {
  for (const id of [octoSession, agentSession]) {
    if (id) await request.delete(`${API}/sessions/${id}`, { headers, timeout: 5_000 }).catch(() => {});
  }
  if (agentId) await request.post(`${API}/agents/${agentId}/archive`, { headers }).catch(() => {});
  if (wd) fs.rmSync(wd, { recursive: true, force: true });
});

/** Sign in, unless this browser context already is (a second page of it). */
async function login(page: Page) {
  await page.goto("/");
  const password = page.locator('input[type="password"]');
  const connected = page.locator(".conn-status.on");
  await expect(password.or(connected).first()).toBeVisible({ timeout: 15_000 });
  if (await password.isVisible()) {
    await password.fill(TOKEN);
    await page.locator("button.btn-login").click();
  }
  await expect(connected).toBeVisible({ timeout: 15_000 });
}

/** AgentBoard ships pinned: open it beside a conversation — this run's Octo
 *  session — from the sidebar. */
async function openBoard(page: Page) {
  const menu = page.locator(".btn-menu").first();
  if (await menu.isVisible()) await menu.click();
  const octo = page.locator(".agent-item", { hasText: "Octo" });
  if ((await octo.locator(".agent-fold.rotate-90").count()) === 0) await octo.click();
  await page.locator(".session-item .session-name", { hasText: OCTO_WORK }).click();
  await expect(page.locator(".chat-header .crumb-current")).toHaveText(OCTO_WORK);
  await appMenu(page, page.locator(".application-item", { hasText: "AgentBoard" }), "beside");
  await expect(page.getByTestId("app-panel")).toBeVisible();
  const app = page.frameLocator(".app-panel-frame");
  await app.getByLabel("Search").fill(RUN);
  return app;
}

const lane = (app: ReturnType<Page["frameLocator"]>, key: string) => app.locator(`[data-lane="${key}"]`);

test("the board lists work by lane, filters by agent, and opens an item and its session", async ({ page }) => {
  await login(page);
  const app = await openBoard(page);
  const recent = lane(app, "idle");
  await expect(recent.locator(".card")).toHaveCount(2);
  const card = recent.locator(".card", { hasText: AGENT_WORK });
  await expect(card).toContainText(AGENT);
  await expect(lane(app, "working").locator(".card")).toHaveCount(0);

  // One agent's work.
  await app.getByLabel("Agent").selectOption({ label: AGENT });
  await expect(recent.locator(".card")).toHaveCount(1);
  await expect(recent.locator(".card")).toContainText(AGENT_WORK);

  // An item: its timeline records the rename that made it.
  await recent.locator(".card", { hasText: AGENT_WORK }).click();
  await expect(app.locator("h1.item-title")).toHaveText(AGENT_WORK);
  await expect(app.locator(".item-meta .chip")).toHaveText("Idle");
  await expect(app.locator(".timeline")).toContainText("Renamed");
  await expect(page.getByTestId("app-panel").locator(".app-panel-title")).toContainText(AGENT_WORK);

  // Open session asks Octopus to go there.
  await app.getByRole("button", { name: "Open session" }).click();
  await expect(page.locator(".chat-header .crumb-current")).toHaveText(AGENT_WORK);
});

test("the board follows work as it starts and ends, without a reload", async ({ page, request }) => {
  await login(page);
  const app = await openBoard(page);
  await expect(lane(app, "idle").locator(".card", { hasText: OCTO_WORK })).toBeVisible();

  const started = await request.post(`${API}/v1/bg`, {
    headers: jsonHeaders,
    data: { command: "sleep 8", description: `board probe ${RUN}`, session: octoSession },
  });
  expect(started.ok(), await started.text()).toBeTruthy();

  const working = lane(app, "working").locator(".card", { hasText: OCTO_WORK });
  await expect(working).toBeVisible({ timeout: 15_000 });
  await expect(working).toContainText("1 in background");
  await expect(lane(app, "idle").locator(".card", { hasText: OCTO_WORK })).toHaveCount(0);

  await expect(lane(app, "idle").locator(".card", { hasText: OCTO_WORK })).toBeVisible({ timeout: 25_000 });
  await expect(lane(app, "working").locator(".card", { hasText: OCTO_WORK })).toHaveCount(0);

  // The timeline has it too.
  await lane(app, "idle").locator(".card", { hasText: OCTO_WORK }).click();
  await expect(app.locator(".timeline")).toContainText(`board probe ${RUN}`);
  await expect(app.locator(".timeline")).toContainText("Background task ended");
});

test("an agent's two Ledger settings persist from the agent page", async ({ context, request }) => {
  let page = await context.newPage();
  await login(page);
  await agentMenu(page, page.locator(".agent-item", { hasText: AGENT }), "config");
  // Who reads whose work is on the config's Sharing tab.
  await page.locator(".agent-form-tab-sharing").click();
  await expect(page.locator(".agent-settings")).toBeVisible();

  const sees = page.locator("input.agent-ledger-sees");
  const shares = page.locator("input.agent-ledger-shared");
  await expect(sees).toBeChecked();
  await expect(shares).toBeChecked();
  await shares.uncheck();
  await page.locator(".btn-agent-save").click();

  await expect
    .poll(async () => (await (await request.get(`${API}/agents/${agentId}`, { headers })).json()).ledger_shared)
    .toBe(false);

  // Reopened in a fresh page, the form says what the server kept.
  await page.close();
  page = await context.newPage();
  await login(page);
  await agentMenu(page, page.locator(".agent-item", { hasText: AGENT }), "config");
  // Who reads whose work is on the config's Sharing tab.
  await page.locator(".agent-form-tab-sharing").click();
  await expect(page.locator("input.agent-ledger-shared")).not.toBeChecked();
  await expect(page.locator("input.agent-ledger-sees")).toBeChecked();
});

/**
 * Applications in the conversation (docs/plans/apps-in-the-conversation.md
 * §4–§5), in a real browser: an agent's `octox apps open` card opens the app
 * beside the chat at that page; a second card moves the open app by its hash
 * without reloading it; the app's own navigation is reflected in the panel's
 * header; Back, full width, close; an app asking Octopus to open a page; the
 * handle resizes it; and on a phone it is a sheet over the chat.
 *
 * Pure UI. The app is made ready without a model: its files are written
 * straight into its directory and one more build turn is asked for, which
 * ends at once (no CLI is signed in for this bucket) and is then judged by
 * whether the entry page exists — the same rule a real build is.
 */

import * as fs from "node:fs";
import * as path from "node:path";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const headers = { Authorization: `Bearer ${TOKEN}` };
const jsonHeaders = { ...headers, "Content-Type": "application/json" };

const APP_NAME = "Panel Probe App";
const SESSION_NAME = "Panel Probe Session";

// A hash-routed page that does what the build brief asks of an app: routes by
// hash, says where it is, and can ask Octopus to open a page. `#load` is new
// on every document load, so a navigation that should not reload can be told
// from one that did.
const INDEX = `<!doctype html>
<html><head><meta charset="utf-8"><title>Probe</title></head>
<body>
  <h1 id="where"></h1>
  <p id="load"></p>
  <a id="go-c" href="#/note/c">to c</a>
  <button id="ask-open" type="button">open z</button>
  <script>
    document.getElementById("load").textContent = Math.random().toString(36).slice(2);
    function show() {
      var t = location.hash;
      document.getElementById("where").textContent = t || "front";
      parent.postMessage(
        { type: "octopus:v1:location", target: t, title: t ? "Page " + t.split("/").pop() : "Front" },
        location.origin
      );
    }
    addEventListener("hashchange", show);
    show();
    document.getElementById("ask-open").onclick = function () {
      parent.postMessage({ type: "octopus:v1:open", target: "#/note/z" }, location.origin);
    };
  </script>
</body></html>`;

const MANIFEST = {
  links: [{ target: "#/note/{name}", describe: "A note, by name" }],
  navigate: "hash",
};

type AppRow = { id: string; name: string; status: string; app_dir: string; session_id: string | null };

let app: AppRow;
let sessionId: string;

async function readyApp(request: APIRequestContext): Promise<AppRow> {
  const agents = (await (await request.get(`${API}/agents`, { headers })).json()) as { id: string }[];
  const created = await request.post(`${API}/applications`, {
    headers: jsonHeaders,
    data: { name: APP_NAME, description: "A probe with pages", agent_id: agents[0].id },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  const row = (await created.json()) as AppRow;
  const status = async () =>
    ((await (await request.get(`${API}/applications/${row.id}`, { headers })).json()) as AppRow).status;
  // The first build turn ends without a model; wait for it before writing, so
  // nothing it does can race the files below.
  await expect.poll(status, { timeout: 30_000 }).not.toBe("building");
  fs.writeFileSync(path.join(row.app_dir, "index.html"), INDEX);
  fs.writeFileSync(path.join(row.app_dir, "octopus.json"), JSON.stringify(MANIFEST));
  const rebuilt = await request.post(`${API}/applications/${row.id}/build`, {
    headers: jsonHeaders,
    data: { prompt: "nothing — the files are already written" },
  });
  expect(rebuilt.ok(), await rebuilt.text()).toBeTruthy();
  await expect.poll(status, { timeout: 30_000 }).toBe("ready");
  return row;
}

/** An `octox apps open` call as a Claude `Bash` row: its stdout is the JSON
 * the card reads, a refusal is `octox`'s error object on stderr after the
 * exit-code line the CLI records. The server works out `message.octo` from the
 * command as it reads the row back. */
function openCall(id: string, target: string, title: string, linkApp: string | null) {
  const content = linkApp
    ? JSON.stringify({ link: { app: linkApp, target, title, subtitle: APP_NAME }, note: "…" })
    : "Exit code 3\n" +
      JSON.stringify({ error: { status: 404, message: `No app '${title}'. The apps there are: '${APP_NAME}'` } });
  const words = ["octo", "apps", "open", `'${linkApp ? APP_NAME : title}'`];
  if (target) words.push(`'${target}'`);
  words.push("--title", `'${title}'`);
  return [
    {
      role: "assistant",
      type: "tool_use",
      tool_name: "Bash",
      tool_use_id: id,
      tool_input: { command: words.join(" ") },
    },
    { role: "user", type: "tool_result", tool_use_id: id, content, ...(linkApp ? {} : { is_error: true }) },
  ];
}

/** The same call as the `mcp__apps__open` tool of transcripts from before
 * `octox`, which must keep drawing its card. */
function legacyOpenCall(id: string, target: string, title: string, linkApp: string) {
  return [
    {
      role: "assistant",
      type: "tool_use",
      tool_name: "mcp__apps__open",
      tool_use_id: id,
      tool_input: { app: APP_NAME, target, title },
    },
    {
      role: "user",
      type: "tool_result",
      tool_use_id: id,
      content: JSON.stringify({ link: { app: linkApp, target, title, subtitle: APP_NAME } }),
    },
  ];
}

test.describe.configure({ mode: "serial" });

test.beforeAll(async ({ request }) => {
  app = await readyApp(request);
  const imported = await request.post(`${API}/sessions/import`, {
    headers: jsonHeaders,
    data: {
      name: SESSION_NAME,
      working_dir: "/tmp",
      messages: [
        { role: "user", type: "text", content: "show me my notes" },
        ...openCall("t-a", "#/note/a", "Note A", app.id),
        ...legacyOpenCall("t-b", "#/note/b", "Note B", app.id),
        ...openCall("t-x", "", "Notion", null),
        { role: "assistant", type: "text", content: "Here they are." },
      ],
    },
  });
  expect(imported.ok(), await imported.text()).toBeTruthy();
  sessionId = (await imported.json()).id;
});

test.afterAll(async ({ request }) => {
  const del = (url: string) => request.delete(url, { headers, timeout: 5_000 }).catch(() => {});
  if (sessionId) await del(`${API}/sessions/${sessionId}`);
  if (app) {
    await del(`${API}/applications/${app.id}`);
    if (app.session_id) await del(`${API}/sessions/${app.session_id}`);
  }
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

const panel = (page: Page) => page.getByTestId("app-panel");
const frame = (page: Page) => page.frameLocator(".app-panel-frame");

test("an app link opens the app beside the chat, and the panel follows it", async ({ page }) => {
  await openSession(page);

  // Two cards, and a call that linked nothing says so in the same shape.
  const cards = page.getByTestId("app-link-card");
  await expect(cards).toHaveCount(2);
  await expect(page.getByTestId("app-link-refused")).toContainText("No app 'Notion'");
  // Each card says all its call's result does, the refusal included, so the
  // raw result rows are not shown under them (lib/cardedTools).
  await expect(page.locator(".msg-tool-result")).toHaveCount(0);
  await expect(page.locator(".msg-tool")).toHaveCount(3);
  const heights = await page
    .locator("[data-testid^=app-link]")
    .evaluateAll((els) => els.map((e) => Math.round(e.getBoundingClientRect().height)));
  expect(new Set(heights).size).toBe(1);

  // Card A → the panel, at A. The app says where it is; the header shows it.
  await page.getByRole("button", { name: "Open Note A beside the conversation" }).click();
  await expect(panel(page)).toBeVisible();
  await expect(frame(page).locator("#where")).toHaveText("#/note/a");
  await expect(panel(page).locator(".app-panel-title")).toHaveText("Page a");
  await expect(page.locator(".chat-messages")).toBeVisible();
  const load = await frame(page).locator("#load").textContent();

  // Card B → the same document moved by its hash, not reloaded.
  await page.getByRole("button", { name: "Open Note B beside the conversation" }).click();
  await expect(frame(page).locator("#where")).toHaveText("#/note/b");
  await expect(frame(page).locator("#load")).toHaveText(load!);
  await expect(panel(page).locator(".app-panel-title")).toHaveText("Page b");

  // The app's own link: the panel follows, without a new entry to go back to.
  await frame(page).locator("#go-c").click();
  await expect(panel(page).locator(".app-panel-title")).toHaveText("Page c");

  // Back → where the panel was before card B: A.
  await panel(page).getByRole("button", { name: "Back" }).click();
  await expect(frame(page).locator("#where")).toHaveText("#/note/a");
  await expect(panel(page).getByRole("button", { name: "Back" })).toBeDisabled();

  // The app asks Octopus to open a page: a new entry, Back returns.
  await frame(page).locator("#ask-open").click();
  await expect(frame(page).locator("#where")).toHaveText("#/note/z");
  await expect(panel(page).getByRole("button", { name: "Back" })).toBeEnabled();

  // Copy link is the Octopus URL of that page.
  await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
  await panel(page).getByRole("button", { name: "Copy link" }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
    new URL(`/apps/${app.id}/#/note/z`, page.url()).href
  );

  // Full width → the application view at that page.
  await panel(page).getByRole("button", { name: "Open full width" }).click();
  await expect(page.locator(".application-view")).toBeVisible();
  await expect(page.frameLocator(".application-frame").locator("#where")).toHaveText("#/note/z");

  // Back in the session, its panel is where it was; close takes it away.
  await page.locator(".session-item .session-name", { hasText: SESSION_NAME }).click();
  await expect(panel(page)).toBeVisible();
  await expect(frame(page).locator("#where")).toHaveText("#/note/z");
  await panel(page).getByRole("button", { name: "Close the panel" }).click();
  await expect(panel(page)).toHaveCount(0);
});

test("the handle resizes the panel and the width is remembered", async ({ page }) => {
  await openSession(page);
  await page.getByRole("button", { name: "Open Note A beside the conversation" }).click();
  const before = (await panel(page).boundingBox())!.width;
  const handle = page.getByRole("separator", { name: "Resize the app panel" });
  const box = (await handle.boundingBox())!;
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x - 120, box.y + box.height / 2, { steps: 6 });
  await page.mouse.up();
  const after = (await panel(page).boundingBox())!.width;
  expect(after).toBeGreaterThan(before + 100);

  await page.reload();
  await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
  expect(await page.evaluate(() => Number(localStorage.getItem("octopus.panelWidth")))).toBe(
    Math.round(after)
  );
});

test("the sidebar and the app view open an app beside the conversation", async ({ page }) => {
  await openSession(page);
  // A new application is pinned, so it is in the sidebar.
  const row = page.locator(".application-item", { hasText: APP_NAME });
  await row.hover();
  await row.getByRole("button", { name: `Open ${APP_NAME} beside the conversation` }).click();
  await expect(frame(page).locator("#where")).toHaveText("front");
  await expect(panel(page).locator(".app-panel-title")).toHaveText("Front");
  await panel(page).getByRole("button", { name: "Close the panel" }).click();
  // From the app's own view: back to the chat, with it beside.
  await page.getByRole("button", { name: "Open Note B beside the conversation" }).click({
    modifiers: ["ControlOrMeta"],
  });
  await expect(page.locator(".application-view")).toBeVisible();
  await page.locator(".application-view .btn-application-beside").click();
  await expect(page.locator(".chat-messages")).toBeVisible();
  await expect(frame(page).locator("#where")).toHaveText("#/note/b");
});

test.describe("on a phone", () => {
  test.use({ viewport: { width: 390, height: 780 }, isMobile: true, hasTouch: true });

  test("the panel is a sheet over the chat", async ({ page }) => {
    await openSession(page);
    await page.getByRole("button", { name: "Open Note A beside the conversation" }).click();
    await expect(frame(page).locator("#where")).toHaveText("#/note/a");
    const box = (await panel(page).boundingBox())!;
    expect(Math.round(box.x)).toBe(0);
    expect(Math.round(box.width)).toBe(390);
    await expect(page.getByRole("separator", { name: "Resize the app panel" })).toBeHidden();
    await panel(page).getByRole("button", { name: "Close the panel" }).click();
    await expect(page.locator(".chat-messages")).toBeVisible();
  });

  test("an app's header actions are a menu with their names (interaction-review.md §3)", async ({ page }) => {
    await openSession(page);
    // The app itself, from the sidebar.
    await page.locator(".btn-menu:visible").first().click();
    await page.locator(".application-item", { hasText: APP_NAME }).click();
    await expect(page.locator(".application-view")).toBeVisible();
    await expect(page.locator(".application-view .btn-application-reload")).toHaveCount(0);
    await page.getByRole("button", { name: "More actions" }).click();
    const menu = page.getByRole("menu");
    for (const name of ["Reload the app", "Open in a new tab", "Archive this application"]) {
      await expect(menu.getByRole("menuitem", { name })).toBeVisible();
    }
  });
});

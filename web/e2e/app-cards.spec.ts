/**
 * App tools and their cards (docs/plans/app-tools-and-cards.md), in a real
 * browser against a real app backend.
 *
 * The fixture app declares four tools in its `octopus.json` and runs them on
 * a real backend (a Python server Octopus starts from its `start.sh`):
 *
 *   - `find` answers with a `list` card whose items open notes;
 *   - `thumb` answers with a `media` card showing one of the app's files;
 *   - `ping` answers with text alone, so its result keeps its row;
 *   - `job` answers at once with a `progress` card and then finishes it
 *     itself, through `PUT $OCTOPUS_CARDS_API/<card_id>`.
 *
 * Fast: the calls go through `/api/v1/apps/{app}/tools/{tool}` (what `octox
 * apps call` calls) and the transcript is imported with their answers, as the
 * `octox apps call` shell calls a model makes — and one as the
 * `mcp__apps__<app>__<tool>` call of a transcript from before `octox`, which
 * must keep drawing its card. The cards draw, open the app beside the chat,
 * and follow an update live over the socket.
 *
 * @llm: a real model runs `octox apps call` for `job`, the backend moves the
 * card on by itself, and a reload shows the card where the backend left it.
 */

import * as fs from "node:fs";
import * as path from "node:path";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const ORIGIN = `${E2E_SERVER}`;
const headers = { Authorization: `Bearer ${TOKEN}` };
const jsonHeaders = { ...headers, "Content-Type": "application/json" };

const APP_NAME = "Card Probe App";
const SESSION_NAME = "Card Probe Session";

const INDEX = `<!doctype html>
<html><head><meta charset="utf-8"><title>Card probe</title></head>
<body>
  <h1 id="where"></h1>
  <script>
    function show() { document.getElementById("where").textContent = location.hash || "front"; }
    addEventListener("hashchange", show);
    show();
  </script>
</body></html>`;

const THUMB = `<svg xmlns="http://www.w3.org/2000/svg" width="160" height="90" viewBox="0 0 160 90">
<rect width="160" height="90" fill="#2563b8"/><circle cx="80" cy="45" r="24" fill="#fff"/></svg>`;

// The backend: stdlib only, one endpoint, the tool's name says what it does.
const SERVE = String.raw`
import json, os, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ["OCTOPUS_APP_TOKEN"]
CARDS = os.environ["OCTOPUS_CARDS_API"]

def progress(value, label, tone, status):
    return {"layout": "progress", "title": "Indexing the vault", "subtitle": "Card probe",
            "status": {"label": status, "tone": tone}, "progress": {"value": value, "label": label},
            "fields": [{"label": "Files", "value": label}]}

def finish(card_id):
    for version, card in ((2, progress(0.5, "21 of 42", "busy", "Indexing")),
                          (3, progress(1, "42 of 42", "ok", "Done"))):
        time.sleep(1.5)
        req = urllib.request.Request(CARDS + "/" + card_id, method="PUT",
            data=json.dumps({"card": card, "version": version}).encode(),
            headers={"Content-Type": "application/json", "X-Octopus-App-Token": TOKEN})
        urllib.request.urlopen(req, timeout=10).read()

class H(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.headers.get("X-Octopus-App-Token") != TOKEN:
            self.send_response(403); self.end_headers(); return
        req = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
        tool = req["tool"]
        if tool == "find":
            q = req["arguments"]["query"]
            body = {"text": "3 notes match " + q, "card": {
                "layout": "list", "title": "Notes matching " + q, "subtitle": "3 of 12 notes",
                "status": {"label": "Done", "tone": "ok"},
                "items": [{"title": "Alpha", "subtitle": "notes/alpha.md", "target": "#/note/alpha"},
                          {"title": "Beta", "subtitle": "notes/beta.md", "target": "#/note/beta"},
                          {"title": "Gamma", "subtitle": "notes/gamma.md", "target": "#/note/gamma"}],
                "actions": [{"label": "Open all", "open": "#/note/all"},
                            {"label": "Summarize", "send": "Summarize the three notes."}]}}
        elif tool == "thumb":
            body = {"text": "a thumbnail", "card": {"layout": "media", "title": "Thumbnail",
                    "image": "thumb.svg", "caption": "160 x 90"}}
        elif tool == "todo":
            body = {"text": "2 to do", "card": {
                "layout": "list", "title": "Today", "subtitle": "0 of 2 done",
                "items": [{"title": "Buy beans", "send": "Mark done: Buy beans"},
                          {"title": "Gym", "send": "Mark done: Gym"}],
                "actions": [{"label": "Open note", "open": "#/note/today"}]}}
        elif tool == "ping":
            body = {"text": "pong"}
        elif tool == "job":
            threading.Thread(target=finish, args=(req["card_id"],), daemon=True).start()
            body = {"text": "Indexing started; the card shows progress.",
                    "card": progress(None, "starting", "busy", "Indexing")}
        else:
            body = {"text": "unknown tool"}
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass

ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
`;
import { E2E_SERVER } from "../playwright.config";

const tool = (name: string, description: string, schema: object = { type: "object", properties: {} }) => ({
  name,
  description,
  input_schema: schema,
  endpoint: "api/tools",
});

const MANIFEST = {
  links: [{ target: "#/note/{name}", describe: "A note, by name" }],
  navigate: "hash",
  tools: [
    tool("find", "Find notes by words. Returns the matches.", {
      type: "object",
      properties: { query: { type: "string" } },
      required: ["query"],
    }),
    tool("thumb", "Show the thumbnail."),
    tool("todo", "Today's checklist; a row sends a message to tick it."),
    tool("ping", "Answer pong."),
    tool("job", "Start indexing; the card shows its progress until it is done."),
  ],
};

type AppRow = { id: string; name: string; status: string; app_dir: string; session_id: string | null };

let app: AppRow;
let scratch: string;
let sessionId: string;
const results: Record<string, { text: string; card: { id: string; version: number } | null }> = {};

/** `mcp__apps__<app>__<tool>`, the name a transcript from before `octox` has:
 *  the app's key is its directory's name, lowered. */
function qualified(row: AppRow, name: string): string {
  const key = path.basename(row.app_dir).toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  return `mcp__apps__${key}__${name}`;
}

/** The fixture app, made without a model: a fork of the bundled Artifacts
 *  app is an ordinary app at once — files copied, no build session, ready
 *  because its entry page exists — whose files are then replaced with the
 *  probe's. (Creating one would start a real build turn wherever a CLI is
 *  signed in, as it is in the @llm bucket.) */
async function readyApp(request: APIRequestContext): Promise<AppRow> {
  const agents = (await (await request.get(`${API}/agents`, { headers })).json()) as { id: string }[];
  const apps = (await (await request.get(`${API}/applications`, { headers })).json()) as (AppRow & { bundled: string | null })[];
  const artifacts = apps.find((a) => a.bundled === "artifacts");
  expect(artifacts, "the bundled Artifacts app").toBeTruthy();
  const forked = await request.post(`${API}/applications/${artifacts!.id}/fork`, {
    headers: jsonHeaders,
    data: { name: APP_NAME, agent_id: agents[0].id },
  });
  expect(forked.ok(), await forked.text()).toBeTruthy();
  const row = (await forked.json()) as AppRow;
  expect(row.status).toBe("ready");
  fs.writeFileSync(path.join(row.app_dir, "index.html"), INDEX);
  fs.writeFileSync(path.join(row.app_dir, "thumb.svg"), THUMB);
  fs.writeFileSync(path.join(row.app_dir, "octopus.json"), JSON.stringify(MANIFEST));
  fs.mkdirSync(`${row.app_dir}.runtime`, { recursive: true });
  fs.writeFileSync(path.join(`${row.app_dir}.runtime`, "serve.py"), SERVE);
  const start = path.join(row.app_dir, "start.sh");
  fs.writeFileSync(start, '#!/usr/bin/env bash\nexec python3 "$APP_RUNTIME_DIR/serve.py"\n');
  fs.chmodSync(start, 0o755);
  return row;
}

/** An `octox apps call` as a Claude `Bash` row: its stdout is the JSON the
 *  card reads. The server works out `message.octo` as it reads the row back. */
function callOf(id: string, name: string, input: object, answer: object) {
  const command = `octox apps call '${APP_NAME}' ${name} --json '${JSON.stringify(input)}'`;
  return [
    { role: "assistant", type: "tool_use", tool_name: "Bash", tool_use_id: id, tool_input: { command } },
    { role: "user", type: "tool_result", tool_use_id: id, content: JSON.stringify(answer) },
  ];
}

/** The same call as the MCP tool of a transcript from before `octox`. */
function legacyCallOf(id: string, name: string, input: object, answer: object) {
  return [
    { role: "assistant", type: "tool_use", tool_name: qualified(app, name), tool_use_id: id, tool_input: input },
    // As Claude Code records an MCP tool's plain-content answer: its content list.
    { role: "user", type: "tool_result", tool_use_id: id, content: JSON.stringify([{ type: "text", text: JSON.stringify(answer) }]) },
  ];
}

/** With the sidebar showing Octo's sessions, open `name`. A reload keeps
 *  the sign-in and folds the sidebar again, so this is what follows one. */
async function pickSession(page: Page, name: string) {
  await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
  const menu = page.locator(".btn-menu").first();
  if (await menu.isVisible()) await menu.click();
  const row = page.locator(".agent-item", { hasText: "Octo" });
  if ((await row.locator(".agent-fold.rotate-90").count()) === 0) await row.click();
  await page.locator(".session-item .session-name", { hasText: name }).click();
  await expect(page.locator(".chat-header .crumb-current")).toHaveText(name);
}

async function openSession(page: Page, name: string) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await pickSession(page, name);
}

test.describe.configure({ mode: "serial" });

test.beforeAll(async ({ request }) => {
  app = await readyApp(request);
  // The calls run against a session of their own: the transcript that shows
  // them is imported after, with their answers in it.
  const s = await request.post(`${API}/sessions`, { headers: jsonHeaders, data: { name: "Card Probe Scratch", working_dir: "/tmp" } });
  expect(s.ok(), await s.text()).toBeTruthy();
  scratch = (await s.json()).id;
  for (const [name, args] of [["find", { query: "probe" }], ["thumb", {}], ["todo", {}], ["ping", {}]] as const) {
    const r = await request.post(`${API}/v1/apps/${app.id}/tools/${name}`, {
      headers: jsonHeaders,
      data: { arguments: args, session: scratch },
      timeout: 60_000,
    });
    expect(r.ok(), await r.text()).toBeTruthy();
    results[name] = await r.json();
  }
  const imported = await request.post(`${API}/sessions/import`, {
    headers: jsonHeaders,
    data: {
      name: SESSION_NAME,
      working_dir: "/tmp",
      messages: [
        { role: "user", type: "text", content: "find my probe notes" },
        ...callOf("t-find", "find", { query: "probe" }, results.find),
        ...legacyCallOf("t-thumb", "thumb", {}, results.thumb),
        ...callOf("t-todo", "todo", {}, results.todo),
        ...callOf("t-ping", "ping", {}, results.ping),
        { role: "assistant", type: "text", content: "Here they are." },
      ],
    },
  });
  expect(imported.ok(), await imported.text()).toBeTruthy();
  sessionId = (await imported.json()).id;
});

test.afterAll(async ({ request }) => {
  const del = (url: string) => request.delete(url, { headers, timeout: 5_000 }).catch(() => {});
  for (const id of [sessionId, scratch]) if (id) await del(`${API}/sessions/${id}`);
  if (app) {
    await del(`${API}/applications/${app.id}`);
    if (app.session_id) await del(`${API}/sessions/${app.session_id}`);
  }
});

const panelFrame = (page: Page) => page.frameLocator(".app-panel-frame");

test.describe("App tool cards", () => {
  test("a tool's card draws in the conversation and opens the app beside it", async ({ page }) => {
    expect(results.find.card?.version).toBe(1);
    expect(results.ping.card).toBeNull();
    await openSession(page, SESSION_NAME);

    const cards = page.getByTestId("app-data-card");
    await expect(cards).toHaveCount(3);
    const list = cards.filter({ hasText: "Notes matching probe" });
    await expect(list.getByTestId("card-subtitle")).toHaveText("3 of 12 notes");
    await expect(list.getByTestId("card-item")).toHaveCount(3);
    await expect(list.getByTestId("card-status")).toHaveText("Done");
    // The picture is the app's own file, and its box is 16:9 before and after.
    const media = cards.filter({ hasText: "Thumbnail" });
    await expect(media.getByTestId("card-image")).toHaveJSProperty("complete", true);
    const box = await media.getByTestId("card-body").boundingBox();
    expect(Math.round((box!.width / box!.height) * 9)).toBe(16);

    // The carded calls show their card, not their JSON; text alone keeps its row.
    await expect(page.locator(".msg-tool")).toHaveCount(4);
    await expect(page.locator(".msg-tool-result")).toHaveCount(1);
    await expect(page.locator(".msg-tool-result")).toContainText("pong");

    // An item → the app beside the chat, at that note.
    await list.getByText("Beta", { exact: true }).click();
    await expect(page.getByTestId("app-panel")).toBeVisible();
    await expect(panelFrame(page).locator("#where")).toHaveText("#/note/beta");
    // An action → the same, at its page.
    await list.getByRole("button", { name: "Open all" }).click();
    await expect(panelFrame(page).locator("#where")).toHaveText("#/note/all");
    // `send` says what it sends before it is clicked.
    await expect(list.getByRole("button", { name: "Summarize" })).toHaveAttribute("title", "Sends: Summarize the three notes.");
  });

  test("an update arrives live, and the card does not move", async ({ page, request }) => {
    await openSession(page, SESSION_NAME);
    const list = page.getByTestId("app-data-card").filter({ has: page.getByText("Alpha", { exact: true }) });
    await expect(list).toHaveAttribute("data-version", "1");
    const before = await list.boundingBox();
    const id = results.find.card!.id;

    const updated = await request.put(`${ORIGIN}/apps/${app.id}/octopus/cards/${id}`, {
      headers: jsonHeaders,
      data: {
        version: 2,
        card: {
          layout: "list",
          title: "Notes matching probe (updated)",
          subtitle: "1 of 12 notes",
          status: { label: "Refreshing", tone: "busy" },
          items: [{ title: "Alpha", subtitle: "notes/alpha.md", target: "#/note/alpha" }],
          actions: [{ label: "Open all", open: "#/note/all" }],
        },
      },
    });
    expect(updated.ok(), await updated.text()).toBeTruthy();
    await expect(list).toHaveAttribute("data-version", "2");
    await expect(list.getByTestId("card-title")).toHaveText("Notes matching probe (updated)");
    await expect(list.getByTestId("card-status")).toHaveText("Refreshing");
    await expect(list.getByTestId("card-item")).toHaveCount(1);
    const after = await list.boundingBox();
    expect(Math.round(after!.height)).toBe(Math.round(before!.height));

    // A stale writer is refused; a change of shape too.
    const stale = await request.put(`${ORIGIN}/apps/${app.id}/octopus/cards/${id}`, {
      headers: jsonHeaders,
      data: { version: 2, card: { layout: "list", title: "x", items: [], actions: [{ label: "a", open: "" }] } },
    });
    expect(stale.status()).toBe(409);
    const reshaped = await request.put(`${ORIGIN}/apps/${app.id}/octopus/cards/${id}`, {
      headers: jsonHeaders,
      data: { version: 3, card: { layout: "summary", title: "x", actions: [{ label: "a", open: "" }] } },
    });
    expect(reshaped.status()).toBe(422);
  });

  // Last: the turn the click starts adds rows, which the tests above don't expect.
  test("clicking an item that carries `send` sends it, as typed", async ({ page }) => {
    // What the browser puts on the socket is what counts: a click that draws
    // nothing and sends nothing is exactly the failure this guards.
    const sent: string[] = [];
    page.on("websocket", (ws) =>
      ws.on("framesent", (f) => {
        const raw = typeof f.payload === "string" ? f.payload : f.payload.toString();
        try {
          const m = JSON.parse(raw);
          if (m.type === "send_message") sent.push(m.content);
        } catch {
          /* not ours */
        }
      }),
    );
    await openSession(page, SESSION_NAME);
    const todo = page.getByTestId("app-data-card").filter({ hasText: "Today" });
    const row = todo.getByTestId("card-item").filter({ hasText: "Gym" }).getByRole("button");
    await expect(row).toBeEnabled();
    await expect(row).toHaveAttribute("title", "Sends: Mark done: Gym");
    await row.click();
    await expect.poll(() => sent).toEqual(["Mark done: Gym"]);
    await expect(page.locator(".msg-user .msg-content").last()).toContainText("Mark done: Gym");
  });
});

test.describe("App tool cards @llm", () => {
  test.setTimeout(180_000);

  test("a real agent calls an app's tool; the backend finishes the card; a reload keeps it", async ({ page, request }) => {
    const s = await request.post(`${API}/sessions`, { headers: jsonHeaders, data: { name: "Card Probe Live", working_dir: "/tmp" } });
    expect(s.ok(), await s.text()).toBeTruthy();
    const live = (await s.json()).id as string;
    try {
      await openSession(page, "Card Probe Live");
      // The tool as `octox apps tools` lists it, under the app's own name.
      const listed = await request.get(`${API}/v1/apps/${app.id}/tools`, { headers });
      expect(listed.ok(), await listed.text()).toBeTruthy();
      const offered = ((await listed.json()) as { name: string }[]).some((t) => t.name === "job");
      expect(offered, "the probe's job tool is offered").toBeTruthy();
      await page
        .locator(".chat-input-bar textarea")
        .fill(
          `Run this in your shell right now, exactly: octox apps call '${APP_NAME}' job --json '{}'\n` +
            "Then reply with just the word OK.",
        );
      await page.locator("button.btn-send").click();

      const card = page.getByTestId("app-data-card").filter({ hasText: "Indexing the vault" });
      const failed = page.getByTestId("app-data-card-failed");
      await expect(card.or(failed)).toBeVisible({ timeout: 90_000 });
      expect(await failed.count(), (await failed.allTextContents()).join(" | ")).toBe(0);
      const height = Math.round((await card.boundingBox())!.height);
      // The backend moves it on by itself: 2, then 3, Done.
      await expect(card.getByTestId("card-status")).toHaveText("Done", { timeout: 30_000 });
      await expect(card).toHaveAttribute("data-version", "3");
      await expect(card.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "100");
      expect(Math.round((await card.boundingBox())!.height)).toBe(height);
      await expect(page.locator(".result-badge").first()).toBeVisible({ timeout: 90_000 });

      // A reload draws the card where the backend left it, not as the call answered.
      await page.reload();
      await pickSession(page, "Card Probe Live");
      const again = page.getByTestId("app-data-card").filter({ hasText: "Indexing the vault" });
      await expect(again).toHaveAttribute("data-version", "3");
      await expect(again.getByTestId("card-status")).toHaveText("Done");
    } finally {
      await request.delete(`${API}/sessions/${live}`, { headers, timeout: 5_000 }).catch(() => {});
    }
  });
});

import * as fs from "node:fs";
import * as path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";
import { LampServer, libraryPage } from "./mcpServer";

// A Connector's page in a conversation (mcp-apps-host.md §7), from end to end:
// a real Agent calls a tool that comes with a page, and the page — an MCP App
// written to the standard, served by its own server — is drawn under the call
// on the pages origin, given its input and result, and asks Octopus for what
// it may: its own tools, the panel, a message as its person.

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const HEADERS = { Authorization: `Bearer ${TOKEN}` };

async function login(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
}

test.describe("A Connector's page @llm", () => {
  test.setTimeout(180_000);
  const lamp = new LampServer();
  let installation = "";
  const sessions: string[] = [];

  test.beforeAll(async ({ request }) => {
    lamp.open = true;
    lamp.octopus = E2E_SERVER;
    await lamp.start();
    const added = await request.post(`${API}/connectors/mcp`, { headers: HEADERS, data: { url: lamp.url } });
    expect(added.ok()).toBeTruthy();
    installation = ((await added.json()) as { installation: { id: string } }).installation.id;
  });

  test.afterAll(async ({ request }) => {
    for (const id of sessions) await request.delete(`${API}/sessions/${id}`, { headers: HEADERS });
    await request.delete(`${API}/connectors/${installation}`, { headers: HEADERS });
    await lamp.stop();
  });

  test("is drawn under its call, apart from Octopus, and does what it may", async ({ page, request }) => {
    const name = `Lamp page ${Date.now()}`;
    const made = await request.post(`${API}/sessions`, { headers: HEADERS, data: { name, working_dir: "/tmp" } });
    const { id: sessionId, agent_id: agentId } = (await made.json()) as { id: string; agent_id: string };
    sessions.push(sessionId);
    await request.patch(`${API}/agents/${agentId}/connectors/${installation}`, {
      headers: HEADERS,
      data: { enabled: true },
    });

    await login(page);
    const octo = page.locator(".agent-item", { hasText: "Octo" });
    await octo.click();
    await page.locator(".session-item .session-name", { hasText: name }).click();
    const tool = `mcp__lamp_house_${installation.slice(0, 6)}__pick`;
    await page
      .locator(".chat-input-bar textarea")
      .fill(`Call ${tool} with color "green", then reply with one word: done.`);
    await page.locator("button.btn-send").click();

    // Asked first, and the answer kept for the Connector.
    const view = page.locator(".plugin-view");
    await expect(view).toContainText("Show Lamp House's page here?", { timeout: 120_000 });
    await expect(view).toContainText("Lamp House · pick");
    // The call itself is named the same way, its answer on its row
    // (interaction-review.md §2.7).
    await expect(page.locator(".connector-call-name", { hasText: "Lamp House · pick" })).toBeVisible();
    await view.locator(".btn-page-always").click();

    // The outer frame is on the pages origin; the page is inside it.
    const outer = view.locator("iframe.plugin-page");
    await expect(outer).toHaveAttribute("src", /^http:\/\/127\.0\.0\.2:\d+\/\?page=/);
    const inner = view.frameLocator("iframe.plugin-page").frameLocator("iframe");
    await expect(inner.locator("#input")).toHaveText("colour: green");
    await expect(inner.locator("#result")).toHaveText("shown: green");
    // Nothing of Octopus's in reach: no cookie, and its API blocked by the policy.
    await expect(inner.locator("#reach")).toHaveText("cookies none, octopus blocked, host Octopus");
    // The height it asked for, under the inline cap.
    await expect.poll(async () => (await outer.boundingBox())?.height).toBeCloseTo(300, -1);

    // Its own tool, for its pages only: through Octopus, never by the Agent.
    await inner.locator("#call").click();
    await expect(inner.locator("#called")).toHaveText("for the page");
    expect(lamp.calls.filter((c) => c === "page_only")).toHaveLength(1);

    // A link names where it goes before it opens.
    await inner.locator("#out").click();
    await expect(view.getByRole("dialog")).toContainText("Open lamps.example in a new tab?");
    await view.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();

    // A message as its person: asked, then sent, and marked as the page's.
    await inner.locator("#send").click();
    await expect(view.getByRole("dialog")).toContainText("Send this as you?");
    await expect(view.getByRole("dialog")).toContainText("Make it blue");
    await view.getByRole("dialog").getByRole("button", { name: "Send", exact: true }).click();
    await expect(page.locator(".msg-user", { hasText: "From Lamp House's page" })).toBeVisible({ timeout: 30_000 });

    // Beside the chat, by the person's click on it; the chat says where it went.
    await inner.locator("#big").click();
    const panel = page.getByTestId("app-panel");
    await expect(panel).toContainText("Lamp House · pick");
    const shown = panel.frameLocator("iframe.plugin-page").frameLocator("iframe");
    await expect(shown.locator("#input")).toHaveText("colour: green");
    await expect(view).toContainText("Shown in the side panel.");

    // After a reload it is drawn again from what was kept, without asking.
    await page.getByRole("button", { name: "Close the panel" }).click();
    await page.reload();
    await octo.click();
    await page.locator(".session-item .session-name", { hasText: name }).click();
    // The first call's page, by its own id: the Agent may answer the page's
    // message with another call of the tool, and the list is virtual, so
    // "the first page on screen" can be a different one.
    const listed = await request.get(`${API}/sessions/${sessionId}/views`, { headers: HEADERS });
    const [first] = (await listed.json()) as { id: string }[];
    const again = page.locator(`.plugin-view[data-view="${first.id}"]`);
    // Mounted only near the screen, and the answer to the page's message may
    // have pushed it far up: scrolled to as its person would, with the wheel.
    // (A scroll by script is not a reader's gesture, so the chat would keep
    // itself at the bottom while a later page grows, and this one would never
    // come near the screen.)
    await page.locator(".msg-row").last().hover();
    await expect(async () => {
      await page.mouse.wheel(0, -400);
      await expect(again).toBeInViewport({ ratio: 0.5, timeout: 500 });
    }).toPass({ timeout: 30_000 });
    await expect(
      again.frameLocator("iframe.plugin-page").frameLocator("iframe").locator("#result")
    ).toHaveText("shown: green", { timeout: 30_000 });
  });
});

// An Application's page (plugins.md §3): the second provider. A fixture app —
// a fork of the bundled Artifacts app, so ready at once with no build turn —
// declares `pick`, whose view is a page of its own built on the MCP Apps
// library, and `mark`, which only its page calls. A real Agent runs `octox
// apps call`; the page is drawn under that shell call, at once (it is its
// person's own app), given the call's result, and reaches its own tool.
const PICK_APP = `Pick Probe ${Date.now()}`;
const PICK_SERVE = String.raw`
import json, os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class H(BaseHTTPRequestHandler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
        if self.headers.get("x-octopus-app-token") != os.environ["OCTOPUS_APP_TOKEN"]:
            self.send_response(403); self.end_headers(); return
        if req["tool"] == "pick":
            body = {"text": "Three notes to pick from.", "structuredContent": {"notes": ["Roadmap", "Ideas", "Inbox"]}}
        else:
            body = {"text": "marked " + str(req["arguments"].get("n"))}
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
const PICK_PAGE = libraryPage(
  `<p id=notes>waiting</p><button id=mark>Mark the first</button> <p id=marked></p>`,
  `const app = new App({ name: "pick", version: "1" }, {}, { autoResize: false });
app.ontoolresult = (r) => { notes.textContent = "notes: " + r.structuredContent.notes.join(", "); };
await app.connect(new PostMessageTransport(window.parent, window.parent));
await app.sendSizeChanged({ width: 300, height: 200 });
mark.onclick = async () => {
  try { const r = await app.callServerTool({ name: "mark", arguments: { n: 1 } }); marked.textContent = r.content[0].text; }
  catch (e) { marked.textContent = "refused: " + e.message; }
};`
);

test.describe("An Application's page @llm", () => {
  test.setTimeout(180_000);
  let appId = "";
  let sessionId = "";

  test.beforeAll(async ({ request }) => {
    const agents = (await (await request.get(`${API}/agents`, { headers: HEADERS })).json()) as { id: string }[];
    const apps = (await (await request.get(`${API}/applications`, { headers: HEADERS })).json()) as {
      id: string;
      bundled: string | null;
    }[];
    const artifacts = apps.find((a) => a.bundled === "artifacts");
    expect(artifacts, "the bundled Artifacts app").toBeTruthy();
    const forked = await request.post(`${API}/applications/${artifacts!.id}/fork`, {
      headers: HEADERS,
      data: { name: PICK_APP, agent_id: agents[0].id },
    });
    expect(forked.ok(), await forked.text()).toBeTruthy();
    const row = (await forked.json()) as { id: string; app_dir: string };
    appId = row.id;
    const tool = (name: string, description: string, view?: object) => ({
      name,
      description,
      endpoint: "api/tools",
      input_schema: { type: "object", properties: { n: { type: "integer" } } },
      ...(view ? { view } : {}),
    });
    fs.writeFileSync(
      path.join(row.app_dir, "octopus.json"),
      JSON.stringify({
        tools: [
          tool("pick", "Let the person pick notes on a page.", { page: "plugins/pick.html" }),
          tool("mark", "Mark a note; for the page."),
        ],
      })
    );
    fs.mkdirSync(path.join(row.app_dir, "plugins"), { recursive: true });
    fs.writeFileSync(path.join(row.app_dir, "plugins", "pick.html"), PICK_PAGE);
    fs.mkdirSync(`${row.app_dir}.runtime`, { recursive: true });
    fs.writeFileSync(path.join(`${row.app_dir}.runtime`, "serve.py"), PICK_SERVE);
    const start = path.join(row.app_dir, "start.sh");
    fs.writeFileSync(start, '#!/usr/bin/env bash\nexec python3 "$APP_RUNTIME_DIR/serve.py"\n');
    fs.chmodSync(start, 0o755);
  });

  test.afterAll(async ({ request }) => {
    if (sessionId) await request.delete(`${API}/sessions/${sessionId}`, { headers: HEADERS });
    if (appId) await request.post(`${API}/applications/${appId}/archive`, { headers: HEADERS });
  });

  test("is drawn under its octox call, at once, and reaches its own app's tool", async ({ page, request }) => {
    const name = `Pick page ${Date.now()}`;
    const made = await request.post(`${API}/sessions`, { headers: HEADERS, data: { name, working_dir: "/tmp" } });
    sessionId = ((await made.json()) as { id: string }).id;

    await login(page);
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await page.locator(".session-item .session-name", { hasText: name }).click();
    await page
      .locator(".chat-input-bar textarea")
      .fill(`Run this in your shell right now, exactly: octox apps call '${PICK_APP}' pick --json '{}'\nThen reply with just the word OK.`);
    await page.locator("button.btn-send").click();

    const view = page.locator(".plugin-view").first();
    await expect(view).toBeVisible({ timeout: 120_000 });
    // Its person's own app: drawn at once, from the app, never asked about.
    await expect(view).toContainText(`${PICK_APP} · pick`);
    await expect(view).not.toContainText("page here?");
    const inner = view.frameLocator("iframe.plugin-page").frameLocator("iframe");
    await expect(inner.locator("#notes")).toHaveText("notes: Roadmap, Ideas, Inbox", { timeout: 30_000 });
    await inner.locator("#mark").click();
    await expect(inner.locator("#marked")).toHaveText("marked 1");
    // Under the shell call that brought it: the call's own answer names it.
    const views = (await (await request.get(`${API}/sessions/${sessionId}/views`, { headers: HEADERS })).json()) as {
      id: string;
      source: string;
    }[];
    expect(views).toHaveLength(1);
    expect(views[0].source).toBe(`application:${appId}`);
    await expect(page.locator(`.plugin-view[data-view="${views[0].id}"]`)).toBeVisible();
  });
});

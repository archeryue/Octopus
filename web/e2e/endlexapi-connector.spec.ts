import { createServer, type IncomingMessage, type Server } from "node:http";
import type { AddressInfo } from "node:net";

import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";

// The EndlexAPI connector (docs/plans/endlexapi-connector.md) against a fake
// console this spec serves on loopback: a connector with typed credentials is
// connected and re-keyed in the browser, and — with a real model — an agent
// deploys, asks to switch, and switches only after the user clicks Confirm.
// Nothing reaches the real api.endlex.ai.

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const HEADERS = { Authorization: `Bearer ${TOKEN}` };
const CLIENT_ID = "e2e-client.access";
const CLIENT_SECRET = "e2e-secret";

type Seen = { method: string; path: string };

class FakeConsole {
  seen: Seen[] = [];
  private server: Server | null = null;
  port = 0;

  async start(): Promise<void> {
    this.server = createServer((req, res) => this.handle(req, res));
    await new Promise<void>((resolve) => this.server!.listen(0, "127.0.0.1", resolve));
    this.port = (this.server!.address() as AddressInfo).port;
  }

  async stop(): Promise<void> {
    await new Promise<void>((resolve) => this.server?.close(() => resolve()));
  }

  get url(): string {
    return `http://127.0.0.1:${this.port}`;
  }

  private handle(req: IncomingMessage, res: import("node:http").ServerResponse) {
    const path = (req.url ?? "/").split("?")[0];
    this.seen.push({ method: req.method ?? "GET", path });
    const json = (code: number, body: unknown) => {
      res.writeHead(code, { "Content-Type": "application/json" });
      res.end(JSON.stringify(body));
    };
    if (
      req.headers["cf-access-client-id"] !== CLIENT_ID ||
      req.headers["cf-access-client-secret"] !== CLIENT_SECRET
    ) {
      res.writeHead(403);
      res.end("forbidden: no Cloudflare Access token");
      return;
    }
    if (req.method === "GET" && path === "/apps") {
      return json(200, { apps: [{ name: "octopus", mode: "exclusive", busy: false }] });
    }
    if (req.method === "POST") {
      const op = path.split("/").pop();
      return json(202, { run_id: `20261206T000000.000-${op}`, app: "octopus", op });
    }
    if (path.endsWith("/logs")) {
      res.writeHead(200, { "Content-Type": "text/plain" });
      // A finished deploy: the candidate passed, which is what the agent is
      // told to check before it asks to switch.
      res.end(
        "== deploy octopus\npreflight on a snapshot: ok\n" +
          "== done: the candidate passed; switch puts it live\n"
      );
      return;
    }
    return json(404, { error: "no such route" });
  }
}

async function login(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
}

async function removeEndlexapiInstallations(request: APIRequestContext) {
  const r = await request.get(`${API}/connectors`, { headers: HEADERS });
  if (!r.ok()) return;
  for (const inst of (await r.json()) as { id: string; kind: string }[]) {
    if (inst.kind === "endlexapi") {
      await request.delete(`${API}/connectors/${inst.id}`, { headers: HEADERS });
    }
  }
}

let console_: FakeConsole;
const createdSessions: string[] = [];

test.beforeEach(async () => {
  console_ = new FakeConsole();
  await console_.start();
});

test.afterEach(async ({ request }) => {
  for (const id of createdSessions.splice(0)) {
    await request.delete(`${API}/sessions/${id}`, { headers: HEADERS }).catch(() => {});
  }
  await removeEndlexapiInstallations(request);
  await console_.stop();
});

test.describe("EndlexAPI connector", () => {
  test("connects with a service token, then re-keys it", async ({ page }) => {
    await login(page);
    await page.locator(".btn-manage-connectors").click();
    await page.locator(".btn-connector-add").click();
    await page
      .locator(".connector-catalog-item", { hasText: "EndlexAPI" })
      .locator(".btn-connector-connect")
      .click();

    // A form, not a sign-in popup; the secret is a password field.
    await expect(page.locator("#cf-client_secret")).toHaveAttribute("type", "password");
    await page.locator("#cf-base_url").fill(console_.url);
    await page.locator("#cf-client_id").fill(CLIENT_ID);
    await page.locator("#cf-client_secret").fill("wrong");
    await page.locator(".btn-connector-save-fields").click();
    await expect(page.locator(".connector-fields-error")).toContainText("did not admit");

    await page.locator("#cf-client_secret").fill(CLIENT_SECRET);
    await page.locator(".btn-connector-save-fields").click();
    // Its own card: another spec's custom Connector on 127.0.0.1 may be up at once.
    const card = page.locator(".connector-item", { hasText: "127.0.0.1" }).filter({ hasText: "endlexapi" });
    await expect(card).toBeVisible();
    await expect(card).toContainText("connected");
    expect(console_.seen).toContainEqual({ method: "GET", path: "/apps" });

    // Re-key: the stored client id comes back, the secret never does; empty
    // keeps the stored one.
    await card.hover();
    await card.locator(".btn-connector-credentials").click();
    await expect(page.locator("#cf-client_id")).toHaveValue(CLIENT_ID);
    await expect(page.locator("#cf-client_secret")).toHaveValue("");
    await page.locator(".btn-connector-save-fields").click();
    await expect(page.locator(".connector-fields-form")).toHaveCount(0);
    await expect(card).toContainText("connected");
  });
});

test.describe("EndlexAPI connector in a turn @llm", () => {
  test.setTimeout(180_000);

  test("an agent deploys, and switches only after the user confirms", async ({
    page,
    request,
  }) => {
    const installed = await request.post(`${API}/connectors/install`, {
      headers: HEADERS,
      data: {
        kind: "endlexapi",
        fields: { base_url: console_.url, client_id: CLIENT_ID, client_secret: CLIENT_SECRET },
      },
    });
    expect(installed.status()).toBe(201);
    const inst = (await installed.json()) as { id: string };

    const name = `Release Session ${Date.now()}`;
    const session = await request.post(`${API}/sessions`, {
      headers: HEADERS,
      data: { name, working_dir: "/tmp" },
    });
    expect(session.ok()).toBeTruthy();
    const { id: sessionId, agent_id: agentId } = (await session.json()) as {
      id: string;
      agent_id: string;
    };
    createdSessions.push(sessionId);
    const enabled = await request.patch(`${API}/agents/${agentId}/connectors/${inst.id}`, {
      headers: HEADERS,
      data: { enabled: true },
    });
    expect(enabled.ok()).toBeTruthy();

    await login(page);
    // The sidebar starts folded: open the agent's rail, as a user would.
    const octo = page.locator(".agent-item", { hasText: "Octo" });
    await octo.click();
    await expect(octo.locator(".agent-fold.rotate-90")).toBeVisible();
    await page
      .locator(".session-item .session-name", { hasText: name })
      .click();

    const tool = `mcp__endlexapi_${inst.id.slice(0, 6)}`;
    await page
      .locator(".chat-input-bar textarea")
      .fill(
        `Call ${tool}__deploy with app "octopus". Then call ${tool}__switch with app ` +
          `"octopus". Do not write any text before the tool calls.`
      );
    await page.locator("button.btn-send").click();

    // The host asks, in its own words.
    const form = page.locator(".msg-question:not(.msg-question-done)");
    await expect(form).toBeVisible({ timeout: 90_000 });
    await expect(form).toContainText("Switch octopus to its verified candidate on 127.0.0.1?");
    expect(console_.seen).toContainEqual({ method: "POST", path: "/apps/octopus/deploy" });
    expect(console_.seen).not.toContainEqual({ method: "POST", path: "/apps/octopus/switch" });

    await form.locator(".question-option", { hasText: "Confirm" }).locator("input").check();
    await form.locator(".btn-approve").click();

    await expect
      .poll(() => console_.seen, { timeout: 60_000 })
      .toContainEqual({ method: "POST", path: "/apps/octopus/switch" });
    await expect(page.locator(".result-badge").first()).toBeVisible({ timeout: 90_000 });
  });
});

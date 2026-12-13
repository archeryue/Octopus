import { expect, test, type APIRequestContext, type Page, type WebSocketRoute } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";

// A message sent on a weak network (docs/plans/interaction-review.md §1.1):
// what the person typed is never lost. The connection is put between the page
// and Octopus with `routeWebSocket`, so a frame can be lost, an answer can be
// lost, or the connection can be down.
//
// The fast half never lets a message reach Octopus (a message that arrives
// starts a real turn); the @llm half does, and an Agent answers it.

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const HEADERS = { Authorization: `Bearer ${TOKEN}` };
const LONG = Array.from({ length: 12 }, (_, i) => `Line ${i + 1} of a long message typed on a train.`).join("\n");

async function newSession(request: APIRequestContext, name: string): Promise<string> {
  const made = await request.post(`${API}/sessions`, { headers: HEADERS, data: { name, working_dir: "/tmp" } });
  expect(made.ok(), await made.text()).toBeTruthy();
  return ((await made.json()) as { id: string }).id;
}

async function openSession(page: Page, id: string) {
  await page.goto(`/?session=${id}`);
  const password = page.locator('input[type="password"]');
  if (await password.isVisible().catch(() => false)) {
    await password.fill(TOKEN);
    await page.locator("button.btn-login").click();
  }
  await expect(page.locator(".chat-input-bar textarea")).toBeVisible();
}

/** The page's frames, as sent; the ones `drop` says are lost never arrive. */
async function between(page: Page, drop: (frame: Record<string, unknown>) => boolean) {
  const sent: Record<string, unknown>[] = [];
  await page.routeWebSocket(/\/ws(\?|$)/, (ws: WebSocketRoute) => {
    const server = ws.connectToServer();
    ws.onMessage((m) => {
      const frame = JSON.parse(String(m)) as Record<string, unknown>;
      sent.push(frame);
      if (!drop(frame)) server.send(m);
    });
  });
  return sent;
}

test.describe("A message on a weak network", () => {
  const sessions: string[] = [];
  test.afterAll(async ({ request }) => {
    for (const id of sessions) await request.delete(`${API}/sessions/${id}`, { headers: HEADERS });
  });

  test("lost on the way, it keeps every word; after a reload it says so; Edit puts it back", async ({ page, request }) => {
    const id = await newSession(request, `Weak ${Date.now()}`);
    sessions.push(id);
    const sent = await between(page, (f) => f.type === "send_message");
    await openSession(page, id);
    await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });

    const box = page.locator(".chat-input-bar textarea");
    await box.fill(LONG);
    await page.locator("button.btn-send").click();
    await expect(box).toHaveValue("");
    const item = page.getByTestId("outbox-item");
    await expect(item).toContainText("Line 12 of a long message");
    await expect(item).toHaveAttribute("data-state", "sending");

    // No answer in ten seconds: failed, every word still there.
    await expect(item).toHaveAttribute("data-state", "failed", { timeout: 15_000 });
    await expect(item.getByRole("alert")).toContainText("Not sent — Octopus didn't answer.");
    await expect(item).toContainText("Line 1 of a long message");

    // A reload: Octopus is asked, never had it, and it says Not sent.
    await openSession(page, id);
    await expect(item).toHaveAttribute("data-state", "failed", { timeout: 15_000 });
    await expect(item.getByRole("alert")).toContainText("Not sent.");

    // Edit: back in the box, and kept there across another reload.
    await item.getByRole("button", { name: "Edit" }).click();
    await expect(page.getByTestId("outbox-item")).toHaveCount(0);
    await expect(box).toHaveValue(LONG);
    await openSession(page, id);
    await expect(box).toHaveValue(LONG);
    await expect(page.getByTestId("outbox-item")).toHaveCount(0);

    // Nothing ever reached Octopus.
    const transcript = (await (await request.get(`${API}/sessions/${id}`, { headers: HEADERS })).json()) as {
      messages: { role: string }[];
    };
    expect(transcript.messages.filter((m) => m.role === "user")).toEqual([]);
    expect(sent.filter((f) => f.type === "send_message").length).toBeGreaterThanOrEqual(1);
  });

  test("with no connection, it waits and says so", async ({ page, request }) => {
    const id = await newSession(request, `Offline ${Date.now()}`);
    sessions.push(id);
    await page.routeWebSocket(/\/ws(\?|$)/, (ws) => ws.close());
    await openSession(page, id);
    await expect(page.locator(".conn-status.off")).toBeVisible();
    await expect(page.locator(".composer-offline")).toContainText("Offline");

    await page.locator(".chat-input-bar textarea").fill("sent from a tunnel");
    await page.locator("button.btn-send").click();
    const item = page.getByTestId("outbox-item");
    await expect(item).toContainText("sent from a tunnel");
    await expect(item).toHaveAttribute("data-state", "waiting");
    await expect(item.getByRole("status")).toContainText("as soon as you're back online");
    // Waiting is not failing, however long it is.
    await page.waitForTimeout(11_000);
    await expect(item).toHaveAttribute("data-state", "waiting");
  });

  test("a draft is the conversation's own, and survives a reload", async ({ page, request }) => {
    const a = await newSession(request, `Draft A ${Date.now()}`);
    const b = await newSession(request, `Draft B ${Date.now()}`);
    sessions.push(a, b);
    await openSession(page, a);
    const box = page.locator(".chat-input-bar textarea");
    await box.fill("half a thought for A");
    await openSession(page, b);
    await expect(box).toHaveValue("");
    await box.fill("for B");
    await openSession(page, a);
    await expect(box).toHaveValue("half a thought for A");
  });
});

test.describe("A message on a weak network @llm", () => {
  test.setTimeout(240_000);

  test("sent offline, it goes when the connection is back; an answer lost and Retry shows it once", async ({
    page,
    request,
  }) => {
    const id = await newSession(request, `Weak LLM ${Date.now()}`);
    try {
      let down = true;
      // The id whose answers are lost on the way back, once known.
      let losing: string | null = null;
      let loseNext = false;
      await page.routeWebSocket(/\/ws(\?|$)/, (ws) => {
        if (down) {
          ws.close();
          return;
        }
        const server = ws.connectToServer();
        ws.onMessage((m) => {
          const frame = JSON.parse(String(m)) as Record<string, unknown>;
          if (loseNext && frame.type === "send_message") {
            losing = frame.client_id as string;
            loseNext = false;
          }
          server.send(m);
        });
        server.onMessage((m) => {
          const frame = JSON.parse(String(m)) as Record<string, unknown>;
          if (losing && frame.client_id === losing) return;
          ws.send(m);
        });
      });
      await openSession(page, id);
      await expect(page.locator(".conn-status.off")).toBeVisible();
      const box = page.locator(".chat-input-bar textarea");
      await box.fill("Reply with just the word PEAR.");
      await page.locator("button.btn-send").click();
      await expect(page.getByTestId("outbox-item")).toHaveAttribute("data-state", "waiting");

      // Back online: the browser reconnects by itself and sends it.
      down = false;
      await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
      await expect(page.locator(".msg-user", { hasText: "Reply with just the word PEAR." })).toHaveCount(1, { timeout: 30_000 });
      await expect(page.getByTestId("outbox-item")).toHaveCount(0);
      await expect(page.locator(".msg-assistant", { hasText: "PEAR" }).first()).toBeVisible({ timeout: 150_000 });
      await expect(page.locator('.msg-loading, [data-testid="streaming-text"]')).toHaveCount(0, { timeout: 120_000 });

      // Octopus takes the next one, but everything it says about it is lost:
      // the message fails; Retry finds Octopus already had it, and it is shown
      // once, read back from the transcript.
      loseNext = true;
      await box.fill("Reply with just the word PLUM.");
      await page.locator("button.btn-send").click();
      const item = page.getByTestId("outbox-item");
      await expect(item).toHaveAttribute("data-state", "failed", { timeout: 15_000 });
      losing = null;
      await item.getByRole("button", { name: "Retry" }).click();
      await expect(item).toHaveCount(0, { timeout: 15_000 });
      await expect(page.locator(".msg-user", { hasText: "Reply with just the word PLUM." })).toHaveCount(1, { timeout: 15_000 });
      await expect(page.locator(".msg-assistant", { hasText: "PLUM" }).first()).toBeVisible({ timeout: 150_000 });

      const transcript = (await (await request.get(`${API}/sessions/${id}`, { headers: HEADERS })).json()) as {
        messages: { role: string; content: unknown }[];
      };
      const typed = transcript.messages.filter((m) => m.role === "user" && typeof m.content === "string");
      expect(typed.map((m) => m.content)).toEqual(["Reply with just the word PEAR.", "Reply with just the word PLUM."]);
    } finally {
      await request.delete(`${API}/sessions/${id}`, { headers: HEADERS });
    }
  });
});

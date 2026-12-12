import { expect, test, type Page } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";
import { LampServer } from "./mcpServer";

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
    await expect(view).toContainText("Shown beside the chat.");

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

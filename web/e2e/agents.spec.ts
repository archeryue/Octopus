import { test, expect, type Locator, type Page } from "@playwright/test";
import { agentMenu } from "./agentMenu";
import { E2E_SERVER } from "../playwright.config";

const TOKEN = "changeme";
const AGENTS_API = `${E2E_SERVER}/api/agents`;
const SESSIONS_API = `${E2E_SERVER}/api/sessions`;

// Agent names this spec creates — cleaned up in afterAll so reruns against
// the same in-memory server don't accumulate (and unique-name create works).
const OWNED_AGENTS = new Set([
  "E2E Researcher",
  "E2E Persisted",
  "E2E Rail",
  "E2E Codex Agent",
]);
const OWNED_SESSIONS = new Set(["Agent Thread"]);

async function login(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
}

/** Open an agent's settings from its row's three-dots menu (skills.md §7;
 *  the account menu's "Agent settings" is gone, interaction-review.md §2.11). */
async function openAgentSettings(page: Page, row: Locator) {
  await agentMenu(page, row, "config");
  await expect(page.locator(".agent-settings")).toBeVisible();
}

/** Save the agent form and wait for the save itself to finish.
 *
 * Not for the agent's row: the sidebar learns of a new agent by broadcast,
 * which can arrive before the save's own answer — and until that answer the
 * new agent is not the active one, so "Agent settings" would rightly open the
 * agent that still is. A finished save closes the form; that is the signal. */
async function saveAgent(page: Page) {
  await page.locator(".btn-agent-save").click();
  await expect(page.locator(".agent-settings")).toBeHidden();
}

test.afterAll(async ({ request }) => {
  const headers = { Authorization: `Bearer ${TOKEN}` };
  // Delete owned sessions first.
  const sRes = await request.get(SESSIONS_API, { headers });
  if (sRes.ok()) {
    for (const s of (await sRes.json()) as { id: string; name: string }[]) {
      if (OWNED_SESSIONS.has(s.name)) {
        await request.delete(`${SESSIONS_API}/${s.id}`, { headers }).catch(() => {});
      }
    }
  }
  // Archive owned agents (archive works whether or not they have sessions).
  const aRes = await request.get(AGENTS_API, { headers });
  if (aRes.ok()) {
    for (const a of (await aRes.json()) as { id: string; name: string }[]) {
      if (OWNED_AGENTS.has(a.name)) {
        await request
          .post(`${AGENTS_API}/${a.id}/archive`, { headers })
          .catch(() => {});
      }
    }
  }
});

test.describe("Agents", () => {
  test.beforeEach(async ({ page }) => {
    await login(page);
  });

  test("the Default Agent is present", async ({ page }) => {
    await expect(
      page.locator(".agent-item .agent-name", { hasText: "Octo" })
    ).toBeVisible();
  });

  test("creates an agent and a session under it", async ({ page }) => {
    await page.locator(".btn-agent-add").click();
    await page.locator("#agent-name").fill("E2E Researcher");
    await page.locator("#agent-prompt").fill("You research diligently.");
    await saveAgent(page);

    // The new agent appears and becomes active.
    const agentRow = page.locator(".agent-item", { hasText: "E2E Researcher" });
    await expect(agentRow).toBeVisible();
    await agentRow.click();

    // Create a session under this agent, from its row's menu.
    await agentMenu(page, agentRow, "new-chat");
    await page
      .locator('.session-create input[placeholder="Session name"]')
      .fill("Agent Thread");
    await page.locator("button.btn-create").click();

    await expect(
      page.locator(".session-item .session-name", { hasText: "Agent Thread" })
    ).toBeVisible();
    // Chat header shows both the agent and the session.
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Agent Thread");
    // The header breadcrumb carries the agent, then the session.
    await expect(page.locator(".chat-header")).toContainText("E2E Researcher");
  });

  test("edits an agent's system prompt and it persists", async ({ page }) => {
    // Create the agent.
    await page.locator(".btn-agent-add").click();
    await page.locator("#agent-name").fill("E2E Persisted");
    await page.locator("#agent-prompt").fill("first prompt");
    await saveAgent(page);

    const agentRow = page.locator(".agent-item", { hasText: "E2E Persisted" });
    await expect(agentRow).toBeVisible();

    // Make it the active agent, then edit via the account menu (no gear).
    await agentRow.click();

    await openAgentSettings(page, agentRow);
    await expect(page.locator("#agent-prompt")).toHaveValue("first prompt");
    await page.locator("#agent-prompt").fill("second prompt — edited");
    await saveAgent(page);

    // Reopen again — the edit persisted (proves PATCH + store upsert).
    await openAgentSettings(page, agentRow);
    await expect(page.locator("#agent-prompt")).toHaveValue(
      "second prompt — edited"
    );
  });

  test("the account menu edits whichever agent the sidebar has selected", async ({
    page,
  }) => {
    // Create an agent so there are at least two to switch between.
    await page.locator(".btn-agent-add").click();
    await page.locator("#agent-name").fill("E2E Rail");
    await page.locator("#agent-prompt").fill("rail prompt");
    await saveAgent(page);
    await expect(
      page.locator(".agent-item", { hasText: "E2E Rail" })
    ).toBeVisible();

    // The form opens on the agent whose menu it was — the one we just created.
    await openAgentSettings(page, page.locator(".agent-item", { hasText: "E2E Rail" }));
    await expect(page.locator("#agent-name")).toHaveValue("E2E Rail");
    // An ordinary agent can be archived from here.
    await expect(page.locator(".btn-agent-archive")).toBeVisible();

    // Selecting Octo in the sidebar and reopening reseeds the form, and the
    // protected agent offers no Archive.
    await page.locator(".btn-agent-cancel").click();
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await openAgentSettings(page, page.locator(".agent-item", { hasText: "Octo" }));
    await expect(page.locator("#agent-name")).toHaveValue("Octo");
    await expect(page.locator(".btn-agent-archive")).toHaveCount(0);

    // The sidebar "+" always opens a blank draft, whatever is selected.
    await page.locator(".btn-agent-add").click();
    await expect(page.locator("#agent-name")).toHaveValue("");
  });

  test("sets an agent's default harness to Codex and it persists", async ({
    page,
  }) => {
    // The codex CLI is on PATH in the test env, so /api/backends reports it
    // and the Harness selector appears.
    await page.locator(".btn-agent-add").click();
    await page.locator("#agent-name").fill("E2E Codex Agent");
    await expect(page.locator(".agent-backend-select")).toBeVisible();
    await page.locator(".btn-agent-backend-codex").click();
    await expect(page.locator(".btn-agent-backend-codex")).toHaveAttribute(
      "aria-checked",
      "true"
    );
    await saveAgent(page);

    const row = page.locator(".agent-item", { hasText: "E2E Codex Agent" });
    await expect(row).toBeVisible();
    await row.click();

    // Reopen settings — the Codex default persisted.
    await openAgentSettings(page, row);
    await expect(page.locator("#agent-name")).toHaveValue("E2E Codex Agent");
    await expect(page.locator(".btn-agent-backend-codex")).toHaveAttribute(
      "aria-checked",
      "true"
    );
  });

  test("the Default Agent cannot be archived from settings", async ({ page }) => {
    const def = page.locator(".agent-item", { hasText: "Octo" });
    // Select Octo, then open its settings from the account menu.
    await def.click();
    await openAgentSettings(page, def);
    await expect(page.locator(".agent-settings #agent-name")).toHaveValue("Octo");
    // is_system agents expose no "Archive agent" button.
    await expect(page.locator(".btn-agent-archive")).toHaveCount(0);
  });
});

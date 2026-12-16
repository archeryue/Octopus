import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { agentMenu } from "./agentMenu";
import { E2E_SERVER } from "../playwright.config";

// Skills (docs/plans/skills.md) as a person meets them: each skill is an
// Agent's own, set in that Agent's config (Archer, 2026-12-13) — reached from
// the Agent's row menu, written there, opened as a page of the Agent's config,
// changed, compared, put back, switched off and archived; nothing under Manage.
// @llm: a real Agent keeps a skill with `octox skills write`, the conversation
// shows it as a card, and Undo puts it away.

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const HEADERS = { Authorization: `Bearer ${TOKEN}` };
const NAME = `e2e-word-${Date.now()}`;
const AGENT = `Skill Probe ${Date.now()}`;

async function login(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
}

type Listed = { skills: { id: string; name: string; enabled: boolean; origin: string }[]; archived: { name: string }[] };

async function skillsOf(request: APIRequestContext, agentId: string): Promise<Listed> {
  return (await (await request.get(`${API}/agents/${agentId}/skills`, { headers: HEADERS })).json()) as Listed;
}

test.describe("Skills", () => {
  let agentId = "";

  test.beforeAll(async ({ request }) => {
    const made = await request.post(`${API}/agents`, { headers: HEADERS, data: { name: AGENT } });
    expect(made.ok(), await made.text()).toBeTruthy();
    agentId = ((await made.json()) as { id: string }).id;
  });

  test.afterAll(async ({ request }) => {
    if (agentId) await request.post(`${API}/agents/${agentId}/archive`, { headers: HEADERS });
  });

  test("an Agent's skills, in its config: write, open, change, compare, restore, switch off, archive", async ({
    page,
    request,
  }) => {
    await login(page);
    // Nothing under Manage: skills are not the account's.
    await expect(page.locator(".btn-manage-skills")).toHaveCount(0);
    await agentMenu(page, page.locator(".agent-item", { hasText: AGENT }), "config");
    // Its skills are a tab of its config.
    await page.locator(".agent-form-tab-skills").click();
    const section = page.getByTestId("agent-skills");
    await section.locator(".btn-skill-new").click();
    const md = page.locator("#skill-md");
    await md.fill(`---\nname: ${NAME}\ndescription: When asked for the word.\n---\n\nThe word is TANGERINE-42.\n`);
    await page.locator(".btn-skill-save").click();

    // Its page, in the Agent's config: what it says, rendered; the Agent in the
    // breadcrumb.
    await expect(page.getByTestId("skill-md")).toContainText("The word is TANGERINE-42.");
    await expect(page.getByTestId("skill-md")).not.toContainText("description:");
    await expect(page.locator(".skill-page .page-header")).toContainText(AGENT);
    expect((await skillsOf(request, agentId)).skills).toEqual([
      expect.objectContaining({ name: NAME, enabled: true, origin: "person" }),
    ]);

    // Changed: version 2, and the change read as a diff against version 1.
    await page.locator(".btn-skill-edit").click();
    await md.fill(`---\nname: ${NAME}\ndescription: When asked for the word.\n---\n\nThe word is PLUM-7.\n`);
    await page.locator(".btn-skill-save").click();
    await expect(page.getByTestId("skill-md")).toContainText("PLUM-7");
    const history = page.getByTestId("skill-history");
    await history.getByText("Compare").click();
    const diff = page.getByTestId("skill-diff");
    await expect(diff.locator('[data-kind="gone"]')).toContainText("TANGERINE-42");
    await expect(diff.locator('[data-kind="added"]')).toContainText("PLUM-7");
    await diff.getByText("Close").click();

    // Version 1 put back, kept as version 3.
    await history.getByText("Restore").first().click();
    await expect(page.getByTestId("skill-md")).toContainText("TANGERINE-42");
    await expect(history).toContainText("restored from v1");

    // Switched off for its engine, from its page: kept, off.
    await page.getByLabel(`${NAME} on`).uncheck();
    await expect.poll(async () => (await skillsOf(request, agentId)).skills[0]?.enabled).toBe(false);

    // Back to the Agent's config by its breadcrumb: the skill listed, off.
    await page.locator(".crumb-agent-back").click();
    await expect(section.locator(`.skill-row[data-skill="${NAME}"]`)).toBeVisible();
    await expect(section.getByLabel(`${NAME} on`)).not.toBeChecked();
    // On again from the list.
    await section.getByLabel(`${NAME} on`).check();
    await expect.poll(async () => (await skillsOf(request, agentId)).skills[0]?.enabled).toBe(true);

    // Archived from its page: gone from the list, there under Archived.
    await section.locator(`.skill-row[data-skill="${NAME}"] .btn-skill-open`).click();
    await page.locator(".btn-skill-archive").click();
    await page.locator(".crumb-agent-back").click();
    await expect(section.locator(`.skill-row[data-skill="${NAME}"]`)).toHaveCount(0);
    await section.locator(".btn-skills-archived").click();
    await expect(page.getByTestId("skills-archived").locator(`[data-skill="${NAME}"]`)).toBeVisible();
  });

  test("a skill is one Agent's: another Agent's config does not list it", async ({ page, request }) => {
    const md = `---\nname: ${NAME}-own\ndescription: Only the probe's.\n---\n\nHi.\n`;
    const made = await request.post(`${API}/agents/${agentId}/skills`, { headers: HEADERS, data: { files: { "SKILL.md": md } } });
    expect(made.status()).toBe(201);
    await login(page);
    await agentMenu(page, page.locator(".agent-item", { hasText: AGENT }), "config");
    await page.locator(".agent-form-tab-skills").click();
    await expect(page.getByTestId("agent-skills").locator(`[data-skill="${NAME}-own"]`)).toBeVisible();
    await agentMenu(page, page.locator(".agent-item", { hasText: "Octo" }), "config");
    await expect(page.locator("#agent-name")).toHaveValue("Octo");
    await page.locator(".agent-form-tab-skills").click();
    await expect(page.getByTestId("agent-skills").locator(`[data-skill="${NAME}-own"]`)).toHaveCount(0);
  });
});

// The skills Octopus gives every Agent (docs/plans/platform-skills.md): a new
// Agent has the browser from the start, on; its person switches it off for that
// Agent alone, reads it, and makes it the Agent's own to change.
test.describe("Built-in skills", () => {
  const BUILTIN_AGENT = `Builtin Probe ${Date.now()}`;
  let agentId = "";

  test.beforeAll(async ({ request }) => {
    const made = await request.post(`${API}/agents`, { headers: HEADERS, data: { name: BUILTIN_AGENT } });
    expect(made.ok(), await made.text()).toBeTruthy();
    agentId = ((await made.json()) as { id: string }).id;
  });

  test.afterAll(async ({ request }) => {
    if (agentId) await request.post(`${API}/agents/${agentId}/archive`, { headers: HEADERS });
  });

  test("a new Agent has the browser, on; switched off for it alone; read; made its own", async ({ page, request }) => {
    type Builtins = { builtin: { name: string; enabled: boolean; replaced_by: string | null }[] };
    const builtins = async (id: string) =>
      ((await (await request.get(`${API}/agents/${id}/skills`, { headers: HEADERS })).json()) as Builtins).builtin;
    await login(page);
    await agentMenu(page, page.locator(".agent-item", { hasText: BUILTIN_AGENT }), "config");
    await page.locator(".agent-form-tab-skills").click();
    const section = page.getByTestId("builtin-skills");
    await expect(section).toContainText("Built in");
    const box = section.getByLabel("browser on");
    await expect(box).toBeChecked();

    // Off for this Agent; Octo keeps it.
    await box.click();
    await expect(box).not.toBeChecked();
    await expect.poll(async () => (await builtins(agentId)).find((b) => b.name === "browser")?.enabled).toBe(false);
    const agents = (await (await request.get(`${API}/agents`, { headers: HEADERS })).json()) as { id: string; name: string }[];
    const octo = agents.find((a) => a.name === "Octo")!;
    expect((await builtins(octo.id)).find((b) => b.name === "browser")?.enabled).toBe(true);
    await box.click();
    await expect(box).toBeChecked();

    // Read, never edited here; made the Agent's own, which opens as its page.
    await section.locator(".btn-builtin-open").click();
    const dialog = page.getByTestId("builtin-skill");
    await expect(dialog.getByTestId("builtin-skill-md")).toContainText("Playwright");
    await expect(dialog).toContainText("scripts/shot.mjs");
    await dialog.locator(".btn-builtin-copy").click();
    await expect(page.locator(".skill-page")).toContainText("copied from Octopus's built-in browser");
    expect((await builtins(agentId)).find((b) => b.name === "browser")?.replaced_by).not.toBeNull();
  });
});

test.describe("Skills @llm", () => {
  test.setTimeout(180_000);

  test("a real Agent keeps a skill of its own; the card says so, and Undo puts it away", async ({ page, request }) => {
    const name = `e2e-word-agent-${Date.now()}`;
    const made = await request.post(`${API}/sessions`, { headers: HEADERS, data: { name: `Skill keeper ${Date.now()}`, working_dir: "/tmp" } });
    const session = (await made.json()) as { id: string; name: string; agent_id: string };
    try {
      await login(page);
      await page.locator(".agent-item", { hasText: "Octo" }).click();
      await page.locator(".session-item .session-name", { hasText: session.name }).click();
      await page
        .locator(".chat-input-bar textarea")
        .fill(
          `Make a directory /tmp/${name} with one file, SKILL.md, whose front matter is name: ${name} and ` +
            `description: The Octopus word, and whose body says "The Octopus word is TANGERINE-42." ` +
            `Then run, exactly: octox skills write /tmp/${name}\nThen reply with just OK.`
        );
      await page.locator("button.btn-send").click();
      const card = page.locator(`[data-testid="skill-card"][data-skill="${name}"]`);
      await expect(card).toBeVisible({ timeout: 150_000 });
      await expect(card).toContainText("Kept a new skill");
      // It is Octo's own: in Octo's skills.
      const mine = await skillsOf(request, session.agent_id);
      expect(mine.skills).toContainEqual(expect.objectContaining({ name, origin: "agent" }));

      await card.getByRole("button", { name: "Undo" }).click();
      await expect(card).toContainText("Archived");
      const after = await skillsOf(request, session.agent_id);
      expect(after.skills.some((s) => s.name === name)).toBe(false);
      expect(after.archived.some((s) => s.name === name)).toBe(true);
    } finally {
      await request.delete(`${API}/sessions/${session.id}`, { headers: HEADERS });
    }
  });
});

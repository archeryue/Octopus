import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { agentMenu } from "./agentMenu";
import { E2E_SERVER } from "../playwright.config";

// Skills (docs/plans/skills.md) as a person meets them: the Skills page —
// write one, give it to an Agent, change it, read the change, put the old
// version back, archive it — and an Agent's settings reached from its row's
// menu. @llm: a real Agent keeps a skill with `octox skills write`, the
// conversation shows it as a card, and Undo puts it away.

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

async function cleanup(request: APIRequestContext, prefix: string) {
  const live = (await (await request.get(`${API}/skills`, { headers: HEADERS })).json()) as { id: string; name: string }[];
  for (const s of live.filter((s) => s.name.startsWith(prefix))) {
    await request.post(`${API}/skills/${s.id}/archive`, { headers: HEADERS });
  }
}

test.describe("Skills", () => {
  let agentId = "";

  test.beforeAll(async ({ request }) => {
    const made = await request.post(`${API}/agents`, { headers: HEADERS, data: { name: AGENT } });
    expect(made.ok(), await made.text()).toBeTruthy();
    agentId = ((await made.json()) as { id: string }).id;
  });

  test.afterAll(async ({ request }) => {
    await cleanup(request, "e2e-word-");
    if (agentId) await request.post(`${API}/agents/${agentId}/archive`, { headers: HEADERS });
  });

  test("the library: write, give, change, compare, restore, archive", async ({ page }) => {
    await login(page);
    await page.locator(".btn-manage-skills").click();
    await page.locator(".btn-skill-new").first().click();
    const md = page.locator("#skill-md");
    await md.fill(`---\nname: ${NAME}\ndescription: When asked for the word.\n---\n\nThe word is TANGERINE-42.\n`);
    await page.locator(".btn-skill-save").click();

    // Its page: what it says, rendered, not its front matter.
    await expect(page.getByTestId("skill-md")).toContainText("The word is TANGERINE-42.");
    await expect(page.getByTestId("skill-md")).not.toContainText("description:");

    // Given to the probe Agent.
    await page.getByRole("button", { name: `Give ${NAME} to ${AGENT}` }).click();
    await expect(page.getByRole("button", { name: `Take ${NAME} from ${AGENT}` })).toBeVisible();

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

    // Archived: gone from the library, there under Archived.
    await page.locator(".btn-skill-archive").click();
    // Back to the library by the page's own breadcrumb.
    await page.locator(".skill-page .page-header").getByRole("button", { name: "Skills" }).click();
    await expect(page.locator(`.skill-row[data-skill="${NAME}"]`)).toHaveCount(0);
    await page.getByRole("tab", { name: "Archived" }).click();
    await expect(page.locator(`.skill-row[data-skill="${NAME}"]`)).toBeVisible();
    // Skills in the sidebar always opens the library, wherever the page was.
    await page.locator(`.skill-row[data-skill="${NAME}"]`).click();
    await expect(page.locator(".skill-page")).toBeVisible();
    await page.locator(".btn-manage-skills").click();
    await expect(page.getByRole("tab", { name: "Library" })).toBeVisible();
  });

  test("an Agent's settings, from its row's menu, list its skills", async ({ page, request }) => {
    const md = `---\nname: ${NAME}-menu\ndescription: Given to the probe.\n---\n\nHi.\n`;
    const made = await request.post(`${API}/skills`, { headers: HEADERS, data: { files: { "SKILL.md": md } } });
    const skill = (await made.json()) as { id: string };
    await request.put(`${API}/agents/${agentId}/skills/${skill.id}`, { headers: HEADERS, data: { given: true } });
    // A new Agent is pinned to the sidebar, so its row is there.
    await login(page);
    await agentMenu(page, page.locator(".agent-item", { hasText: AGENT }), "config");
    const skills = page.getByTestId("agent-skills");
    await expect(skills.locator(`[data-skill="${NAME}-menu"]`)).toBeVisible();
    // Turned off from here, still given.
    await skills.getByLabel(`${NAME}-menu on`).uncheck();
    await expect(skills.getByLabel(`${NAME}-menu on`)).not.toBeChecked();
    // The box changes at once; the server is told just after, so ask until it has it.
    await expect
      .poll(async () => {
        const body = (await (await request.get(`${API}/agents/${agentId}/skills`, { headers: HEADERS })).json()) as {
          given: { name: string; enabled: boolean }[];
        };
        return body.given;
      })
      .toEqual([expect.objectContaining({ name: `${NAME}-menu`, enabled: false })]);
  });
});

test.describe("Skills @llm", () => {
  test.setTimeout(180_000);

  test("a real Agent keeps a skill; the card says so, and Undo puts it away", async ({ page, request }) => {
    const name = `e2e-word-agent-${Date.now()}`;
    const made = await request.post(`${API}/sessions`, { headers: HEADERS, data: { name: `Skill keeper ${Date.now()}`, working_dir: "/tmp" } });
    const session = (await made.json()) as { id: string; name: string };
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
      const live = (await (await request.get(`${API}/skills`, { headers: HEADERS })).json()) as { name: string; origin: string }[];
      expect(live).toContainEqual(expect.objectContaining({ name, origin: "agent" }));

      await card.getByRole("button", { name: "Undo" }).click();
      await expect(card).toContainText("Archived");
      const after = (await (await request.get(`${API}/skills`, { headers: HEADERS })).json()) as { name: string }[];
      expect(after.some((s) => s.name === name)).toBe(false);
    } finally {
      await request.delete(`${API}/sessions/${session.id}`, { headers: HEADERS });
    }
  });
});

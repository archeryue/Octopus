import { expect, test, type Page } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";

// `octox apps create` as a person meets it (octo-cli.md §8.10): a real Agent
// writes a small app in its working directory and adds it to the person's
// Applications; the conversation shows what it made as a card, which opens the
// app beside the conversation, and Undo archives it.

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const HEADERS = { Authorization: `Bearer ${TOKEN}` };

async function login(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
}

type App = { id: string; name: string; archived: boolean };

test.describe("octox apps create @llm", () => {
  test.setTimeout(240_000);

  test("a real Agent adds an app it wrote; the card opens it, and Undo archives it", async ({ page, request }) => {
    const stamp = Date.now();
    const name = `Tally ${stamp}`;
    const dir = `/tmp/e2e-tally-${stamp}`;
    // Octo may make apps; its working directory holds what it writes.
    const made = await request.post(`${API}/sessions`, {
      headers: HEADERS,
      data: { name: `App maker ${stamp}`, working_dir: "/tmp" },
    });
    const session = (await made.json()) as { id: string; name: string };
    try {
      await login(page);
      await page.locator(".agent-item", { hasText: "Octo" }).click();
      await page.locator(".session-item .session-name", { hasText: session.name }).click();
      await page
        .locator(".chat-input-bar textarea")
        .fill(
          `Write ${dir}/index.html: a page with a heading "TALLY-${stamp}" and a button that counts clicks, ` +
            `nothing else. Then run, exactly: octox apps create "${name}" --description "Counts clicks" --from ${dir}\n` +
            `Then reply with just OK.`
        );
      await page.locator("button.btn-send").click();

      const card = page.locator('[data-testid="created-card"][data-kind="app"]');
      await expect(card).toBeVisible({ timeout: 200_000 });
      await expect(card).toContainText(name);
      // The card says it all: no raw result row under it.
      await expect(page.locator(".msg-tool-result", { hasText: '"application"' })).toHaveCount(0);

      // Opened beside the conversation: the app it wrote.
      await card.getByTitle(/Open it in the side panel/).click();
      await expect(page.getByTestId("app-panel")).toBeVisible();
      await expect(page.frameLocator(".app-panel-frame").getByText(`TALLY-${stamp}`)).toBeVisible();

      const apps = (await (await request.get(`${API}/applications`, { headers: HEADERS })).json()) as App[];
      const app = apps.find((a) => a.name === name);
      expect(app).toBeTruthy();

      await card.getByRole("button", { name: "Undo" }).click();
      await expect(card).toContainText("Archived");
      const archived = (await (
        await request.get(`${API}/applications?archived=true`, { headers: HEADERS })
      ).json()) as App[];
      expect(archived.some((a) => a.id === app!.id)).toBe(true);
    } finally {
      await request.delete(`${API}/sessions/${session.id}`, { headers: HEADERS });
    }
  });
});

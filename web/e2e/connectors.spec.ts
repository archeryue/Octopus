import { agentMenu } from "./agentMenu";
import { test, expect, type Page } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";
import { LampServer } from "./mcpServer";

// Connectors UI against the real backend. No real third-party OAuth is needed:
// configuring an OAuth client just flips a connector to "available", which is
// the browser-only setup flow we verify, and a custom Connector's server is one
// of our own on this machine, with a sign-in page of its own (mcpServer.ts).

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;

async function login(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
}

// Keep the shared in-memory backend clean between tests (configuring a built-in
// or adding a custom Connector persists for the whole server run).
test.afterEach(async ({ request }) => {
  const headers = { Authorization: `Bearer ${TOKEN}` };
  for (const kind of ["github", "gmail"]) {
    await request
      .delete(`${API}/connectors/${kind}/oauth-client`, { headers })
      .catch(() => {});
  }
  const rows = await request.get(`${API}/connectors`, { headers });
  if (rows.ok()) {
    for (const c of (await rows.json()) as { id: string; kind: string }[]) {
      if (c.kind === "mcp") await request.delete(`${API}/connectors/${c.id}`, { headers });
    }
  }
});

test.describe("Connectors", () => {
  test.beforeEach(async ({ page }) => {
    await login(page);
    // Connectors live on their own main-area page now (the console design
    // moved every manage surface out of dialogs), so open it first.
    await page.locator(".btn-manage-connectors").click();
    await expect(page.locator(".connectors-page")).toBeVisible();
  });

  test("the sidebar has a Connectors section", async ({ page }) => {
    await expect(
      page.locator(".btn-manage-connectors", { hasText: "Connectors" })
    ).toBeVisible();
  });

  test("the catalog lists GitHub + Gmail with a Set up action", async ({
    page,
  }) => {
    await page.locator(".btn-connector-add").click();
    await expect(page.locator(".connector-catalog")).toBeVisible();
    const github = page.locator(".connector-catalog-item", { hasText: "GitHub" });
    await expect(github).toBeVisible();
    await expect(
      page.locator(".connector-catalog-item", { hasText: "Gmail" })
    ).toBeVisible();
    // Unconfigured → a Set up button (not a Connect button).
    await expect(github.locator(".btn-connector-setup")).toBeVisible();
  });

  test("setting up a built-in connector in-browser makes it connectable", async ({
    page,
  }) => {
    await page.locator(".btn-connector-add").click();
    const github = page.locator(".connector-catalog-item", { hasText: "GitHub" });
    await github.locator(".btn-connector-setup").click();

    // Setup form: shows the redirect URI to register + client id/secret fields.
    await expect(page.locator("#setup-client-id")).toBeVisible();
    await expect(
      page.locator("code", { hasText: "/api/connectors/oauth/callback" })
    ).toBeVisible();
    await page.locator("#setup-client-id").fill("test-client-id");
    await page.locator("#setup-client-secret").fill("test-secret");
    await page.locator(".btn-connector-save-client").click();

    // Back at the catalog, GitHub is now available → Connect is shown.
    await expect(
      page
        .locator(".connector-catalog-item", { hasText: "GitHub" })
        .locator(".btn-connector-connect")
    ).toBeVisible();
  });

  test("a custom Connector: an address, its own sign-in, its tools and Agents", async ({
    page,
    context,
  }) => {
    const lamp = new LampServer();
    await lamp.start();
    try {
      await page.locator(".btn-connector-add").click();
      await page.locator(".btn-connector-add-custom").click();
      await page.getByLabel("Address").fill(lamp.url);
      const tab = context.waitForEvent("page");
      await page.locator(".btn-custom-connect").click();

      // The server's own page, in a tab of its own; it closes itself after.
      const theirs = await tab;
      await expect(theirs.getByRole("heading")).toHaveText("Lamp House");
      await expect(theirs.locator("#who")).toHaveText("Octopus");
      await Promise.all([theirs.waitForEvent("close"), theirs.getByRole("button", { name: "Allow" }).click()]);

      // Back in Octopus: what it brings, and who has it.
      const manage = page.locator(".manage-connector");
      await expect(manage).toBeVisible();
      await expect(manage.locator(".manage-tools label")).toHaveCount(3);
      await manage.getByRole("checkbox", { name: /lamp_set/ }).uncheck();
      await expect(manage).toContainText("2 of 3 on");
      await manage.getByRole("checkbox", { name: /Octo/ }).check();
      await manage.getByLabel("Name").fill("Bedroom lamp");
      await manage.locator(".btn-manage-done").click();

      const card = page.locator(".connector-item", { hasText: "Bedroom lamp" });
      await expect(card.locator(".connector-kind")).toContainText("2 tools, 1 off");

      // It is all kept, and a tool the server adds later is found by asking.
      lamp.tools.push({ name: "lamp_blink", description: "Blink.", inputSchema: { type: "object" } });
      await page.reload();
      await page.locator(".btn-manage-connectors").click();
      await card.locator(".btn-connector-manage").click();
      await expect(manage.getByRole("checkbox", { name: /Octo/ })).toBeChecked();
      await expect(manage.getByRole("checkbox", { name: /lamp_set/ })).not.toBeChecked();
      await manage.locator(".btn-check-tools").click();
      await expect(manage.getByRole("checkbox", { name: /lamp_blink/ })).toBeChecked();
      await manage.locator(".btn-manage-done").click();

      // Disconnect asks first: No keeps it, Yes disconnects.
      await card.hover();
      const asked: string[] = [];
      page.once("dialog", (d) => {
        asked.push(d.message());
        void d.dismiss();
      });
      await card.locator(".btn-connector-delete").click();
      await expect.poll(() => asked.length).toBe(1);
      expect(asked[0]).toContain("Its Agents lose its tools");
      await expect(card).toHaveCount(1);
      expect(lamp.revoked).toBe(0);
      page.once("dialog", (d) => void d.accept());
      await card.locator(".btn-connector-delete").click();
      await expect(card).toHaveCount(0);
      expect(lamp.revoked).toBe(1);
    } finally {
      await lamp.stop();
    }
  });

  test("a custom Connector that cannot be reached says so and stays in the form", async ({ page }) => {
    await page.locator(".btn-connector-add").click();
    await page.locator(".btn-connector-add-custom").click();
    await page.getByLabel("Address").fill("http://127.0.0.1:9/mcp");
    await page.locator(".btn-custom-connect").click();
    await expect(page.locator(".custom-connector-error")).toContainText("could not be reached");
    await expect(page.getByLabel("Address")).toHaveValue("http://127.0.0.1:9/mcp");
  });

  test("Agent settings shows the per-agent connectors section", async ({
    page,
  }) => {
    const octo = page.locator(".agent-item", { hasText: "Octo" });
    await agentMenu(page, octo, "config");
    await expect(page.locator(".agent-settings")).toBeVisible();
    await expect(page.locator("#agent-name")).toHaveValue("Octo");
    // Connectors are on the config's Tools tab.
    await page.locator(".agent-form-tab-tools").click();
    await expect(page.locator(".agent-connectors")).toContainText(
      "No connectors installed"
    );
  });
});

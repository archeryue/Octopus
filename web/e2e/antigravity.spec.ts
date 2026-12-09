import { test, expect, type Page } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";

import { E2E_STATE_DIR, E2E_SERVER } from "../playwright.config";

// Full-stack Antigravity proof: a session on the `antigravity` backend,
// created through the UI, gets a real agy turn back over ACP
// (antigravity-backend.md §8). The sign-in is the sandbox's own, named by
// AGY_TEST_HOME (`with-agy-home`): the spec makes a credential row and puts a
// copy of that home where this backend keeps the row's directory — what the
// in-app sign-in would have left there. Skips when agy is not on this host or
// no signed-in home was handed to the run.

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const SESSION = "Antigravity E2E";
const LABEL = "Google E2E (seeded)";
const AUTH = { Authorization: `Bearer ${TOKEN}` };

const addOctoSession = (page: Page) =>
  page
    .locator(".agent-item", { hasText: "Octo" })
    .locator(".btn-session-add")
    .click();

test.describe.configure({ timeout: 180_000 });

let credentialId: string | null = null;

test.afterAll(async ({ request }) => {
  const res = await request.get(`${API}/sessions`, { headers: AUTH });
  if (res.ok()) {
    for (const s of (await res.json()) as { id: string; name: string }[]) {
      if (s.name === SESSION) {
        await request.delete(`${API}/sessions/${s.id}`, { headers: AUTH }).catch(() => {});
      }
    }
  }
  if (credentialId) {
    // Deleting the credential removes its home, as deleting a sign-in does.
    await request.delete(`${API}/credentials/${credentialId}`, { headers: AUTH }).catch(() => {});
  }
});

test("an Antigravity session gets a real agy answer @llm", async ({ page, request }) => {
  const be = await request.get(`${API}/backends`, { headers: AUTH });
  const available: string[] = be.ok() ? (await be.json()).available : [];
  const home = process.env.AGY_TEST_HOME;
  test.skip(!available.includes("antigravity"), "agy is not installed on this host");
  test.skip(!home, "no signed-in Antigravity home (run under with-agy-home)");

  // A signed-in Antigravity credential is a row plus a home holding agy's own
  // state; the row's secret is never read (agy keeps the token in the home), so
  // a placeholder satisfies the route's non-empty rule. Signing in for real
  // needs a person at Google's consent screen, so the home is copied instead.
  const made = await request.post(`${API}/credentials`, {
    headers: { ...AUTH, "Content-Type": "application/json" },
    data: { backend: "antigravity", label: LABEL, auth_type: "oauth", secret: "kept-by-agy" },
  });
  expect(made.ok(), await made.text()).toBeTruthy();
  credentialId = (await made.json()).id as string;
  fs.cpSync(
    path.join(home!, ".gemini"),
    path.join(E2E_STATE_DIR, "antigravity", credentialId, ".gemini"),
    { recursive: true },
  );

  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header")).toBeVisible();

  await addOctoSession(page);
  await page.locator(".btn-session-advanced").click();
  await page.locator(".session-backend-select").selectOption("antigravity");
  // The engine's own name, from /api/backends, not its kind.
  await expect(
    page.locator(".session-backend-select option[value='antigravity']"),
  ).toHaveText("Antigravity");
  await page.locator(".session-credential-select").selectOption({ label: LABEL });
  await page.locator('.session-create input[placeholder="Session name"]').fill(SESSION);
  await page.locator(".session-working-dir").fill("/tmp");
  await page.locator("button.btn-create").click();
  await expect(page.locator(".chat-header .crumb-current")).toHaveText(SESSION);

  const sessions = await (await request.get(`${API}/sessions`, { headers: AUTH })).json();
  const sess = sessions.find((s: { name: string }) => s.name === SESSION);
  expect(sess.backend).toBe("antigravity");

  await page.locator(".chat-input-bar textarea").fill(
    "Reply with exactly: PONG-AGY. Do not use any tools.",
  );
  await page.locator("button.btn-send").click();
  await expect(page.locator(".msg-assistant .msg-content").first()).toBeVisible({
    timeout: 150_000,
  });
  await expect(page.locator(".msg-assistant .msg-content").first()).toContainText(
    "PONG-AGY",
    { timeout: 150_000 },
  );
  await expect(page.locator(".result-badge")).toBeVisible({ timeout: 150_000 });
});

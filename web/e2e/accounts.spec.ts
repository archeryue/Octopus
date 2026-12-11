import { devices, test, expect, type Locator, type Page } from "@playwright/test";

import {
  E2E_ACCOUNTS_PORT,
  E2E_ACCOUNTS_WEB_PORT,
} from "../playwright.config";
import { OutsideApp } from "./outsideApp";

/**
 * Accounts, end to end (multi-tenancy.md §3, §5, §9).
 *
 * This spec drives a **backend of its own**. Claiming an install is a one-way
 * door — the token every other spec signs in with stops working the moment it
 * succeeds — so it cannot be done to the shared server. Its uvicorn and dev
 * server are declared in playwright.config.ts and started fresh each run.
 *
 * The tests run in order, because they are one story: a single-user install
 * becomes an account, that account invites somebody, and the two of them
 * cannot see each other's work.
 */

test.describe.configure({ mode: "serial" });
test.use({ baseURL: `http://localhost:${E2E_ACCOUNTS_WEB_PORT}` });

const API = `http://localhost:${E2E_ACCOUNTS_PORT}/api`;
const INSTALL_TOKEN = "changeme";
const OWNER = { username: "archer", password: "owner-password-1" };
const GUEST = { username: "vera", password: "guest-password-2" };

/** Sign in with the install's own token — the pre-accounts way in. */
async function signInWithToken(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(INSTALL_TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header")).toBeVisible();
}

/** Sign in as an account — the way in once one exists. */
async function signIn(page: Page, who: { username: string; password: string }) {
  await page.goto("/");
  await expect(page.locator("#username")).toBeVisible();
  await page.locator("#username").fill(who.username);
  await page.locator("#password").fill(who.password);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header")).toBeVisible();
}

async function openAccountPage(page: Page) {
  await page.locator("button.btn-account").click();
  await page.locator(".menu-account").click();
  await expect(page.locator(".account-page")).toBeVisible();
}

test.describe("Accounts", () => {
  test("a fresh install asks for its token, not a username", async ({ page }) => {
    await page.goto("/");
    await expect(page.locator("#token")).toBeVisible();
    await expect(page.locator("#username")).toHaveCount(0);
  });

  test("the first account adopts everything already here", async ({ page }) => {
    await signInWithToken(page);

    // Something to adopt: a session made before the account existed.
    await page
      .locator(".agent-item", { hasText: "Octo" })
      .locator(".btn-session-add")
      .click();
    await page
      .locator('.session-create input[placeholder="Session name"]')
      .fill("Made before accounts");
    await page.locator("button.btn-create").click();
    await expect(
      page.locator(".session-item .session-name", { hasText: "Made before accounts" })
    ).toBeVisible();

    await openAccountPage(page);
    await expect(page.locator(".account-claim")).toBeVisible();
    await page.locator("#claim-username").fill(OWNER.username);
    await page.locator("#claim-password").fill(OWNER.password);
    await page.locator("button.btn-claim-install").click();

    // It reports what moved rather than asking to be trusted.
    const claimed = page.locator(".account-claimed");
    await expect(claimed).toBeVisible({ timeout: 15_000 });
    await expect(claimed).toContainText(`belongs to ${OWNER.username}`);
    await expect(claimed).toContainText("sessions");

    // The session made before the account is still there, now owned.
    await expect(
      page.locator(".session-item .session-name", { hasText: "Made before accounts" })
    ).toBeVisible();
  });

  test("the install token no longer signs anybody in", async ({ request }) => {
    const res = await request.get(`${API}/sessions`, {
      headers: { Authorization: `Bearer ${INSTALL_TOKEN}` },
    });
    expect(res.status()).toBe(401);
  });

  test("the sign-in screen now asks for a username", async ({ page }) => {
    await page.goto("/");
    await expect(page.locator("#username")).toBeVisible();
    await expect(page.locator("#token")).toHaveCount(0);
  });

  test("the owner signs in and the sidebar says who they are", async ({ page }) => {
    await signIn(page, OWNER);
    await expect(page.locator(".account-handle")).toHaveText(OWNER.username);
  });

  test("a wrong password is refused, and says so", async ({ page }) => {
    await page.goto("/");
    await page.locator("#username").fill(OWNER.username);
    await page.locator("#password").fill("not the password");
    await page.locator("button.btn-login").click();
    await expect(page.locator(".signin-error")).toBeVisible();
    // Still outside.
    await expect(page.locator(".agent-list-header")).toHaveCount(0);
  });

  test("the owner invites somebody, who joins with the code", async ({ page }) => {
    await signIn(page, OWNER);
    await openAccountPage(page);

    await page.locator("button.btn-new-invite").click();
    const code = page.locator(".invite-code").first();
    await expect(code).toBeVisible();
    const inviteCode = ((await code.textContent()) ?? "").trim();
    expect(inviteCode.length).toBeGreaterThan(0);

    // Sign out, then register as the invited person.
    await page.locator("button.btn-account").click();
    await page.locator(".menu-sign-out").click();

    await expect(page.locator("#username")).toBeVisible();
    await page.locator("button.btn-have-invite").click();
    await page.locator("#invite").fill(inviteCode);
    await page.locator("#username").fill(GUEST.username);
    await page.locator("#password").fill(GUEST.password);
    await page.locator("button.btn-register").click();

    await expect(page.locator(".agent-list-header")).toBeVisible();
    await expect(page.locator(".account-handle")).toHaveText(GUEST.username);
  });

  test("the invited account sees none of the owner's work", async ({ page }) => {
    await signIn(page, GUEST);
    await expect(
      page.locator(".session-item .session-name", { hasText: "Made before accounts" })
    ).toHaveCount(0);
  });

  test("an invited account is not an admin", async ({ page }) => {
    await signIn(page, GUEST);
    await openAccountPage(page);
    // Their own password, yes. Other people's accounts, no.
    await expect(page.locator(".account-password")).toBeVisible();
    await expect(page.locator(".account-invites")).toHaveCount(0);
    await expect(page.locator(".account-people")).toHaveCount(0);
  });

  test("an admin cannot disable their own account", async ({ page }) => {
    await signIn(page, OWNER);
    await openAccountPage(page);
    await expect(page.locator(".account-people")).toBeVisible();
    await expect(page.locator(".person-row")).toHaveCount(2);
    // One toggle, on the other person — never on the row that is you.
    await expect(page.locator("button.btn-toggle-disabled")).toHaveCount(1);
    await expect(
      page.locator(".person-row", { hasText: OWNER.username })
    ).not.toContainText("disabled");
  });

  test("signing out gives the bearer back", async ({ page, request }) => {
    await signIn(page, OWNER);
    const bearer = await page.evaluate(
      () => localStorage.getItem("octopus_token") ?? ""
    );
    expect(bearer.length).toBeGreaterThan(0);
    expect(
      (await request.get(`${API}/auth/identity`, {
        headers: { Authorization: `Bearer ${bearer}` },
      })).status()
    ).toBe(200);

    await page.locator("button.btn-account").click();
    await page.locator(".menu-sign-out").click();
    await expect(page.locator("#username")).toBeVisible();

    // The token the browser was holding is no longer one the server honours.
    await expect
      .poll(async () =>
        (await request.get(`${API}/auth/identity`, {
          headers: { Authorization: `Bearer ${bearer}` },
        })).status()
      )
      .toBe(401);
  });

  test("changing the password ends the other sessions", async ({ page, request }) => {
    await signIn(page, GUEST);
    const stale = (
      await (
        await request.post(`${API}/auth/login`, { data: GUEST })
      ).json()
    ).token as string;
    expect(
      (await request.get(`${API}/auth/identity`, {
        headers: { Authorization: `Bearer ${stale}` },
      })).status()
    ).toBe(200);

    await openAccountPage(page);
    await page.locator("#current-password").fill(GUEST.password);
    await page.locator("#new-password").fill("guest-password-3");
    await page.locator("button.btn-change-password").click();
    await expect(page.locator(".password-done")).toBeVisible();

    // The other device is out; this one is still in.
    expect(
      (await request.get(`${API}/auth/identity`, {
        headers: { Authorization: `Bearer ${stale}` },
      })).status()
    ).toBe(401);
    await expect(page.locator(".account-page")).toBeVisible();
  });
});

/**
 * An outside app, let in as a Channel (channels.md §5, §7, §10). Here because
 * a Channel belongs to an account. The app is a stand-in for Claude or
 * Gemini that signs in and calls the tools as they do; no Agent is asked
 * anything, which is accounts-llm.spec.ts's half.
 */
test.describe("Channels", () => {
  const app = new OutsideApp("Claude");

  async function openChannels(page: Page) {
    await page.locator(".btn-manage-channels").click();
    await expect(page.locator(".channels-page")).toBeVisible();
  }

  test("an app signs in through the person, who ticks the Agents it may reach", async ({ page }) => {
    await app.register();
    const back = app.catchAnswer(page);
    await page.goto(app.authorizeUrl());

    // Nobody is signed in to this browser, so that comes first, and the
    // request is still there afterwards.
    await page.locator("#username").fill(OWNER.username);
    await page.locator("#password").fill(OWNER.password);
    await page.locator("button.btn-login").click();
    await expect(page.getByRole("heading")).toHaveText("Let Claude reach your Agents?");
    await expect(page.locator(".allow-returns-to")).toHaveText("localhost");
    await expect(page.locator(".allow-identity")).toContainText(OWNER.username);

    const allow = page.getByRole("button", { name: "Allow" });
    await expect(allow).toBeDisabled();
    await page.locator(".channel-agent-picker label", { hasText: "Octo" }).click();
    await allow.click();
    await app.exchange(await back);

    expect(await app.call("list_agents")).toContain("- Octo:");
  });

  test("the Channels page shows it connected, and gives the address", async ({ page }) => {
    await signIn(page, OWNER);
    await openChannels(page);
    const card = page.getByRole("region", { name: "Claude" });
    await expect(card.locator(".channel-agents")).toContainText("Octo");
    await expect(card.locator(".channel-state")).toHaveText("connected");

    const how = page.locator('.channel-how[data-kind="mcp"]');
    await expect(how.locator(".copy-field")).toHaveText(
      `http://localhost:${E2E_ACCOUNTS_WEB_PORT}/channels/mcp`
    );
    await how.getByRole("button", { name: "How to connect" }).click();
    await expect(how.getByRole("heading", { name: "Gemini on the web" })).toBeVisible();
    await expect(page.locator(".btn-manage-channels .bg-success")).toBeVisible();
  });

  test("what an Agent is for is written there, and the app is told", async ({ page }) => {
    await signIn(page, OWNER);
    await openChannels(page);
    const octo = page.locator('.channel-agent[data-agent="Octo"]');
    await octo.locator(".btn-describe").click();
    await octo.getByRole("textbox").fill("Builds and runs Octopus");
    await octo.getByRole("button", { name: "Save" }).click();
    await expect(octo.locator(".agent-about")).toHaveText("Builds and runs Octopus");
    expect(await app.call("list_agents")).toContain("- Octo: Builds and runs Octopus");
  });

  // By the wheel, as a person does it: `scrollIntoView` also moves what a
  // person cannot, so it passed while Allow was out of reach.
  test("both sign-in pages scroll in a window shorter than they are", async ({ page }) => {
    await page.setViewportSize({ width: 1100, height: 300 });
    await page.goto(app.authorizeUrl());
    const scrollTo = async (button: Locator, heading: Locator) => {
      await expect(heading).toBeInViewport({ ratio: 1 });
      await expect(button).not.toBeInViewport({ ratio: 1 });
      await page.mouse.move(550, 150);
      await page.mouse.wheel(0, 2000);
      await expect(button).toBeInViewport({ ratio: 1 });
      await page.mouse.wheel(0, -2000);
      await expect(heading).toBeInViewport({ ratio: 1 });
    };
    await scrollTo(page.locator("button.btn-login"), page.getByRole("heading"));
    await page.locator("#username").fill(OWNER.username);
    await page.locator("#password").fill(OWNER.password);
    await page.locator("button.btn-login").click();
    await page.mouse.move(550, 150);
    await page.mouse.wheel(0, -2000);
    await scrollTo(page.getByRole("button", { name: "Allow" }), page.getByRole("heading"));
  });

  test("renamed, it is the same Channel when the app signs in again", async ({ page }) => {
    await signIn(page, OWNER);
    await openChannels(page);
    await page.getByRole("button", { name: "Edit Claude" }).click();
    await page.getByLabel("Name").fill("Claude at home");
    await page.getByRole("button", { name: "Save" }).click();
    const card = page.getByRole("region", { name: "Claude at home" });
    await expect(card.locator(".channel-app")).toContainText("Claude");

    // Added again in the app, it registers as somebody new.
    await app.register();
    const back = app.catchAnswer(page);
    await page.goto(app.authorizeUrl());
    await expect(page.locator(".allow-again")).toContainText("Claude at home");
    await expect(page.getByRole("checkbox", { name: /Octo/ })).toBeChecked();
    await page.getByRole("button", { name: "Allow" }).click();
    await app.exchange(await back);
    await page.goto("/");
    await openChannels(page);
    await expect(page.locator(".channel-item")).toHaveCount(1);
    await expect(card).toBeVisible();
  });

  test("a refusal is sent back to the app, which gets nothing", async ({ page }) => {
    await signIn(page, OWNER);
    const back = app.catchAnswer(page);
    await page.goto(app.authorizeUrl());
    await page.getByRole("button", { name: "Deny" }).click();
    expect((await back).searchParams.get("error")).toBe("access_denied");
    expect((await back).searchParams.get("code")).toBeNull();
  });

  test("the page that adds files works on a phone, signed in to nothing", async ({ browser }) => {
    const said = await app.call("ask_agent", {
      agent: "Octo",
      message: "What is in this photo?",
      attach: true,
    });
    const link = /https?:\S+/.exec(said)?.[0] ?? "";
    expect(link).toContain("/channels/drop?token=");
    const phone = await browser.newContext(devices["iPhone 13"]);
    const page = await phone.newPage();
    await page.goto(link);
    await expect(page.getByRole("heading")).toHaveText("Add files for your Agent");
    const send = page.getByRole("button", { name: "Send" });
    await expect(send).toBeDisabled();

    await page.locator("#files").setInputFiles([
      { name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("hello") },
      { name: "empty.txt", mimeType: "text/plain", buffer: Buffer.alloc(0) },
    ]);
    await expect(page.locator("#say")).toHaveText("empty.txt is empty.");
    await expect(send).toBeDisabled();
    const remove = page.getByRole("button", { name: "Remove empty.txt" });
    const box = await remove.boundingBox();
    expect(Math.min(box?.width ?? 0, box?.height ?? 0)).toBeGreaterThanOrEqual(44);
    await remove.tap();
    await expect(send).toBeEnabled();
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)
    ).toBe(true);
    await phone.close();
  });

  test("both pages fit a phone", async ({ browser }) => {
    const phone = await browser.newContext({
      ...devices["iPhone 13"],
      baseURL: `http://localhost:${E2E_ACCOUNTS_WEB_PORT}`,
    });
    const page = await phone.newPage();
    const fits = () =>
      page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
    await page.goto(app.authorizeUrl());
    await page.locator("#username").fill(OWNER.username);
    await page.locator("#password").fill(OWNER.password);
    await page.locator("button.btn-login").click();
    const allow = page.getByRole("button", { name: "Allow" });
    await page.mouse.move(195, 300);
    await page.mouse.wheel(0, 3000);
    await expect(allow).toBeInViewport({ ratio: 1 });
    expect(await fits()).toBe(true);

    await page.goto("/");
    await page.locator(".btn-menu:visible").first().click();
    await openChannels(page);
    await expect(page.locator(".channel-item")).toBeVisible();
    expect(await fits()).toBe(true);
    const disconnect = page.getByRole("button", { name: "Disconnect Claude at home" });
    await expect(disconnect).toBeInViewport();
    await phone.close();
  });

  test("Disconnect ends the app's access at once", async ({ page }) => {
    await signIn(page, OWNER);
    await openChannels(page);
    await page.getByRole("button", { name: "Disconnect Claude at home" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Disconnect" }).click();
    await expect(page.locator(".channel-item")).toHaveCount(0);
    expect(await app.status()).toBe(401);
  });
});

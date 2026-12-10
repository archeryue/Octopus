import fs from "node:fs";
import path from "node:path";

import { devices, test, expect } from "@playwright/test";

import {
  E2E_ACCOUNTS_PORT,
  E2E_ACCOUNTS_STATE_DIR,
  E2E_ACCOUNTS_WEB_PORT,
} from "../playwright.config";
import { startedBgChip } from "./bgChip";
import { OutsideApp } from "./outsideApp";

/**
 * A real turn, in an install that has accounts (multi-tenancy.md §5–§7).
 *
 * This is the test the whole branch was missing. Every other real-CLI test —
 * all 34 in the backend tier and all 38 `@llm` specs — runs *before* the first
 * account exists, which is exactly the era the accounts work does not change.
 * Four things change the moment somebody claims the install, all of them in the
 * path a turn takes, and none of them provable with a fake harness:
 *
 *   1. requests carry a session bearer, and `OCTOPUS_AUTH_TOKEN` opens nothing;
 *   2. a working directory has to resolve inside the account's own workspace;
 *   3. `octox` calling back into Octopus presents the session's signed bearer
 *      (`OCTO_TOKEN`) rather than the install token — get this wrong and
 *      *everything an agent does through Octopus* fails on the first
 *      account's first turn;
 *   4. the broadcast bus routes frames by owner, so a turn's events have to
 *      reach the browser that started it.
 *
 * So: claim the install, sign in as the account, and make the model run
 * `octox bg run` — the call that reaches furthest back into the server. If the
 * chip completes and the injected follow-up turn lands, all four hold.
 */

test.describe.configure({ mode: "serial" });
test.use({ baseURL: `http://localhost:${E2E_ACCOUNTS_WEB_PORT}` });

const API = `http://localhost:${E2E_ACCOUNTS_PORT}/api`;
const OWNER = { username: "archer", password: "owner-password-1" };
const SENTINEL = "ACCOUNTS-BG-OK-41907";

test.describe("A real turn under an account @llm", () => {
  test("octox bg run round-trips for an account that owns its session", async ({
    page,
    request,
  }) => {
    test.setTimeout(180_000);

    // 1. Claim the install. Through the API rather than the UI — the UI path is
    //    accounts.spec.ts's job, and this spec is about what happens after.
    const claimed = await request.post(`${API}/auth/bootstrap`, {
      headers: { Authorization: "Bearer changeme" },
      data: OWNER,
    });
    expect(claimed.ok(), await claimed.text()).toBeTruthy();
    const { token, user_id: userId } = await claimed.json();

    // The install token is dead from here on — the rest of this test would
    // pass by accident if it weren't.
    expect(
      (await request.get(`${API}/sessions`, {
        headers: { Authorization: "Bearer changeme" },
      })).status()
    ).toBe(401);

    // 2. A working directory *inside the account's own workspace*, which is
    //    what confinement now requires. Anywhere else is refused, and proving
    //    that the legal path works is half the point.
    const workspace = path.join(E2E_ACCOUNTS_STATE_DIR, "users", userId, "workspace");
    const wd = fs.mkdtempSync(path.join(workspace, "bg-"));

    const outside = await request.post(`${API}/sessions`, {
      headers: { Authorization: `Bearer ${token}` },
      data: { name: "Outside", working_dir: "/etc" },
    });
    expect(outside.status(), await outside.text()).toBe(400);

    const created = await request.post(`${API}/sessions`, {
      headers: { Authorization: `Bearer ${token}` },
      data: { name: "Account Bg Run", working_dir: wd },
    });
    expect(created.ok(), await created.text()).toBeTruthy();

    // 3. Sign in as the account, through the UI, so the browser holds a session
    //    bearer and the WebSocket subscribes as this owner.
    await page.goto("/");
    await expect(page.locator("#username")).toBeVisible();
    await page.locator("#username").fill(OWNER.username);
    await page.locator("#password").fill(OWNER.password);
    await page.locator("button.btn-login").click();
    await expect(page.locator(".agent-list-header")).toBeVisible();
    await expect(page.locator(".account-handle")).toHaveText(OWNER.username);
    // A prompt typed before the socket is OPEN is dropped on the floor, and
    // every agent's session list starts folded — both exactly as in the
    // pre-accounts specs, and both the reason this test first failed.
    await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
    await page.locator(".agent-item", { hasText: "Octo" }).first().click();

    await page
      .locator(".session-item .session-name", { hasText: "Account Bg Run" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText(
      "Account Bg Run"
    );

    // 4. The turn. `octox bg run` is the probe because it is the call that
    //    reaches furthest back into the server: `octox` POSTs `/api/v1/bg`
    //    with the session bearer the turn was given, and that route is scoped
    //    to the session's owner.
    const prompt =
      "Run this in your shell RIGHT NOW, exactly: " +
      `octox bg run 'sleep 3 && echo ${SENTINEL}' --description 'accounts probe'\n` +
      "After running it, say 'started' and end your turn. When the " +
      "follow-up bg-task-result turn arrives, reply by echoing " +
      `'${SENTINEL}' verbatim.`;
    await page.locator(".chat-input-bar textarea").fill(prompt);
    await page.locator("button.btn-send").click();

    // The chip appearing at all means `octox` reached the route with a bearer
    // it accepted — i.e. the session's bearer works as a credential.
    const chip = startedBgChip(page);
    await expect(chip).toBeVisible({ timeout: 90_000 });
    await expect(chip).toContainText(/bg · completed/i, { timeout: 60_000 });

    // The injected follow-up turn landing means the broadcast bus routed the
    // frames to this owner's subscriber rather than dropping them.
    await expect(page.locator(".msg-bg-result").first()).toBeVisible({
      timeout: 60_000,
    });
    await expect(
      page.locator(".msg-assistant .msg-content").last()
    ).toContainText(SENTINEL, { timeout: 60_000 });

    // And the work really happened in the account's own workspace.
    expect(fs.existsSync(wd)).toBeTruthy();
  });

  test("a freshly-registered account can create a session and run a turn", async ({
    page,
    request,
  }) => {
    test.setTimeout(180_000);

    // Exactly the path that broke for the first real invited user (Nancy): an
    // invite-registered account — NOT the bootstrap account — makes an agent,
    // opens a session with the DEFAULT working directory (its own workspace),
    // and sends a message. Registration did not provision that workspace, so
    // the CLI spawned with a cwd that did not exist and the turn died on
    // FileNotFoundError before a token of output. Every earlier accounts test
    // ran as the bootstrap account, whose workspace bootstrap *did* create, so
    // none of them saw it.

    // The install is claimed by the first test in this serial file.
    const ownerLogin = await request.post(`${API}/auth/login`, { data: OWNER });
    expect(ownerLogin.ok(), await ownerLogin.text()).toBeTruthy();
    const ownerTok = (await ownerLogin.json()).token;

    const invRes = await request.post(`${API}/auth/invites`, {
      headers: { Authorization: `Bearer ${ownerTok}` },
      data: { max_uses: 1, ttl_days: 1 },
    });
    expect(invRes.ok(), await invRes.text()).toBeTruthy();
    const inviteCode = (await invRes.json()).code;

    const guest = { username: "nancy", password: "nancy-password-1" };
    const reg = await request.post(`${API}/auth/register`, {
      data: { invite_code: inviteCode, ...guest },
    });
    expect(reg.ok(), await reg.text()).toBeTruthy();
    const guestTok = (await reg.json()).token;
    const guestHeaders = { Authorization: `Bearer ${guestTok}` };

    // A fresh account has no agent — it must make one before it can chat.
    const agent = await request.post(`${API}/agents`, {
      headers: guestHeaders,
      data: { name: "Nancy Agent" },
    });
    expect(agent.ok(), await agent.text()).toBeTruthy();
    const agentId = (await agent.json()).id;

    // Session with NO working_dir → defaults to the account's own workspace,
    // which is exactly the directory that was missing.
    const sess = await request.post(`${API}/sessions`, {
      headers: guestHeaders,
      data: { name: "Nancy Chat", agent_id: agentId },
    });
    expect(sess.ok(), await sess.text()).toBeTruthy();

    // Sign in as the new account in the browser and run a turn.
    await page.goto("/");
    await expect(page.locator("#username")).toBeVisible();
    await page.locator("#username").fill(guest.username);
    await page.locator("#password").fill(guest.password);
    await page.locator("button.btn-login").click();
    await expect(page.locator(".agent-list-header")).toBeVisible();
    await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });

    await page.locator(".agent-item", { hasText: "Nancy Agent" }).first().click();
    await page
      .locator(".session-item .session-name", { hasText: "Nancy Chat" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Nancy Chat");

    await page
      .locator(".chat-input-bar textarea")
      .fill("Reply with exactly: NANCY-OK");
    await page.locator("button.btn-send").click();

    // The turn producing a reply at all is the proof: before the fix it died
    // on the missing cwd and surfaced an error instead.
    await expect(page.locator(".msg-error")).toHaveCount(0);
    await expect(
      page.locator(".msg-assistant .msg-content").last()
    ).toContainText("NANCY-OK", { timeout: 90_000 });
  });

  test("an outside app's question, with a file from a phone, is answered by the Agent", async ({
    page,
    browser,
    request,
  }) => {
    test.setTimeout(300_000);
    // channels.md §7, whole: the app asks, its person adds a file on the page
    // the app was given a link to, the Agent reads that file and answers, and
    // the conversation goes on from either side.
    const login = await request.post(`${API}/auth/login`, { data: OWNER });
    const headers = { Authorization: `Bearer ${(await login.json()).token}` };
    const agents = await (await request.get(`${API}/agents`, { headers })).json();
    const octo = agents.find((a: { name: string }) => a.name === "Octo");
    const made = await request.post(`${API}/channels`, {
      headers,
      data: { name: "Personal", agents: [octo.id] },
    });
    expect(made.ok(), await made.text()).toBeTruthy();

    const app = new OutsideApp("Claude");
    await app.register();
    const back = app.catchAnswer(page);
    await page.goto(app.authorizeUrl());
    await page.locator("#username").fill(OWNER.username);
    await page.locator("#password").fill(OWNER.password);
    await page.locator("button.btn-login").click();
    await page.getByRole("button", { name: "Allow" }).click();
    await app.exchange(await back);

    const asked = await app.call("ask_agent", {
      message:
        "The attached file holds one code word. Read it and reply with that word alone.",
      attach: true,
    });
    const conversation = /conversation: (\S+)/.exec(asked)?.[1] ?? "";
    expect(conversation).not.toBe("");
    const link = /https?:\S+/.exec(asked)?.[0] ?? "";

    const phone = await browser.newContext(devices["iPhone 13"]);
    const drop = await phone.newPage();
    await drop.goto(link);
    await drop.locator("#files").setInputFiles({
      name: "word.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("The code word is HERON-58213.\n"),
    });
    await drop.getByRole("button", { name: "Send" }).tap();
    await expect(drop.getByRole("heading", { name: "Sent" })).toBeVisible();
    await drop.reload();
    await expect(drop.getByRole("heading")).toHaveText("This link is finished");
    await phone.close();

    /** As an assistant does it: ask again until there is an answer. */
    const answer = async (said: string) => {
      for (let n = 0; n < 4 && /state: working/.test(said); n += 1) {
        said = await app.call("check", { conversation });
      }
      return said;
    };
    const first = await answer(await app.call("check", { conversation }));
    expect(first).toContain("HERON-58213");
    expect(first).toContain("state: done");

    // It remembers: the same conversation, not a new one.
    const second = await answer(
      await app.call("ask_agent", {
        conversation,
        message: "Reply with only the five digits of that code word.",
      })
    );
    expect(second).toContain("58213");
    expect(second).not.toContain("HERON");

    // And it is an ordinary conversation in Octopus, opened by a link. It is
    // finished, so it has been put away; the link opens it all the same.
    let session: { id: string } | undefined;
    await expect
      .poll(async () => {
        const all = await (
          await request.get(`${API}/sessions?include_archived=true`, { headers })
        ).json();
        session = all.find((s: { origin: string }) => s.origin === "channel");
        return session !== undefined;
      })
      .toBe(true);
    await page.goto(`/?session=${session?.id}`);
    await expect(page.locator(".msg-assistant .msg-content").last()).toContainText("58213");
    await expect(page).toHaveURL(/\/$/);
  });
});

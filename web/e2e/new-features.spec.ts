import * as http from "node:http";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test, expect, type Page, type APIRequestContext } from "@playwright/test";
import { addOctoSession } from "./agentMenu";
import { startedBgChip } from "./bgChip";
import { E2E_SERVER } from "../playwright.config";

const TOKEN = "changeme";
const SERVER_URL = `${E2E_SERVER}`;
const API = `${SERVER_URL}/api`;


const OWNED_NAMES = new Set([
  "Credential Swap",
  "Schedule UI Test",
  "Schedule Cmd Test",
  "Waiting Hint Yes",
  "Waiting Hint No",
  "Virtuoso Long Session",
  "Queue Test",
  "Interrupt Test",
  "Asked Question",
  "Real Q Session",
  "Resume Session",
  "Bad Cred Session",
  "Webhook Fire Probe",
  "Archive Probe",
  "Archive Probe Two",
  "Attachment Picker Test",
  "Attachment History Test",
  "Attachment Preview Test",
  "Viewer Showme Test",
  "Q Re-render A",
  "Q Re-render B",
  "Q Interrupt Recovery",
  "Q Auto Answer",
  "Reset Slash Cmd",
  "Agent Label Probe",
  "Slash Menu Probe",
  "Bg Run E2E",
  "Bg Spill Pipeline",
  "Bg Idle Watchdog",
]);
// Names a test makes its own per run (`<prefix> <timestamp>`), so a repeated
// run opens its own conversation; swept by prefix.
const OWNED_PREFIXES = ["Windowed Transcript "];

test.afterAll(async ({ request }) => {
  try {
    const res = await request.get(`${API}/sessions`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
      timeout: 5_000,
    });
    if (res.ok()) {
      const sessions: { id: string; name: string }[] = await res.json();
      for (const s of sessions) {
        if (!OWNED_NAMES.has(s.name) && !OWNED_PREFIXES.some((p) => s.name.startsWith(p))) continue;
        await request
          .delete(`${API}/sessions/${s.id}`, {
            headers: { Authorization: `Bearer ${TOKEN}` },
            timeout: 3_000,
          })
          .catch(() => {});
      }
    }
  } catch {
    // best-effort
  }
});

async function login(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".agent-list-header")).toBeVisible();
  // Messages are sent over the WebSocket, and the client drops a send when
  // the socket isn't OPEN yet. Under load the connect can lag the first
  // render by a second or two, so a test that types immediately after login
  // would silently lose its prompt and then time out waiting for a turn that
  // never started. Wait for the header's connected indicator first.
  await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
  // Sessions live behind a folded agent row; open the default
  // agent's rail so they're reachable.
  await openSessionRail(page);
}

/** Open an agent's session rail. Every agent's session list starts folded
 * (SidebarAgents keeps the fold state empty on load and never unfolds by
 * itself), so reaching a session means clicking its agent first — exactly
 * what a user does. Idempotent: a rail that's already open is left open. */
async function openSessionRail(page: Page, agentName = "Octo") {
  const row = page.locator(".agent-item", { hasText: agentName });
  await expect(row).toBeVisible();
  if ((await row.locator(".agent-fold.rotate-90").count()) === 0) {
    await row.click();
    await expect(row.locator(".agent-fold.rotate-90")).toBeVisible();
  }
}

async function createSessionApi(
  request: APIRequestContext,
  name: string
): Promise<{ id: string }> {
  const res = await request.post(`${API}/sessions`, {
    headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
    data: { name, working_dir: "/tmp" },
  });
  expect(res.ok()).toBeTruthy();
  return res.json();
}

async function importSessionApi(
  request: APIRequestContext,
  name: string,
  messages: Record<string, unknown>[]
): Promise<{ id: string }> {
  const res = await request.post(`${API}/sessions/import`, {
    headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
    data: { name, working_dir: "/tmp", messages },
  });
  expect(res.ok()).toBeTruthy();
  return res.json();
}

// ---------------------------------------------------------------------------
// Scheduled Tasks UI
// ---------------------------------------------------------------------------

test.describe("Scheduled Tasks UI @llm", () => {
  test("the Schedules section opens the all-agents overview", async ({
    page,
  }) => {
    await login(page);
    // The MANAGE group carries the summary row; clicking it opens the page.
    await expect(page.locator(".manage-section")).toBeVisible();
    await expect(page.locator(".btn-manage-schedules")).toContainText("Schedules");

    await page.locator(".btn-manage-schedules").click();
    await expect(page.locator(".schedules-page")).toBeVisible();
    await expect(page.locator(".schedules-page .page-header")).toContainText(
      "Schedules"
    );
  });

  test("/schedule command creates a schedule shown in the overview; toggle + delete", async ({
    page,
    request,
  }) => {
    await createSessionApi(request, "Schedule Cmd Test");
    await login(page);

    // Activate the session so the chat input is available.
    await page
      .locator(".session-item .session-name", { hasText: "Schedule Cmd Test" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText(
      "Schedule Cmd Test"
    );

    // Run the command (45m = 2700s — well above the run window; won't fire).
    const PROMPT = "e2e schedule command probe";
    await page
      .locator(".chat-input-bar textarea")
      .fill(`/schedule 45m ${PROMPT}`);
    await page.locator("button.btn-send").click();

    // A confirmation notice renders in chat (not attributed to You/Claude).
    // The /schedule command flows through schedule_ai's parse — even the
    // rigid fast-path takes a moment under load, and the UI transitions
    // "📅 Scheduling…" → "📅 Scheduled …" once parsed. Default 5s expect
    // timeout caught that mid-transition under heavy parallel load; 15s
    // is comfortably above the observed worst case.
    // Both notices live in the transcript once the parse lands ("📅
    // Scheduling…" then "📅 Scheduled …"), so a bare `.msg-notice` locator is
    // a strict-mode violation. Assert on the LAST notice — the outcome.
    await expect(page.locator(".msg-notice").last()).toContainText("Scheduled", {
      timeout: 15000,
    });

    // Open the overview and find our schedule (scope by its unique prompt).
    await page.locator(".btn-manage-schedules").click();
    await expect(page.locator(".schedules-page")).toBeVisible();
    const row = page.locator(".schedules-page .schedule-item", {
      hasText: PROMPT,
    });
    await expect(row).toHaveCount(1);
    await expect(row.locator(".schedule-name")).toHaveText(PROMPT);
    await expect(row.locator(".schedule-interval")).toContainText("45m");
    await expect(row.locator(".btn-toggle")).toHaveClass(/on/);

    // Toggle disabled.
    await row.locator(".btn-toggle").click();
    await expect(row.locator(".btn-toggle")).toHaveClass(/off/);
    await expect(row).toHaveClass(/disabled/);

    // Delete it — the row leaves the overview. Deleting a schedule confirms
    // first, so accept the prompt.
    page.once("dialog", (d) => d.accept());
    await row.locator(".btn-delete").click();
    await expect(
      page.locator(".schedules-page .schedule-item", { hasText: PROMPT })
    ).toHaveCount(0);
  });

  test("an agent sets a schedule for itself and the sidebar updates live", async ({
    page,
    request,
  }) => {
    // The whole point of the schedule MCP tool (schedule-tool.md): the user
    // asks for something recurring in chat, and the agent arranges it —
    // no /schedule command, no visit to the Schedules page.
    await createSessionApi(request, "Agent Schedule Test");
    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Agent Schedule Test" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText(
      "Agent Schedule Test"
    );

    const summary = page.locator(".btn-manage-schedules .manage-summary");
    const before = Number((await summary.innerText()).trim().split(" ")[0]) || 0;

    // A single token the model will copy verbatim into the schedule's prompt,
    // so the row is findable however it words the rest.
    const TASK = "e2e-agent-schedule-probe";
    await page
      .locator(".chat-input-bar textarea")
      .fill(
        `Using your Octopus schedule tool, set yourself a schedule that runs ` +
          `every 90 minutes with the task "${TASK}". Don't touch the system ` +
          `crontab. Reply with the schedule id when it's set.`
      );
    await page.locator("button.btn-send").click();

    // The count moves while we are still in the chat view — the server
    // broadcast the change and this tab refetched, with no reload and no
    // navigation (schedule-tool.md §6).
    await expect(summary).toContainText(String(before + 1), {
      timeout: 120_000,
    });
    await expect(page.locator(".chat-header .status-idle")).toBeVisible({
      timeout: 120_000,
    });

    await page.locator(".btn-manage-schedules").click();
    const agentRow = page.locator(".schedules-page .schedule-item", {
      hasText: TASK,
    });
    await expect(agentRow).toHaveCount(1);
    await expect(agentRow.locator(".schedule-interval")).toContainText("90m");

    page.once("dialog", (d) => d.accept());
    await agentRow.locator(".btn-delete").click();
    await expect(
      page.locator(".schedules-page .schedule-item", { hasText: TASK })
    ).toHaveCount(0);
  });
});

// ---------------------------------------------------------------------------
// Virtualized chat (react-virtuoso)
// ---------------------------------------------------------------------------

test.describe("Windowed transcript", () => {
  // A transcript arrives as its most recent 100 messages (`MESSAGE_WINDOW`),
  // and pages back from there (polish-2026-09.md §4 B2, chat-scroll.md §7). The
  // two things that go wrong are invisible in a unit test: the view jumping
  // when older messages are prepended, and a message rendered twice across
  // the seam. Both are asserted here, in a real browser, against a
  // 160-message session — 100 in the window, 60 behind it.
  const TOTAL = 160;
  const WINDOW = 100;
  const BOUNDARY = `msg-${TOTAL - WINDOW}`; // the oldest message the open returns

  test("opens at the newest, pages back without jumping or duplicating", async ({
    page,
    request,
  }) => {
    // A name of its own per run, so a repeated run opens its own conversation.
    const name = `Windowed Transcript ${Date.now()}`;
    await importSessionApi(
      request,
      name,
      Array.from({ length: TOTAL }, (_, i) => ({
        role: "user",
        type: "text",
        content: `msg-${i}`,
      }))
    );
    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: name })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText(name);

    // It opens where the conversation left off, not at its beginning — at
    // the bottom, not merely with the last message somewhere on screen.
    await expect(
      page.getByText(`msg-${TOTAL - 1}`, { exact: true })
    ).toBeVisible();
    await expect
      .poll(() =>
        page.locator(".chat-messages").evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight)
      )
      .toBeLessThanOrEqual(2);

    // Anchored, a scroll that is not the reader's — the list correcting an
    // estimate does exactly this, a few px at a time — is put back at the
    // bottom (chat-scroll.md §3.1). Forced here, so it is not left to whether
    // this run's measurements happen to produce one.
    await page
      .locator(".chat-messages")
      .evaluate((el) => { el.scrollTop -= 40; });
    await expect
      .poll(() =>
        page.locator(".chat-messages").evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight)
      )
      .toBeLessThanOrEqual(2);

    // Reaching the top is what asks for more, so go there — the way a reader
    // does. A bare `scrollTop = 0` is not the reader's scroll, and the view
    // stays anchored to the bottom through it (chat-scroll.md §3.2).
    const scroller = page.locator(".chat-messages");
    // On screen, not merely rendered: the list renders 400px past each edge
    // (`increaseViewportBy`), and Playwright's "visible" is true for any of it.
    const onScreen = (target: string) =>
      page.getByText(target, { exact: true }).evaluateAll((els) => {
        const box = document.querySelector(".chat-messages")!.getBoundingClientRect();
        return els.some((e) => {
          const r = e.getBoundingClientRect();
          return r.height > 0 && r.top >= box.top && r.bottom <= box.bottom;
        });
      });
    // Wheel until `target` is on screen, then stop: once a page is prepended
    // the view holds still by moving `scrollTop` down, so "until scrollTop is
    // 0" would wheel straight past the message this is about.
    const wheelUntil = async (target: string) => {
      await scroller.hover();
      // Small steps: a large one jumps clean over the message once a page has
      // been prepended above it.
      for (let i = 0; i < 200 && !(await onScreen(target)); i++) {
        await page.mouse.wheel(0, -300);
        await page.waitForTimeout(60);
      }
    };
    await wheelUntil(BOUNDARY);
    expect(await onScreen(BOUNDARY)).toBe(true);
    // With the oldest loaded message on screen, the top is at most a header
    // away; the reader covers that. Only while the page is still to come: it
    // may already have landed (the top was reached on the way here), and then
    // a step scrolls up into the prepended messages — the reader moving the
    // view, which is not what this asserts. Capped, so the page landing
    // between this look and the wheel moves the view by a header's height at
    // most, and the message stays on screen.
    const remaining = await scroller.evaluate((el) =>
      document.querySelector(".chat-older-notice") ? Math.min(el.scrollTop, 100) : 0
    );
    if (remaining > 0) await page.mouse.wheel(0, -remaining);

    // Reaching the top starts the fetch; the notice at the top of the list is
    // the only sign anything is missing, and it goes away when nothing is. Not
    // asserted as *present* first: the fetch can outrun the assertion, and a
    // test that depends on losing that race is not a test.
    await expect(page.locator(".chat-older-notice")).toHaveCount(0, {
      timeout: 15_000,
    });

    // The message that was on screen is still on screen: prepending 60 items
    // must not move the view (this is what `firstItemIndex` buys). Polled:
    // the frame the notice goes in can precede the one the list lays out in.
    await expect.poll(() => onScreen(BOUNDARY)).toBe(true);
    // And it is there exactly once — the seam is where a duplicate would land.
    expect(await page.getByText(BOUNDARY, { exact: true }).count()).toBe(1);

    // The real top is now reachable, and the first message is the first one.
    await wheelUntil("msg-0");
    expect(await onScreen("msg-0")).toBe(true);
    expect(await page.getByText("msg-0", { exact: true }).count()).toBe(1);
  });
});

// ---------------------------------------------------------------------------
// Streamed assistant text (inline-steering.md §4 S1)
// ---------------------------------------------------------------------------

test.describe("Streaming assistant text @llm", () => {
  test.describe.configure({ timeout: 180_000 });

  test("text is delivered while the turn is still running, then replaced once", async ({
    page,
    request,
  }) => {
    await createSessionApi(request, "Streaming Test");

    // Assert on the wire, not on a render race: any multi-token answer emits
    // `assistant_delta` frames, and the contract is that they arrive BEFORE
    // the completed `assistant_text` block. Watching the DOM for a partial
    // paint would be timing-dependent on how fast the model writes.
    const deltas: number[] = [];
    let finalAt: number | null = null;
    const t0 = Date.now();
    page.on("websocket", (ws) =>
      ws.on("framereceived", (f) => {
        try {
          const d = JSON.parse(f.payload.toString()) as Record<string, unknown>;
          if (d.type === "assistant_delta") deltas.push(Date.now() - t0);
          if (d.type === "assistant_text" && finalAt === null) {
            finalAt = Date.now() - t0;
          }
        } catch {
          /* non-JSON frame */
        }
      })
    );

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Streaming Test" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText(
      "Streaming Test"
    );

    const input = page.locator(".chat-input-bar textarea");
    await input.fill(
      "Write about 150 words on why the sea is salty. Prose only, no tools."
    );
    await page.locator("button.btn-send").click();

    // Wait for the turn to finish: its completed block first, then idle. The
    // status alone is no signal — it still reads "idle" from before the send
    // until the server's `status: running` frame lands, so waiting on it
    // straight after the click could pass before the turn had begun, and did
    // whenever that frame was slower than Playwright's first check.
    await expect.poll(() => finalAt, { timeout: 150_000 }).not.toBeNull();
    await expect(page.locator(".session-item.active .session-status")).toHaveText(
      "idle",
      { timeout: 150_000 }
    );

    expect(deltas.length).toBeGreaterThan(0);
    expect(finalAt).not.toBeNull();
    // The whole point: something was on screen before the block completed.
    expect(deltas[0]).toBeLessThan(finalAt as number);

    // The buffer is transient — it must not survive the completed block, or
    // the answer would render twice.
    await expect(page.locator('[data-testid="streaming-text"]')).toHaveCount(0);
    await expect(page.locator(".msg-streaming")).toHaveCount(0);
  });
});

// ---------------------------------------------------------------------------
// Inline steering (inline-steering.md §8)
// ---------------------------------------------------------------------------

test.describe("Inline steering @llm", () => {
  test.describe.configure({ timeout: 180_000 });

  test("a message typed mid-turn reaches the running agent and redirects it", async ({
    page,
    request,
  }) => {
    await createSessionApi(request, "Steer Test");
    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Steer Test" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText(
      "Steer Test"
    );

    const input = page.locator(".chat-input-bar textarea");
    // Sequential tool calls: the CLI delivers a steer at the next tool-result
    // boundary, so the turn needs boundaries to land on.
    await input.fill(
      "Use the Bash tool to run these ONE AT A TIME, reporting after each: " +
        "`sleep 4; echo STEP1`, `sleep 4; echo STEP2`, `sleep 4; echo STEP3`, " +
        "`sleep 4; echo STEP4`. Do all four, then summarise."
    );
    await page.locator("button.btn-send").click();

    // Wait until it's genuinely working, then steer.
    await expect(page.locator(".session-item.active .session-status")).toHaveText(
      "running",
      { timeout: 30_000 }
    );
    await page.waitForTimeout(5_000);
    await input.fill(
      "CHANGE OF PLAN: stop after the current command. Run no more sleeps. " +
        "Reply with exactly: HALTED"
    );
    await page.locator("button.btn-send").click();

    // It went INTO the turn, not into the queue.
    await expect(page.locator(".msg-steered-marker").last()).toContainText(
      "sent to the running turn",
      { timeout: 20_000 }
    );

    await expect(page.locator(".session-item.active .session-status")).toHaveText(
      "idle",
      { timeout: 150_000 }
    );

    // The agent obeyed mid-flight. Count the Bash calls it actually made
    // rather than searching the transcript for "STEP4" — the prompt itself
    // names all four steps, so the text is there whether or not they ran.
    const transcript = (await page.locator(".chat-messages").textContent()) ?? "";
    expect(transcript).toContain("HALTED");
    const bashCalls = await page
      .locator(".msg-tool .tool-name", { hasText: "Bash" })
      .count();
    expect(bashCalls).toBeLessThan(4);
  });
});

// ---------------------------------------------------------------------------
// Message queue + interrupt
// ---------------------------------------------------------------------------

test.describe("Message Queue & Interrupt @llm", () => {
  // Real Claude turns — give them time. Queue scenarios run two turns.
  test.describe.configure({ timeout: 180_000 });

  test("a message with an attachment queues while running, then fires as its own turn", async ({
    page,
    request,
  }) => {
    const { id: sessionId } = await createSessionApi(request, "Queue Test");

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Queue Test" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Queue Test");

    const input = page.locator(".chat-input-bar textarea");

    // First message — force tool use with sleeps so the CLI-direct path
    // is genuinely still running when we send the queued message. A plain
    // text prompt completes too fast to reliably catch with Playwright.
    await input.fill(
      "Use the Bash tool to run `sleep 4`, then `sleep 4` again, " +
      "then say: 100 * 200 = 20000"
    );
    await page.locator("button.btn-send").click();

    // Wait for the run to start. The first turn cold-starts a real `claude`
    // process; under full-suite parallel load (several workers each spawning
    // claude) that can take well over 15s, so allow generous headroom — the
    // describe budget is 180s.
    await expect(
      page.locator(".status-badge.status-running")
    ).toBeVisible({ timeout: 60_000 });

    // On a steerable backend a mid-turn message goes INTO the turn, so the
    // button says so. (Inline steering has its own test; this one is about
    // the path that still queues.)
    await expect(page.locator("button.btn-send")).toHaveAttribute(
      "aria-label",
      "Send to running turn"
    );

    // Attach a file: the frame channel carries text only, so a message with
    // an attachment always queues and runs as its own turn. The label follows
    // the real behaviour rather than promising one thing and doing another.
    const chooser = page.waitForEvent("filechooser");
    await page.locator(".btn-attach").click();
    await (await chooser).setFiles({
      name: "note.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("just a note"),
    });
    await expect(
      page.locator(".chat-attachment-chips .attachment-pending")
    ).toHaveCount(1);
    await expect(page.locator("button.btn-send")).toHaveAttribute(
      "aria-label",
      "Queue message"
    );

    await input.fill("And what is 50 * 50? Reply with just the number.");
    await page.locator("button.btn-send").click();

    // Queue list should show one pending message
    await expect(page.locator(".queue-list")).toBeVisible();
    await expect(page.locator(".queue-item")).toHaveCount(1);
    await expect(page.locator(".queue-item .queue-content")).toContainText(
      "50 * 50"
    );

    // Wait for both runs to finish (two result badges)
    await expect(page.locator(".result-badge")).toHaveCount(2, {
      timeout: 120_000,
    });

    // Queue is drained
    await expect(page.locator(".queue-item")).toHaveCount(0);

    // Both user messages should be persisted in the session. The chat
    // is virtualized (react-virtuoso unmounts items beyond a few hundred
    // pixels of overscan) and `followOutput="smooth"` parks us at the
    // bottom — so the first user message is reliably unmounted by the
    // time both turns finish. Verify the truth (DB) instead of the
    // rendered window.
    const detailRes = await request.get(`${API}/sessions/${sessionId}`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
    expect(detailRes.ok()).toBeTruthy();
    const detail = await detailRes.json();
    const userMessages = (
      detail.messages as { role: string; content: unknown }[]
    )
      .filter((m) => m.role === "user")
      .map((m) => (typeof m.content === "string" ? m.content : ""))
      // The model may legitimately route the `sleep` commands through
      // `octox bg run` (the Octopus system prompt tells it to use it for
      // sleeps). When that bg task finishes it injects a *synthesized*
      // `[bg-task-result]` user-role message — not user-typed input — so
      // exclude it from the typed-prompt count to keep this deterministic.
      .filter((c) => !c.includes("[bg-task-result]"));
    expect(userMessages.length).toBe(2);
    expect(userMessages[0]).toContain("100 * 200");
    expect(userMessages[1]).toContain("50 * 50");
  });

  test("Esc key interrupts the current turn", async ({ page, request }) => {
    await createSessionApi(request, "Interrupt Test");

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Interrupt Test" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Interrupt Test");

    const input = page.locator(".chat-input-bar textarea");

    // Force a genuinely long-running tool call. We previously asked the
    // model for three separate `sleep 3` invocations, but Claude tends to
    // collapse those into a single `sleep 3 && sleep 3 && sleep 3` Bash
    // call that finishes before Playwright presses Esc. A single explicit
    // `sleep 30` gives us a wide window regardless of how the model
    // chooses to compose tool calls.
    await input.fill(
      "Use the Bash tool to run exactly: sleep 30. Then say done."
    );
    await page.locator("button.btn-send").click();

    // Wait for the run to start, then press Esc immediately — no extra
    // settling delay so we don't race the model into finishing.
    await expect(
      page.locator(".status-badge.status-running")
    ).toBeVisible({ timeout: 15_000 });
    await page.keyboard.press("Escape");

    // The interrupt should land an error marker in the chat
    await expect(page.locator(".msg-error .msg-content")).toContainText(
      "interrupted by user",
      { timeout: 10_000 }
    );

    // Status returns to idle
    await expect(page.locator(".status-badge.status-idle")).toBeVisible({
      timeout: 10_000,
    });
  });
});

test.describe("Virtualized Chat", () => {
  test("renders long conversation through the Virtuoso scroller and pins to bottom", async ({
    page,
    request,
  }) => {
    const PAIRS = 60; // 120 messages total
    const messages: { role: string; type: string; content: string }[] = [];
    for (let i = 0; i < PAIRS; i++) {
      messages.push({ role: "user", type: "text", content: `user-${i}` });
      messages.push({
        role: "assistant",
        type: "text",
        content: `assistant-${i}`,
      });
    }

    await importSessionApi(request, "Virtuoso Long Session", messages);

    await login(page);
    await page
      .locator(".session-item .session-name", {
        hasText: "Virtuoso Long Session",
      })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText(
      "Virtuoso Long Session"
    );

    // Virtuoso decorates its scroller container with this attribute
    await expect(page.locator("[data-virtuoso-scroller]")).toBeVisible();

    // The bottom item is rendered, and the view is at the bottom — not merely
    // showing it from the middle of the screen (chat-scroll.md §9).
    await expect(
      page.locator(".msg-assistant .msg-content").last()
    ).toContainText(`assistant-${PAIRS - 1}`);
    await expect
      .poll(() =>
        page.locator(".chat-messages").evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight)
      )
      .toBeLessThanOrEqual(2);

    // Virtualization: rendered .msg count should be far less than 2*PAIRS.
    // (Virtuoso only mounts visible items + a viewport buffer.)
    const rendered = await page.locator(".chat-messages .msg").count();
    expect(rendered).toBeGreaterThan(0);
    expect(rendered).toBeLessThan(2 * PAIRS);
  });
});

// ---------------------------------------------------------------------------
// AskUserQuestion rendering
// ---------------------------------------------------------------------------
//
// The interactive form path (broadcast → form → answer → resume) is covered
// by backend unit tests in tests/test_session_manager.py since triggering a
// real SDK AskUserQuestion call from Playwright would require a live agent.
// This e2e covers the rendering of a question that exists in chat history.

// ---------------------------------------------------------------------------
// Credentials Panel
// ---------------------------------------------------------------------------

test.describe("Credentials Panel", () => {
  // Clean up credentials our test creates so we don't pollute later runs.
  const ownedLabels = new Set(["E2E Cred", "E2E Cred Renamed"]);

  test.afterAll(async ({ request }) => {
    try {
      const res = await request.get(`${API}/credentials`, {
        headers: { Authorization: `Bearer ${TOKEN}` },
        timeout: 5_000,
      });
      if (!res.ok()) return;
      const items: { id: string; label: string }[] = await res.json();
      for (const i of items) {
        if (!ownedLabels.has(i.label)) continue;
        await request
          .delete(`${API}/credentials/${i.id}`, {
            headers: { Authorization: `Bearer ${TOKEN}` },
            timeout: 3_000,
          })
          .catch(() => {});
      }
    } catch {
      // best-effort
    }
  });

  test("delete a credential via the sidebar", async ({ page, request }) => {
    // Seed via API — the UI's only add path is OAuth, which can't run
    // in the test env. Deletion is the in-UI path we verify here.
    const res = await request.post(`${API}/credentials`, {
      headers: {
        Authorization: `Bearer ${TOKEN}`,
        "Content-Type": "application/json",
      },
      data: {
        backend: "claude-code",
        label: "E2E Cred",
        auth_type: "api_key",
        secret: "sk-e2e-test-key",
      },
    });
    expect(res.ok()).toBeTruthy();

    await login(page);

    await page.locator(".btn-manage-harness").click();
    await expect(page.locator(".harness-page .page-header")).toContainText(
      "Engines"
    );

    const item = page.locator(".credential-item", { hasText: "E2E Cred" });
    await expect(item).toBeVisible();
    await expect(
      item.locator(".credential-badge.backend-claude-code")
    ).toBeVisible();
    // The card spells the engine + auth out in full now, instead of badges.
    await expect(item).toContainText("Claude Code");
    await expect(item).toContainText("API key");

    // Delete it via the UI
    await item.locator(".btn-delete").click();
    await expect(
      page.locator(".credential-item", { hasText: "E2E Cred" })
    ).toHaveCount(0);
  });

  test("sign-in starts OAuth flow and exposes the device URL", async ({
    page,
  }) => {
    // We can't reach the real Anthropic endpoint from this test, but we
    // CAN intercept the /oauth/start call to verify the UI wires up the
    // returned URL correctly. The "Bug ZodError" e2e already exercises
    // the end-to-end OAuth flow against the live network on the user's
    // verification pass (OAuth-7).
    await page.route("**/api/credentials/oauth/start", (route) => {
      route.fulfill({
        status: 201,
        contentType: "application/json",
        body: JSON.stringify({
          login_id: "intercepted-login",
          device_url:
            "https://claude.ai/oauth/authorize?client_id=test&state=abc",
        }),
      });
    });
    await page.route("**/api/credentials/oauth/cancel", (route) => {
      route.fulfill({ status: 204, body: "" });
    });

    await login(page);
    // Click the "+" button in the Harness section header, then pick Claude
    // Code in the backend chooser.
    await page.locator(".btn-manage-harness").click();
    await page.locator(".btn-credential-add").first().click();
    await page.locator(".btn-choose-claude-code").click();

    // The sign-in dialog opens
    const dialog = page.locator('[role="dialog"]', {
      hasText: "Sign in with Claude Code",
    });
    await expect(dialog).toBeVisible();

    // The device URL appears as a clickable link with the OAuth URL
    const urlLink = dialog.locator(".credential-device-url");
    await expect(urlLink).toBeVisible();
    await expect(urlLink).toContainText("claude.ai/oauth/authorize");
    await expect(urlLink).toHaveAttribute("target", "_blank");

    // Step-2 inputs appear inside the dialog
    await expect(dialog.locator("#cred-label")).toBeVisible();
    await expect(dialog.locator("#cred-code")).toBeVisible();

    // Cancel closes the dialog
    await dialog.locator("button", { hasText: "Cancel" }).click();
    await expect(dialog).toHaveCount(0);
  });

  test("sign-in with Codex shows the device code and completes", async ({
    page,
  }) => {
    // Mock the codex device-auth endpoints so the test is deterministic and
    // needs neither the codex CLI nor a ChatGPT account. The backend logic is
    // covered by tests/test_codex_login.py against a fake CLI.
    // start is non-blocking → returns just a login_id; the URL+code and then
    // success arrive via status polls.
    await page.route("**/api/credentials/codex/start", (route) => {
      route.fulfill({
        status: 201,
        contentType: "application/json",
        body: JSON.stringify({ login_id: "codex-login" }),
      });
    });
    let polls = 0;
    await page.route("**/api/credentials/codex/codex-login/status", (route) => {
      polls += 1;
      const device = {
        verification_url: "https://auth.openai.com/codex/device",
        user_code: "TEST-CODE9",
      };
      const body =
        polls === 1
          ? { state: "pending", ...device }
          : {
              state: "success",
              ...device,
              credential: {
                id: "codex-cred-1",
                backend: "codex",
                label: "ChatGPT E2E",
                auth_type: "oauth",
                created_at: "2026-05-22T00:00:00Z",
              },
            };
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(body),
      });
    });

    await login(page);
    await page.locator(".btn-manage-harness").click();
    await page.locator(".btn-credential-add").first().click();

    // Pick Codex in the chooser, name it, continue.
    await page.locator(".btn-choose-codex").click();
    const dialog = page.locator('[role="dialog"]', {
      hasText: "Sign in with Codex",
    });
    await expect(dialog).toBeVisible();
    await dialog.locator("#device-label").fill("ChatGPT E2E");
    await dialog.locator(".btn-device-start").click();

    // The device URL + one-time code render.
    await expect(dialog.locator(".device-url")).toContainText(
      "auth.openai.com/codex/device"
    );
    await expect(dialog.locator(".device-user-code")).toContainText("TEST-CODE9");

    // Polling reports success → dialog closes and the credential appears,
    // badged as Codex.
    await expect(dialog).toHaveCount(0, { timeout: 6000 });
    const item = page.locator(".credential-item", { hasText: "ChatGPT E2E" });
    await expect(item).toBeVisible();
    await expect(item.locator(".credential-badge.backend-codex")).toBeVisible();
    await expect(item).toContainText("Codex");
  });

  test("sign-in with Antigravity pastes the code back and keeps a directory", async ({
    page,
  }) => {
    // agy holds the token itself, in the credential's own home: the dialog
    // says so, and the paste-back flow is the redirect one. The backend side
    // is tests/test_antigravity_login.py against a fake agy.
    let started: Record<string, unknown> | null = null;
    let completed: Record<string, unknown> | null = null;
    await page.route("**/api/credentials/oauth/start", async (route) => {
      started = route.request().postDataJSON();
      await route.fulfill({
        status: 201,
        contentType: "application/json",
        body: JSON.stringify({
          login_id: "agy-login",
          device_url:
            "https://accounts.google.com/o/oauth2/v2/auth?client_id=test&state=abc",
        }),
      });
    });
    await page.route("**/api/credentials/oauth/complete", async (route) => {
      completed = route.request().postDataJSON();
      await route.fulfill({
        status: 201,
        contentType: "application/json",
        body: JSON.stringify({
          id: "agy-cred-1",
          backend: "antigravity",
          label: "Google E2E",
          auth_type: "oauth",
          created_at: "2026-12-09T00:00:00Z",
        }),
      });
    });

    await login(page);
    await page.locator(".btn-manage-harness").click();
    await page.locator(".btn-credential-add").first().click();
    await page.locator(".btn-choose-antigravity").click();

    const dialog = page.locator('[role="dialog"]', {
      hasText: "Sign in with Antigravity",
    });
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText("Octopus never holds the token");
    await expect(dialog.locator(".credential-device-url")).toContainText(
      "accounts.google.com"
    );
    expect(started).toMatchObject({ backend: "antigravity" });

    await dialog.locator("#cred-label").fill("Google E2E");
    await dialog.locator("#cred-code").fill("4/0AbCdEf");
    await dialog.locator(".btn-cred-submit").click();

    await expect(dialog).toHaveCount(0);
    expect(completed).toMatchObject({ login_id: "agy-login", code: "4/0AbCdEf" });
    const item = page.locator(".credential-item", { hasText: "Google E2E" });
    await expect(item).toBeVisible();
    await expect(item.locator(".credential-badge.backend-antigravity")).toBeVisible();
    await expect(item).toContainText("Antigravity");
  });

  test("an outdated CLI is updated by handing the release to an agent", async ({
    page,
    request,
  }) => {
    // harness-errors.md §5.1: the operator sees the newer release and an
    // Update that installs nothing — it opens a session of the chosen agent's
    // that releases the new pin. Which versions this host has is not under
    // test, so the check's answer is set; the release session is a real one,
    // so opening it is. What the server asks the agent is
    // tests/test_cli_updates.py.
    const headers = { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" };
    const agents = (await (await request.get(`${API}/agents`, { headers })).json()) as {
      id: string;
      name: string;
    }[];
    const octo = agents.find((a) => a.name === "Octo")!;
    const made = await request.post(`${API}/sessions`, {
      headers,
      data: { name: "Update Claude Code to 9.9.9", agent_id: octo.id },
    });
    expect(made.ok(), await made.text()).toBeTruthy();
    const session = await made.json();

    await page.route("**/api/backends", async (route) => {
      const real = await (await route.fetch()).json();
      real.health = {
        ...real.health,
        "claude-code": {
          backend: "claude-code",
          status: "outdated",
          version: "9.9.8",
          latest: "9.9.9",
          path: "/opt/node/bin/claude",
          detail: "claude 9.9.8 is installed; 9.9.9 is the current release",
          checked_at: "2026-12-09T00:00:00+00:00",
        },
      };
      await route.fulfill({ json: real });
    });
    let asked: Record<string, unknown> | null = null;
    await page.route("**/api/backends/claude-code/update", async (route) => {
      asked = route.request().postDataJSON();
      await route.fulfill({ status: 201, json: { session, created: true } });
    });

    try {
      await login(page);
      await page.locator(".btn-manage-harness").click();
      const row = page.locator(".cli-health-row.cli-claude-code");
      await expect(row).toContainText("9.9.8 → 9.9.9");
      await row.locator(".btn-cli-update").click();
      await expect(row.locator(".cli-update")).toContainText("staging first");
      await row.locator(".cli-update-agent").selectOption({ label: "Octo" });
      await row.locator(".btn-cli-update-start").click();

      await expect(page.locator(".chat-header .crumb-current")).toHaveText(
        "Update Claude Code to 9.9.9"
      );
      expect(asked).toEqual({ agent_id: octo.id });
    } finally {
      await request.delete(`${API}/sessions/${session.id}`, { headers });
    }
  });

  test("create-session form shows credential selector when credentials exist", async ({
    page,
    request,
  }) => {
    // Seed one via API so the selector has something to show.
    const res = await request.post(`${API}/credentials`, {
      headers: {
        Authorization: `Bearer ${TOKEN}`,
        "Content-Type": "application/json",
      },
      data: {
        backend: "claude-code",
        label: "E2E Cred Renamed",
        auth_type: "api_key",
        secret: "sk-e2e-2",
      },
    });
    expect(res.ok()).toBeTruthy();

    await login(page);

    // Open the inline create row via the default agent's "+" button, then
    // unfold the overrides — a session inherits the agent's engine and
    // credential unless you say otherwise, so they're one click in.
    await addOctoSession(page);
    await page.locator(".btn-session-advanced").click();

    const selector = page.locator(".session-credential-select");
    await expect(selector).toBeVisible();
    await expect(selector.locator("option")).toContainText([
      "Agent's credential",
      "E2E Cred Renamed",
    ]);
  });
});

test.describe("Session credential picker", () => {
  test("repoints a live session at another credential from the header", async ({
    page,
    request,
  }) => {
    // Two sign-ins for the same engine: the session starts on one and has to
    // be movable to the other. Before this existed, a session's credential was
    // fixed at creation — deleting or losing that sign-in stranded the
    // conversation.
    const mk = async (label: string) => {
      const res = await request.post(`${API}/credentials`, {
        headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
        data: { backend: "claude-code", label, auth_type: "api_key", secret: "sk-e2e" },
      });
      expect(res.ok()).toBeTruthy();
      return (await res.json()).id as string;
    };
    const oldId = await mk("E2E Old Key");
    await mk("E2E New Key");

    const made = await request.post(`${API}/sessions`, {
      headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
      data: { name: "Credential Swap", working_dir: "/tmp", credential_id: oldId },
    });
    expect(made.ok()).toBeTruthy();
    const sessionId = (await made.json()).id as string;

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Credential Swap" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText(
      "Credential Swap"
    );

    const chip = page.locator(".credential-chip");
    await expect(chip).toContainText("E2E Old Key");

    await chip.click();
    await page.locator(".credential-option", { hasText: "E2E New Key" }).click();
    await expect(chip).toContainText("E2E New Key");

    // It stuck server-side, not just in the store.
    const after = await request.get(`${API}/sessions/${sessionId}`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
    const newId = (await after.json()).credential_id as string;
    expect(newId).not.toBe(oldId);

    // And it can fall back to the agent's credential / host default.
    await chip.click();
    await page.locator(".credential-option-inherit").click();
    // The host's own login has no name of its person's, so the chip names the
    // engine, and its title says whose sign-in it is.
    await expect(chip.locator(".credential-chip-name")).toHaveText("Claude Code");
    await expect(chip).toHaveAttribute("title", "Runs on Claude Code, on the host's own sign-in");
  });

  test("a conversation left on another engine than its agent says so", async ({
    page,
    request,
  }) => {
    // harness-errors.md §4.1: an agent moved engine, its older conversation
    // stayed where it was, and the page made it look moved. The header names
    // the conversation's own engine, the notice says the agent has moved on,
    // closes when asked, and moves the conversation to the agent's engine, in
    // place; the header moves it to any engine.
    const headers = { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" };
    const agents = (await (await request.get(`${API}/agents`, { headers })).json()) as {
      id: string;
      name: string;
      backend: string;
    }[];
    const octo = agents.find((a) => a.name === "Octo")!;
    expect(octo.backend).toBe("claude-code");
    const made = await request.post(`${API}/sessions`, {
      headers,
      data: { name: "Left On Codex", agent_id: octo.id, backend: "codex", working_dir: "/tmp" },
    });
    expect(made.ok(), await made.text()).toBeTruthy();
    const left = await made.json();

    try {
      await login(page);
      await page.locator(".session-item .session-name", { hasText: "Left On Codex" }).click();
      await expect(page.locator(".chat-header .crumb-current")).toHaveText("Left On Codex");
      await expect(page.locator(".credential-chip .credential-chip-name")).toHaveText("Codex");
      const banner = page.getByTestId("engine-banner");
      await expect(banner).toContainText("This conversation runs on Codex");
      await expect(banner).toContainText("Octo now uses Claude Code");

      // Closed, it stays closed for this conversation, across a reload.
      await banner.getByRole("button", { name: "Close this notice" }).click();
      await expect(page.getByTestId("engine-banner")).toHaveCount(0);
      // Opened by its address: a reload keeps the sidebar's folds, and what
      // earlier tests left there decides whether its row is showing.
      await page.goto(`/?session=${left.id}`);
      await expect(page.locator(".chat-header .crumb-current")).toHaveText("Left On Codex");
      await expect(page.locator(".credential-chip .credential-chip-name")).toHaveText("Codex");
      await expect(page.getByTestId("engine-banner")).toHaveCount(0);
      // Open it again: only this notice's own record goes, not the page's
      // other state (which agents are unfolded).
      await page.evaluate(() => {
        for (const k of Object.keys(localStorage)) {
          if (k.startsWith("octopus:engine-banner-closed:")) localStorage.removeItem(k);
        }
      });
      await page.goto(`/?session=${left.id}`);
      await expect(page.locator(".chat-header .crumb-current")).toHaveText("Left On Codex");

      // Continue on the agent's engine (§4.3): the same conversation, moved
      // there in place.
      const moved = page.waitForResponse(
        (r) => r.request().method() === "PATCH" && r.url().endsWith(`/api/sessions/${left.id}`)
      );
      await page.getByTestId("engine-banner").locator(".btn-engine-continue").click();
      const after = await (await moved).json();
      expect(after.id).toBe(left.id);
      expect(after.backend).toBe("claude-code");
      expect(after.name).toBe("Left On Codex");
      await expect(page.locator(".chat-header .crumb-current")).toHaveText("Left On Codex");
      await expect(page.getByTestId("engine-banner")).toHaveCount(0);
      // On whichever sign-in the server chose for it (the person's first
      // working one for the engine, when the agent lends none): the title
      // names the engine either way.
      await expect(page.locator(".credential-chip")).toHaveAttribute(
        "title",
        /^Runs on Claude Code/
      );

      // And back, from the header: any conversation, any engine.
      await page.locator(".credential-chip").click();
      await page.locator('.engine-option[data-engine="codex"]').click();
      await expect(page.locator(".credential-chip")).toHaveAttribute("title", /^Runs on Codex/);
      await expect(page.getByTestId("engine-banner")).toContainText(
        "This conversation runs on Codex"
      );
    } finally {
      await request.delete(`${API}/sessions/${left.id}`, { headers });
    }
  });
});

test.describe("AskUserQuestion rendering @llm", () => {
  test("imported question_request renders the asked-question summary", async ({
    page,
    request,
  }) => {
    await importSessionApi(request, "Asked Question", [
      { role: "user", type: "text", content: "I need your input" },
      {
        role: "assistant",
        type: "question_request",
        tool_name: "AskUserQuestion",
        tool_use_id: "q-imported-1",
        tool_input: {
          questions: [
            {
              question: "Which database should we use?",
              header: "DB",
              multiSelect: false,
              options: [
                { label: "Postgres", description: "Battle tested" },
                { label: "SQLite", description: "Simple" },
              ],
            },
          ],
        },
      },
      {
        role: "user",
        type: "question_answer",
        tool_use_id: "q-imported-1",
        content: "Q: Which database should we use?\nA: Postgres",
      },
    ]);

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Asked Question" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Asked Question");

    // The historical question renders as the dashed-border summary,
    // attributed to the owning agent (default "Octo"), not "Claude".
    const summary = page.locator(".msg-question-done");
    await expect(summary).toBeVisible();
    await expect(summary).toContainText("Octo asked");
    await expect(summary).toContainText("Which database should we use?");

    // The user's answer renders as a user bubble with italic body
    const answer = page.locator(".msg-question-answer");
    await expect(answer).toBeVisible();
    await expect(answer).toContainText("Postgres");
  });
});

// ---------------------------------------------------------------------------
// End-to-end against the real Claude CLI: AskUserQuestion + resume
// ---------------------------------------------------------------------------
//
// These hit the real model. Costs ~$0.01-0.05 per run. They run last and
// are skipped if the Octopus server can't reach claude on PATH (the assert
// below catches that). Both also have generous timeouts since real API
// latency varies.

test.describe("Real CLI end-to-end @llm", () => {
  test.setTimeout(120_000);

  test("AskUserQuestion (via `octox ask`): real model → form → answer turn → reply", async ({
    page,
    request,
  }) => {
    await createSessionApi(request, "Real Q Session");

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Real Q Session" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Real Q Session");

    // The built-in AskUserQuestion is disabled in Octopus (--disallowedTools
    // in claude_code.py); a model asks with `octox ask` (octo-cli.md §8). It
    // returns at once, the turn ends, and the answer comes back as a new turn
    // marked `[user-answer question=<id>]`, which the chat does not show.
    const prompt =
      "Run this in your shell right now, exactly: " +
      "octox ask 'Pick a color' --header Choice " +
      "--option 'red: the color red' --option 'blue: the color blue'\n" +
      "Then end your turn without saying anything else. When the answer " +
      "arrives, reply with exactly: YOU PICKED <the label they chose>.";

    await page.locator(".chat-input-bar textarea").fill(prompt);
    await page.locator("button.btn-send").click();

    // The QuestionPrompt form should appear (interactive, not the dashed
    // "asked" summary that fires when the question is already answered).
    const form = page.locator(".msg-question:not(.msg-question-done)");
    await expect(form).toBeVisible({ timeout: 90_000 });
    await expect(form).toContainText("Pick a color");
    await expect(form.locator(".question-option-label", { hasText: "red" }))
      .toBeVisible();
    // The call that asked is one line, not its shell command and JSON
    // (interaction-review.md §2.7).
    await expect(page.getByTestId("ask-card")).toContainText("asked you: Pick a color");

    // Pick "red" and submit
    await form
      .locator(".question-option", { hasText: "red" })
      .locator("input")
      .check();
    await form.locator(".btn-approve").click();

    // The answer lands as the user's bubble; then the answer turn runs and
    // the model replies with what was chosen. UI → WS answer_question →
    // session_manager.answer_question → `[user-answer …]` turn → CLI → reply.
    await expect(page.locator(".msg-question-answer")).toContainText("red", {
      timeout: 30_000,
    });
    await expect(page.getByText(/YOU PICKED red/i).first()).toBeVisible({ timeout: 90_000 });
    // The hand-off turn itself is the model's, not something the user typed.
    await expect(page.locator(".chat-messages")).not.toContainText("[user-answer");
  });

  test("Credential override: bad key attached to session causes auth failure", async ({
    page,
    request,
  }) => {
    // Seed a deliberately invalid credential via API (the UI works too,
    // but API is fewer steps and what we already test in Credentials Panel).
    const credRes = await request.post(`${API}/credentials`, {
      headers: {
        Authorization: `Bearer ${TOKEN}`,
        "Content-Type": "application/json",
      },
      data: {
        backend: "claude-code",
        label: "Bad Key (E2E)",
        auth_type: "api_key",
        secret: "sk-ant-bogus-octopus-e2e",
      },
    });
    expect(credRes.ok()).toBeTruthy();
    const credId = (await credRes.json()).id;

    // Create a session that uses the bad credential
    const sessRes = await request.post(`${API}/sessions`, {
      headers: {
        Authorization: `Bearer ${TOKEN}`,
        "Content-Type": "application/json",
      },
      data: {
        name: "Bad Cred Session",
        working_dir: "/tmp",
        credential_id: credId,
      },
    });
    expect(sessRes.ok()).toBeTruthy();

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Bad Cred Session" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Bad Cred Session");

    // Send a prompt — should fail because the bogus key overrides the
    // (otherwise-working) default OAuth, proving the env-var injection
    // actually reaches the CLI.
    await page
      .locator(".chat-input-bar textarea")
      .fill("Reply with: HI");
    await page.locator("button.btn-send").click();

    // We expect either an error bubble OR a result badge marking error
    // (the CLI surfaces auth failures as a result with is_error=true).
    // No happy "HI" text should appear.
    await expect(
      page
        .locator(".msg-error, .msg-system .result-badge")
        .first()
    ).toBeVisible({ timeout: 60_000 });

    // Belt-and-braces: ensure no successful assistant text "HI" landed.
    const assistantTexts = await page
      .locator(".msg-assistant .msg-content")
      .allInnerTexts();
    const joined = assistantTexts.join(" ");
    expect(joined).not.toMatch(/^HI$/);

    // Cleanup: delete the credential so it doesn't accumulate
    await request
      .delete(`${API}/credentials/${credId}`, {
        headers: { Authorization: `Bearer ${TOKEN}` },
      })
      .catch(() => {});
  });

  test("Resume: turn 2 has context from turn 1", async ({ page, request }) => {
    await createSessionApi(request, "Resume Session");
    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Resume Session" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Resume Session");

    // Turn 1 — plant a fact, wait for the result badge.
    await page
      .locator(".chat-input-bar textarea")
      .fill(
        "Remember this exact word for later: PINEAPPLE. Reply only with OK."
      );
    await page.locator("button.btn-send").click();
    await expect(page.locator(".result-badge").first()).toBeVisible({
      timeout: 60_000,
    });

    // Turn 2 — ask for the word. If resume works, the answer contains it.
    await page
      .locator(".chat-input-bar textarea")
      .fill("What word did I ask you to remember? Reply only with that word.");
    await page.locator("button.btn-send").click();

    // Wait for the second turn's result; the most recent assistant text
    // before it should mention PINEAPPLE (case-insensitive, in case the
    // model lower-cases).
    await expect(page.locator(".result-badge").nth(1)).toBeVisible({
      timeout: 60_000,
    });
    const allAssistant = await page
      .locator(".msg-assistant .msg-content")
      .allInnerTexts();
    const joined = allAssistant.join(" ").toUpperCase();
    expect(joined).toContain("PINEAPPLE");
  });
});

// ---------------------------------------------------------------------------
// AskUserQuestion: session-switch re-render, interrupt recovery, auto-answer
// ---------------------------------------------------------------------------
//
// Real CLI tests for three related behaviors:
//   1. (regression) selecting a session that has a live AskUserQuestion
//      must show the interactive form, not the greyed "already answered"
//      summary. The earlier bug was that SessionList.selectSession
//      fetched messages + pending_queue but skipped pending_questions, so
//      the form never rendered after a session switch.
//   2. (regression) interrupting a session that's blocked on
//      AskUserQuestion must return the UI to idle quickly. The earlier
//      bug was that interrupt() awaited backend.interrupt() with a tight
//      timeout that silently swallowed the failure, leaving the lock
//      held and the UI soft-locked.
//   3. (new feature) if no human answers within
//      OCTOPUS_ASK_USER_QUESTION_TIMEOUT_SECONDS, the server should
//      synthesize an "act autonomously" reply so async-driven sessions
//      (scheduled runs) can't wedge forever.
//
// Each test sends a deterministic prompt that nudges the real model to
// invoke AskUserQuestion immediately — same trick the older
// "AskUserQuestion: real model → form → answer → reply" test uses, so
// timing/cost characteristics are similar (~$0.01-0.05 per test, up to
// ~60s for the form to appear).

const ASK_QUESTION_PROMPT =
  "Use the AskUserQuestion tool right now with this exact JSON for the questions argument: " +
  '[{"question":"Pick a color","header":"Choice","multiSelect":false,' +
  '"options":[' +
  '{"label":"red","description":"the color red"},' +
  '{"label":"blue","description":"the color blue"}' +
  "]}]. " +
  "Do not write any text before the tool call.";

test.describe("AskUserQuestion edge cases (real CLI) @llm", () => {
  test.setTimeout(180_000);

  test("pending question form re-renders after switching sessions and back", async ({
    page,
    request,
  }) => {
    // Two sessions: A is where we trigger the question, B is just a
    // navigation target so we can leave A and come back to it.
    await createSessionApi(request, "Q Re-render A");
    await createSessionApi(request, "Q Re-render B");

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Q Re-render A" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Q Re-render A");

    await page.locator(".chat-input-bar textarea").fill(ASK_QUESTION_PROMPT);
    await page.locator("button.btn-send").click();

    // Live interactive form appears on session A
    const formA = page.locator(".msg-question:not(.msg-question-done)");
    await expect(formA).toBeVisible({ timeout: 90_000 });
    await expect(formA).toContainText("Pick a color");

    // Switch to a different session, then back. Before the fix,
    // selectSession() never set pending_questions, so coming back showed
    // the greyed summary (.msg-question-done) and the form was gone.
    await page
      .locator(".session-item .session-name", { hasText: "Q Re-render B" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Q Re-render B");
    // Confirm we're really on B (no form here)
    await expect(page.locator(".msg-question")).toHaveCount(0);

    await page
      .locator(".session-item .session-name", { hasText: "Q Re-render A" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Q Re-render A");

    // The interactive form must come back — NOT the greyed "Claude asked"
    // summary. Use :not(.msg-question-done) to assert the live variant.
    const formAfterSwitch = page.locator(
      ".msg-question:not(.msg-question-done)"
    );
    await expect(formAfterSwitch).toBeVisible({ timeout: 5_000 });
    await expect(formAfterSwitch).toContainText("Pick a color");
    await expect(formAfterSwitch.locator(".btn-approve")).toBeVisible();

    // Clean up: answer the question so the session drains and the
    // backend subprocess doesn't sit around until the autoanswer timer
    // fires (which would race the afterAll cleanup).
    await formAfterSwitch
      .locator(".question-option", { hasText: "red" })
      .locator("input")
      .check();
    await formAfterSwitch.locator(".btn-approve").click();
  });

  test("interrupt unsticks a session blocked on AskUserQuestion", async ({
    page,
    request,
  }) => {
    await createSessionApi(request, "Q Interrupt Recovery");

    await login(page);
    await page
      .locator(".session-item .session-name", {
        hasText: "Q Interrupt Recovery",
      })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText(
      "Q Interrupt Recovery"
    );

    await page.locator(".chat-input-bar textarea").fill(ASK_QUESTION_PROMPT);
    await page.locator("button.btn-send").click();

    // Wait for the live form (session is now wedged waiting for an answer)
    const form = page.locator(".msg-question:not(.msg-question-done)");
    await expect(form).toBeVisible({ timeout: 90_000 });
    await expect(page.locator(".chat-header .status-running")).toBeVisible();

    // Press Esc to interrupt. Before the fix, this would await
    // backend.interrupt() with a 2s timeout, swallow the failure, and
    // leave the lock held — the UI would stay in "Running" forever and
    // subsequent send_message calls would fail with "Session is busy".
    await page.keyboard.press("Escape");

    // UI should return to idle fast and the marker should land. Cap at
    // 5s — well under the old 8s backend-teardown budget that made
    // interrupt feel broken.
    await expect(page.locator(".chat-header .status-idle")).toBeVisible({
      timeout: 5_000,
    });
    await expect(
      page.locator(".msg-error", { hasText: "interrupted by user" })
    ).toBeVisible({ timeout: 5_000 });

    // Lock must be released — sending again should NOT raise
    // "Session ... is busy". We don't need the model to actually respond;
    // just that the request is accepted and the session goes back to
    // running. That alone proves the lock was released.
    await page.locator(".chat-input-bar textarea").fill("Reply with the word DONE.");
    await page.locator("button.btn-send").click();
    await expect(page.locator(".chat-header .status-running")).toBeVisible({
      timeout: 5_000,
    });
    // No "is busy" error bubble appeared
    const errors = await page
      .locator(".msg-error")
      .allInnerTexts();
    expect(errors.join(" ")).not.toMatch(/is busy/i);
  });

  test("unanswered AskUserQuestion auto-answers after the configured timeout", async ({
    page,
    request,
  }) => {
    const { id: autoSession } = await createSessionApi(request, "Q Auto Answer");

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Q Auto Answer" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Q Auto Answer");

    await page.locator(".chat-input-bar textarea").fill(ASK_QUESTION_PROMPT);
    await page.locator("button.btn-send").click();

    // Wait for the live form, then deliberately do nothing.
    const form = page.locator(".msg-question:not(.msg-question-done)");
    await expect(form).toBeVisible({ timeout: 90_000 });

    // OCTOPUS_ASK_USER_QUESTION_TIMEOUT_SECONDS is 12s in the e2e env
    // (see playwright.config.ts). After it elapses the server synthesizes the
    // autonomy-mode answer and broadcasts it as a question_answer marked
    // `auto` — drawn as one line, not as the person's bubble
    // (interaction-review.md §1.3), and the same after a reload.
    //
    // Generous wait budget (30s) to cover the broadcast + render
    // round-trip after the 12s timer fires.
    const auto = page.locator(".msg-auto-answer");
    await expect(auto).toContainText("No one answered in time", { timeout: 30_000 });
    await expect(page.locator(".msg-question-answer", { hasText: "No human is available" })).toHaveCount(0);

    // What the Agent was told is folded under it. The risky-action language is
    // what keeps the model from doing dangerous things autonomously; assert the
    // key phrase is there so a regression in AUTO_ANSWER_TEXT can't silently
    // weaken the prompt.
    await auto.locator("summary").click();
    await expect(auto).toContainText("No human is available");
    await expect(auto).toContainText("risky or irreversible");

    // After the auto-answer is delivered, the form goes away and the
    // session continues — eventually emitting a result event for this turn.
    await expect(form).toHaveCount(0);
    await expect(page.locator(".result-badge").first()).toBeVisible({
      timeout: 60_000,
    });

    // Read back from history, it is still nobody's answer.
    await page.goto(`/?session=${autoSession}`);
    await expect(page.locator(".msg-auto-answer")).toContainText("No one answered in time", { timeout: 15_000 });
  });
});

test.describe("/reset slash command", () => {
  test("starts the conversation over through archive, never sent as a message", async ({
    page,
    request,
  }) => {
    // /reset replaced both /archive and the old force-reset: it archives
    // this session (stopping whatever it was doing) and moves the chat to
    // its fresh successor.
    const { id } = await createSessionApi(request, "Reset Slash Cmd");

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Reset Slash Cmd" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Reset Slash Cmd");

    const archiveRequest = page.waitForRequest(
      (req) =>
        req.method() === "POST" &&
        req.url().endsWith(`/api/sessions/${id}/archive`),
      { timeout: 5_000 }
    );

    await page.locator(".chat-input-bar textarea").fill("/reset");
    await page.locator("button.btn-send").click();

    await archiveRequest;
    await expect(page.locator(".chat-input-bar textarea")).toHaveValue("");
    // The page now shows the successor, under the same name, and the old
    // session is archived with its history rather than gone.
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Reset Slash Cmd");
    await expect
      .poll(async () => {
        const res = await request.get(`${API}/sessions/${id}`, {
          headers: { Authorization: `Bearer ${TOKEN}` },
        });
        return (await res.json()).archived;
      })
      .toBe(true);
    await expect(
      page.locator(".session-item .session-name", { hasText: "Reset Slash Cmd" })
    ).toHaveCount(1);
    // Not a chat message — no user bubble for it.
    const userBubbles = await page
      .locator(".msg-user .msg-content")
      .allInnerTexts();
    expect(userBubbles.join(" ")).not.toContain("/reset");
  });
});

// ---------------------------------------------------------------------------
// Assistant messages are labeled with the owning agent's name (not "Claude")
// ---------------------------------------------------------------------------

test.describe("agent-name message labels @llm", () => {
  test("assistant turns are attributed to the owning agent", async ({
    page,
    request,
  }) => {
    // Imported sessions fall back to the system agent (default "Octo"),
    // so the assistant label should read "Octo", never the old "Claude".
    await importSessionApi(request, "Agent Label Probe", [
      { role: "user", type: "text", content: "hi there" },
      { role: "assistant", type: "text", content: "hello back" },
    ]);

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Agent Label Probe" })
      .click();

    await expect(page.locator(".msg-assistant .msg-content")).toContainText(
      "hello back"
    );
    // Attribution moved from a label row onto the turn's identity tile, so
    // the agent's name rides on the tile rather than above the prose.
    const tile = page.locator('.msg-assistant [aria-label="Octo"]').first();
    await expect(tile).toBeVisible();
    await expect(page.locator(".msg-assistant")).not.toContainText("Claude");
  });
});

// ---------------------------------------------------------------------------
// Slash-command autocomplete in the composer
// ---------------------------------------------------------------------------

test.describe("slash-command autocomplete", () => {
  test("/ opens the menu; filter, complete on Enter, dismiss on Esc", async ({
    page,
    request,
  }) => {
    await createSessionApi(request, "Slash Menu Probe");

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Slash Menu Probe" })
      .click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Slash Menu Probe");

    const input = page.locator(".chat-input-bar textarea");
    const menu = page.locator(".slash-menu");

    // Bare "/" lists every command. Asserted by name, not by count alone —
    // a bare number goes stale silently every time a command is added.
    const ALL_COMMANDS = [
      "/schedule",
      "/remember",
      "/showme",
      "/model",
      "/rewind",
      "/fork",
      "/reset",
    ];
    await input.fill("/");
    await expect(menu).toBeVisible();
    await expect(menu.locator(".slash-item")).toHaveCount(ALL_COMMANDS.length);
    for (const name of ALL_COMMANDS) {
      await expect(menu.locator(".slash-item", { hasText: name })).toHaveCount(1);
    }

    // A prefix narrows to the single match.
    await input.fill("/sch");
    await expect(menu.locator(".slash-item")).toHaveCount(1);
    await expect(menu.locator(".slash-item")).toContainText("/schedule");

    // Tab completes the highlighted command into the composer (with a
    // trailing space) and closes the menu — it does NOT send the message.
    await input.press("Tab");
    await expect(input).toHaveValue("/schedule ");
    await expect(menu).toBeHidden();
    await expect(page.locator(".msg-user .msg-content")).toHaveCount(0);

    // Enter on one whose bare form opens a picker opens it at once, not after
    // a second Enter (interaction-review.md §2.9).
    await input.fill("/mo");
    await input.press("Enter");
    await expect(page.locator(".model-picker-dialog")).toBeVisible();
    await expect(input).toHaveValue("");
    await page.keyboard.press("Escape");
    await expect(page.locator(".model-picker-dialog")).toHaveCount(0);

    // /remember is offered and completes the same way.
    await input.fill("/rem");
    await expect(menu.locator(".slash-item")).toHaveCount(1);
    await expect(menu.locator(".slash-item")).toContainText("/remember");
    await input.press("Enter");
    await expect(input).toHaveValue("/remember ");
    await expect(menu).toBeHidden();

    // Re-open with a different prefix, then Escape dismisses the menu while
    // leaving the typed text untouched.
    await input.fill("/re");
    await expect(menu).toBeVisible();
    await input.press("Escape");
    await expect(menu).toBeHidden();
    await expect(input).toHaveValue("/re");
  });
});

// ---------------------------------------------------------------------------
// Settings dialog
// ---------------------------------------------------------------------------

test.describe("Settings, on the Account page (interaction-review.md §2.11)", () => {
  test("the account menu opens it: server, the token behind Show; notifications are their own page", async ({ page }) => {
    await login(page);
    await page.locator(".btn-account").click();
    // One way in; no Settings dialog, no "Agent settings" for whichever Agent was open.
    await expect(page.locator(".menu-settings, .menu-agent-settings")).toHaveCount(0);
    await page.locator(".menu-account").click();

    const browser = page.locator(".browser-settings");
    const origin = await page.evaluate(() => window.location.origin);
    await expect(browser).toContainText(origin);
    // The token is not on the screen until asked for.
    await expect(browser.locator(".token-value")).not.toContainText(TOKEN);
    await browser.getByRole("button", { name: "Show" }).click();
    await expect(browser.locator(".token-value")).toHaveText(TOKEN);
    await browser.getByRole("button", { name: "Hide" }).click();
    await expect(browser.locator(".token-value")).not.toContainText(TOKEN);
    await expect(browser.locator(".btn-signout")).toBeVisible();

    // Where you are told is not here but next to it (agent-notify.md §5).
    await expect(page.locator(".account-section.notifications")).toHaveCount(0);
    await page.locator(".btn-account").click();
    await page.locator(".menu-notifications").click();
    const notif = page.locator(".notifications-page");
    await expect(notif).toContainText("Webhook targets");
    await expect(notif.locator(".btn-notifier-add")).toBeVisible();
  });
});

// ---------------------------------------------------------------------------
// /reset command — fresh empty session under the same sidebar entry
// ---------------------------------------------------------------------------

test.describe("/reset command @llm", () => {
  test("clears history client-side, keeps the same sidebar name", async ({
    page,
    request,
  }) => {
    // Seed a session that has some history already, so the swap is
    // visible (chat goes from "has messages" → "empty").
    const imp = await importSessionApi(request, "Archive Probe", [
      { role: "user", type: "text", content: "old user message" },
      { role: "assistant", type: "text", content: "old assistant reply" },
    ]);

    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Archive Probe" })
      .click();

    // The seeded history is visible.
    await expect(page.locator(".msg-user .msg-content")).toContainText(
      "old user message"
    );
    await expect(page.locator(".msg-assistant .msg-content")).toContainText(
      "old assistant reply"
    );

    // Type /reset in the chat input and send. We intercept it
    // client-side; nothing should appear as a user message.
    await page.locator(".chat-input-bar textarea").fill("/reset");
    await page.locator("button.btn-send").click();

    // The chat becomes empty (new session, no messages).
    await expect(page.locator(".msg-user .msg-content")).toHaveCount(0);
    await expect(page.locator(".msg-assistant .msg-content")).toHaveCount(0);

    // The sidebar still shows exactly one "Archive Probe" — same name.
    await expect(
      page.locator(".session-item .session-name", {
        hasText: "Archive Probe",
      })
    ).toHaveCount(1);

    // The old session id is hidden from the REST list; the new one is live.
    const listRes = await request.get(`${API}/sessions`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
    const list: Array<{ id: string; name: string }> = await listRes.json();
    const probeIds = list.filter((s) => s.name === "Archive Probe").map((s) => s.id);
    expect(probeIds).toHaveLength(1);
    expect(probeIds[0]).not.toBe(imp.id);

    // The old session is still fetchable but reports archived=true
    // (so the UI can render read-only history for it).
    const oldRes = await request.get(`${API}/sessions/${imp.id}`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
    expect(oldRes.status()).toBe(200);
    expect((await oldRes.json()).archived).toBe(true);
  });

  test("the account-menu manage page views and unarchives a session", async ({
    page,
    request,
  }) => {
    // Unique name so the row we're asserting on doesn't collide with
    // residue from the sibling "Archive Probe" test (both pre-test
    // imports + archive() create extra rows, and afterAll cleanup runs
    // after both tests, so the manage page would otherwise contain
    // multiple matching rows).
    const ITEM_NAME = "Archive Probe Two";

    // Seed + archive in one shot via REST.
    const imp = await importSessionApi(request, ITEM_NAME, [
      { role: "user", type: "text", content: "old" },
    ]);
    const arc = await request.post(`${API}/sessions/${imp.id}/archive`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
    expect(arc.ok()).toBeTruthy();
    const fresh = await arc.json();

    await login(page);

    // Open the manage page from the account menu (no sidebar expander).
    const openArchived = async () => {
      await page.locator(".btn-account").click();
      await page.locator(".menu-archived-sessions").click();
      await expect(page.locator(".archived-sessions-dialog")).toBeVisible();
    };
    await openArchived();
    const ourRow = page.locator(".archived-session-row", {
      hasText: ITEM_NAME,
    });
    await expect(ourRow).toHaveCount(1);

    // View it read-only: dialog closes, chat shows the read-only banner and
    // the old history; the input bar is replaced by the banner.
    await ourRow.locator(".btn-archived-view").click();
    await expect(page.locator(".archived-sessions-dialog")).toHaveCount(0);
    await expect(page.locator(".chat-archived-banner")).toBeVisible();
    await expect(page.locator(".chat-archived-banner")).toContainText(
      "archived"
    );
    await expect(page.locator(".chat-input-bar")).toHaveCount(0);
    await expect(page.locator(".msg-user .msg-content")).toContainText("old");

    // Reopen the manage page and unarchive: the row leaves the list and the
    // session comes back as a live, editable session.
    await openArchived();
    await page
      .locator(".archived-session-row", { hasText: ITEM_NAME })
      .locator(".btn-archived-unarchive")
      .click();
    await expect(page.locator(".archived-sessions-dialog")).toHaveCount(0);
    await expect(page.locator(".chat-input-bar")).toBeVisible();
    await expect(page.locator(".chat-archived-banner")).toHaveCount(0);

    // The unarchived session is live again (its id is imp.id); the previously
    // created `fresh` session is still in the list too.
    const listRes = await request.get(`${API}/sessions`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
    const ids: string[] = (await listRes.json()).map((s: { id: string }) => s.id);
    expect(ids).toContain(imp.id);
    expect(ids).toContain(fresh.id);

    // Cleanup the extras so afterAll's OWNED_NAMES sweep doesn't trip.
    await request.delete(`${API}/sessions/${fresh.id}`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
  });
});

// ---------------------------------------------------------------------------
// Notifier framework — UI CRUD + real-CLI webhook fire on session idle
// ---------------------------------------------------------------------------

async function clearAllNotifiers(request: APIRequestContext): Promise<void> {
  try {
    const list = await request.get(`${API}/notifiers`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
    if (!list.ok()) return;
    const items: { id: string }[] = await list.json();
    for (const n of items) {
      await request
        .delete(`${API}/notifiers/${n.id}`, {
          headers: { Authorization: `Bearer ${TOKEN}` },
        })
        .catch(() => {});
    }
  } catch {
    // best-effort
  }
}

test.describe("Notifier framework @llm", () => {
  // The session-goes-idle webhook test depends on a real Claude turn
  // landing the result event. Under full-suite load haiku occasionally
  // hangs / produces a different shape, identical pattern to the
  // agent-collaboration spec; one retry rides over that LLM
  // non-determinism without masking a real defect (passes in
  // isolation in ~8 s).
  test.describe.configure({ retries: 1 });

  test.beforeEach(async ({ request }) => {
    await clearAllNotifiers(request);
  });
  test.afterAll(async ({ request }) => {
    await clearAllNotifiers(request);
  });

  test("add / list / delete a webhook from the Notifications page", async ({
    page,
    request,
  }) => {
    await login(page);
    await page.locator(".btn-account").click();
    await page.locator(".menu-notifications").click();

    await page.locator(".btn-notifier-add").click();
    await page.locator("#notifier-label").fill("CRUD probe");
    await page
      .locator("#notifier-url")
      .fill("https://example.invalid/hook");
    await page.locator(".btn-notifier-create").click();

    // UI shows the new row
    await expect(page.locator(".notifier-item")).toHaveCount(1);
    await expect(page.locator(".notifier-item")).toContainText("CRUD probe");
    await expect(page.locator(".notifier-item")).toContainText(
      "https://example.invalid/hook"
    );

    // Server persisted it (REST source of truth)
    const listRes = await request.get(`${API}/notifiers`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
    const items: Array<{ id: string; label: string; config: { url: string } }> =
      await listRes.json();
    const ours = items.find((n) => n.label === "CRUD probe");
    expect(ours).toBeDefined();
    expect(ours!.config.url).toBe("https://example.invalid/hook");

    // Delete via hover + click; row removed from UI AND from DB
    await page.hover(".notifier-item");
    await page.locator(".notifier-item .btn-delete").click();
    await expect(page.locator(".notifier-item")).toHaveCount(0);

    const afterRes = await request.get(`${API}/notifiers`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
    const after: Array<{ label: string }> = await afterRes.json();
    expect(after.find((n) => n.label === "CRUD probe")).toBeUndefined();
  });

  test("webhook fires when a real session goes idle (real-CLI)", async ({
    page,
    request,
  }) => {
    test.skip(
      !process.env.CLAUDE_BIN && !process.env.PATH?.split(":").length,
      "claude CLI required"
    );

    // 1. Stand up a tiny HTTP listener on a random local port. The
    //    backend POSTs the session_idle payload here; we read it
    //    after the turn finishes.
    const received: Array<Record<string, unknown>> = [];
    const server = http.createServer((req, res) => {
      if (req.method === "POST") {
        let body = "";
        req.on("data", (c) => (body += c));
        req.on("end", () => {
          try {
            received.push(JSON.parse(body));
          } catch {
            // ignore malformed
          }
          res.writeHead(200);
          res.end();
        });
      } else {
        res.writeHead(404);
        res.end();
      }
    });
    await new Promise<void>((resolve) =>
      server.listen(0, "127.0.0.1", () => resolve())
    );
    const addr = server.address();
    const port = typeof addr === "object" && addr ? addr.port : 0;
    const hookUrl = `http://127.0.0.1:${port}/hook`;

    let notifierId: string | undefined;
    let sessionId: string | undefined;
    try {
      // 2. Register the webhook target.
      const create = await request.post(`${API}/notifiers`, {
        headers: {
          Authorization: `Bearer ${TOKEN}`,
          "Content-Type": "application/json",
        },
        data: {
          type: "webhook",
          label: "FireProbe",
          config: { url: hookUrl },
        },
      });
      expect(create.ok()).toBeTruthy();
      notifierId = (await create.json()).id;

      // 3. Create the session via API, THEN log in (login fetches the
      //    session list on mount, so order matters).
      const sess = await createSessionApi(request, "Webhook Fire Probe");
      sessionId = sess.id;
      await login(page);
      await page
        .locator(".session-item .session-name", {
          hasText: "Webhook Fire Probe",
        })
        .click();
      await page.locator(".chat-input-bar textarea").fill("Reply only with OK.");
      await page.locator("button.btn-send").click();
      // Wait for the turn to complete (result badge appears).
      await expect(page.locator(".result-badge").first()).toBeVisible({
        timeout: 60_000,
      });
      // Notifier fires in `_drive_messages`'s post-loop hook after the
      // queue drains. Give the gather + POST a moment to land on our
      // listener (httpx + node http roundtrip ≈ tens of ms).
      const deadline = Date.now() + 5_000;
      while (received.length === 0 && Date.now() < deadline) {
        await page.waitForTimeout(100);
      }

      expect(received.length).toBeGreaterThanOrEqual(1);
      const ev = received[0] as {
        type: string;
        session_id: string;
        session_name: string;
        title: string;
      };
      expect(ev.type).toBe("session_idle");
      expect(ev.session_id).toBe(sess.id);
      expect(ev.session_name).toBe("Webhook Fire Probe");
    } finally {
      if (notifierId) {
        await request
          .delete(`${API}/notifiers/${notifierId}`, {
            headers: { Authorization: `Bearer ${TOKEN}` },
          })
          .catch(() => {});
      }
      if (sessionId) {
        await request
          .delete(`${API}/sessions/${sessionId}`, {
            headers: { Authorization: `Bearer ${TOKEN}` },
          })
          .catch(() => {});
      }
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  });
});

// ---------------------------------------------------------------------------
// File / image attachments
// ---------------------------------------------------------------------------

test.describe("File attachments", () => {
  test("file picker shows pending chip, server returns metadata, send clears it", async ({
    page,
    request,
  }) => {
    await createSessionApi(request, "Attachment Picker Test");

    await login(page);
    await page
      .locator(".session-item .session-name", {
        hasText: "Attachment Picker Test",
      })
      .click();

    // Inject a small file into the hidden picker input.
    const fileInput = page.getByTestId("attachment-file-input");
    await fileInput.setInputFiles({
      name: "notes.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("hello from playwright"),
    });

    // Pending chip appears, then transitions out of "uploading…".
    const chip = page.locator(".attachment-pending", { hasText: "notes.txt" });
    await expect(chip).toBeVisible();
    await expect(
      page.locator(".attachment-pending", { hasText: "uploading" })
    ).toHaveCount(0, { timeout: 10_000 });

    // Send: type a prompt and click Send. We don't wait for the backend
    // turn to complete — only that the user_message + attachment chip
    // round-trip into the chat history. Interrupting at the end stops
    // the spawned CLI subprocess so test cleanup isn't slow.
    await page
      .locator(".chat-input-bar textarea")
      .fill("attached a file for you");
    await page.locator("button.btn-send").click();

    // Chip in the chat bubble (download link rendering, not the pending chip).
    await expect(
      page.locator(".msg-user .attachment-chip", { hasText: "notes.txt" })
    ).toBeVisible({ timeout: 10_000 });

    // Pending chips were cleared after send.
    await expect(
      page.locator(".chat-attachment-chips .attachment-pending")
    ).toHaveCount(0);

    // Stop whatever the backend started so cleanup is quick.
    await page.keyboard.press("Escape");
  });

  test("attachment metadata survives a reload and the download URL works", async ({
    page,
    request,
  }) => {
    // Upload via the API (single session id throughout), then import the
    // message into the SAME session via a direct DB write so we don't
    // need the live backend turn to complete. We use the `import` flow
    // by upload-then-import-into-new-session would mismatch ids; instead
    // we drive `start_message` indirectly via WebSocket and let the
    // server's broadcast path persist the metadata.
    const { id: sid } = await createSessionApi(
      request,
      "Attachment History Test"
    );

    // Upload a small text file.
    const up = await request.post(`${API}/sessions/${sid}/attachments`, {
      headers: { Authorization: `Bearer ${TOKEN}` },
      multipart: {
        file: {
          name: "doc.md",
          mimeType: "text/markdown",
          buffer: Buffer.from("# heading"),
        },
      },
    });
    expect(up.ok()).toBeTruthy();
    const meta = (await up.json()) as {
      id: string;
      filename: string;
      mime_type: string;
    };

    // Log in, activate the session, send a message with the attachment
    // through the live UI flow. The user_message broadcast happens
    // before the backend turn, so the chip lands in chat history (and
    // hits the DB via _persist_message) regardless of whether the CLI
    // turn completes.
    await login(page);
    await page
      .locator(".session-item .session-name", {
        hasText: "Attachment History Test",
      })
      .click();

    // Pre-stage the attachment into the composer's pending list by
    // re-uploading through the picker, then send. (The API upload above
    // verified the server side; the picker upload is what tells the UI
    // about the attachment id.)
    await page.getByTestId("attachment-file-input").setInputFiles({
      name: "doc.md",
      mimeType: "text/markdown",
      buffer: Buffer.from("# heading"),
    });
    await expect(
      page.locator(".attachment-pending", { hasText: "uploading" })
    ).toHaveCount(0, { timeout: 10_000 });
    await page.locator(".chat-input-bar textarea").fill("see attached");
    await page.locator("button.btn-send").click();

    // Chip rendered in chat bubble.
    await expect(
      page.locator(".msg-user .attachment-chip", { hasText: "doc.md" })
    ).toBeVisible({ timeout: 10_000 });

    // Interrupt to stop the backend turn quickly.
    await page.keyboard.press("Escape");

    // ---- Reload: chip is reconstructed from the DB snapshot ----
    // Token is persisted in localStorage, so reload skips the login form
    // and lands straight on the session list.
    await page.reload();
    await expect(page.locator(".agent-list-header")).toBeVisible();
    // A reload returns the sidebar to all-folded — open the rail again.
    await openSessionRail(page);
    await page
      .locator(".session-item .session-name", {
        hasText: "Attachment History Test",
      })
      .click();

    const chip = page.locator(".msg-user .attachment-chip", {
      hasText: "doc.md",
    });
    await expect(chip).toBeVisible({ timeout: 10_000 });

    // The chip's download button is a URL with ?token=… so <img>/<a download>
    // can authenticate without a custom header. The `meta.id` we got from
    // the API upload also exists in the chat history's chip — confirms
    // the round-trip carries the right attachment id end-to-end.
    const href = await chip.locator(".attachment-download").getAttribute("href");
    expect(href).toContain(`/api/sessions/${sid}/attachments/`);
    expect(href).toContain("download=1");
    expect(href).toContain("token=");

    // Fetch the download URL to confirm the file is actually retrievable.
    const dl = await request.get(href!);
    expect(dl.ok()).toBeTruthy();
    expect(await dl.text()).toBe("# heading");

    // Reference meta.id so the test linter doesn't complain it's unused —
    // it's there for documentation: the chat history carries the SAME
    // attachment id assigned by the upload endpoint.
    expect(meta.id.length).toBeGreaterThan(0);
  });
  test("a message's files open in the viewer, step with the arrows, and download from a button", async ({
    page,
    request,
  }) => {
    // apps-in-the-conversation.md §3.1: a click opens the file, never saves it.
    await createSessionApi(request, "Attachment Preview Test");
    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Attachment Preview Test" })
      .click();

    // A real 2×2 PNG: an image to draw, and one small enough that its
    // thumbnail needs the minimum frame to be clickable at all.
    const png = Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGP4z8AARAwQCgAf7gP9i18U1AAAAABJRU5ErkJggg==",
      "base64"
    );
    await page.getByTestId("attachment-file-input").setInputFiles([
      { name: "shot.png", mimeType: "image/png", buffer: png },
      { name: "notes.md", mimeType: "text/markdown", buffer: Buffer.from("# Preview heading\n\nbody") },
      { name: "data.zip", mimeType: "application/zip", buffer: Buffer.from("PK\x03\x04 not really") },
    ]);
    await expect(page.locator(".attachment-pending")).toHaveCount(3);
    await expect(
      page.locator(".attachment-pending", { hasText: "uploading" })
    ).toHaveCount(0, { timeout: 10_000 });
    await page.locator(".chat-input-bar textarea").fill("three files");
    await page.locator("button.btn-send").click();
    const message = page.locator(".msg-user", { hasText: "three files" });
    await expect(message.locator(".attachment-chip")).toHaveCount(2, { timeout: 10_000 });
    await page.keyboard.press("Escape");

    // The markdown file opens rendered, placed among the message's files.
    await message.getByRole("button", { name: "Open notes.md" }).click();
    const viewer = page.getByRole("dialog");
    await expect(viewer.getByRole("heading", { name: "Preview heading" })).toBeVisible();
    await expect(viewer.getByTestId("viewer-position")).toHaveText("2 of 3");

    // → the zip, which the viewer cannot draw: a card that downloads it.
    await page.keyboard.press("ArrowRight");
    await expect(viewer.getByTestId("viewer-file-card")).toContainText("data.zip");
    await expect(viewer.getByTestId("viewer-position")).toHaveText("3 of 3");
    const [zip] = await Promise.all([
      page.waitForEvent("download"),
      viewer.getByTestId("viewer-file-card").getByRole("link", { name: "Download" }).click(),
    ]);
    expect(zip.suggestedFilename()).toBe("data.zip");

    // ← ← to the image, which is drawn, not downloaded.
    await page.keyboard.press("ArrowLeft");
    await page.keyboard.press("ArrowLeft");
    await expect(viewer.getByTestId("viewer-position")).toHaveText("1 of 3");
    const img = viewer.locator("img");
    await expect(img).toBeVisible();
    await expect.poll(() => img.evaluate((el: HTMLImageElement) => el.naturalWidth)).toBe(2);
    await page.keyboard.press("Escape");
    await expect(viewer).toHaveCount(0);

    // The thumbnail's own download button appears on hover and saves it.
    const thumb = message.locator(".attachment-thumb");
    const frame = await thumb.boundingBox();
    expect(frame!.width).toBeGreaterThanOrEqual(48);
    expect(frame!.height).toBeGreaterThanOrEqual(48);
    const save = thumb.locator(".attachment-download");
    await expect(save).toHaveCSS("opacity", "0");
    await thumb.hover();
    await expect(save).toHaveCSS("opacity", "1");
    const [shot] = await Promise.all([page.waitForEvent("download"), save.click()]);
    expect(shot.suggestedFilename()).toBe("shot.png");
    await expect(viewer).toHaveCount(0);
  });
});


// ---------------------------------------------------------------------------
// In-app file viewer (/showme — client-resolved, no MCP tool)
// ---------------------------------------------------------------------------
//
// Full-chain test: user types `/showme <reference>` → ChatView intercepts
// client-side → POST /api/sessions/{id}/showme/resolve → a one-shot model
// call interprets the reference in conversation context and returns a
// concrete path → ChatView calls openViewer(path) → FileViewerDialog fetches
// /api/sessions/{id}/files/meta then the bytes and dispatches to the
// markdown renderer.
//
// Real Claude is required (the resolver makes a one-shot model call). One
// scenario (markdown) is enough to validate the chain — per-renderer
// dispatch is covered by vitest in src/components/FileViewerDialog.test.tsx,
// per-extension classification by tests/test_file_viewer.py, and resolver
// failure modes by tests/test_showme_ai.py.

// ---------------------------------------------------------------------------
// Cross-turn background tasks (`octox bg run`)
// ---------------------------------------------------------------------------
//
// Full chain: model runs `octox bg run` → BgTaskChip renders in chat in the
// running state → bg subprocess completes → chip flips to completed via WS
// bg_completed event → session_manager.deliver_bg_result synthesizes a new
// user_message with the [bg-task-result] marker → frontend renders it as
// .msg-bg-result → claude --resume turn fires → model echoes the sentinel
// proving it consumed the auto-injection.
//
// Validates the load-bearing claim of this feature: bg state survives a
// per-turn `claude --print` death and the agent gets a follow-up turn.

test.describe("Native sub-agents @llm", () => {
  test.setTimeout(240_000);

  test("a Task run narrates itself in a card instead of a frozen tool call", async ({
    page,
    request,
  }) => {
    // Both CLIs can fan work out to a short-lived helper inside a turn.
    // Before this card the only trace was a tool call that sat there for
    // minutes (native-subagents.md §5).
    const wd = fs.mkdtempSync(path.join(os.tmpdir(), "octopus-subagent-e2e-"));
    const MARKER = "SUBAGENT-E2E-ZX9";
    try {
      fs.writeFileSync(path.join(wd, "notes.txt"), `alpha ${MARKER} gamma\n`);
      fs.writeFileSync(path.join(wd, "other.txt"), "nothing here\n");

      const sessRes = await request.post(`${API}/sessions`, {
        headers: {
          Authorization: `Bearer ${TOKEN}`,
          "Content-Type": "application/json",
        },
        data: { name: "Subagent E2E", working_dir: wd },
      });
      expect(sessRes.ok()).toBeTruthy();

      await login(page);
      await page
        .locator(".session-item .session-name", { hasText: "Subagent E2E" })
        .click();
      await expect(page.locator(".chat-header .crumb-current")).toHaveText(
        "Subagent E2E"
      );

      await page.locator(".chat-input-bar textarea").fill(
        'Use the Task tool with subagent_type "Explore" to find which file ' +
          `in this directory contains the token ${MARKER}. Report just the ` +
          "filename."
      );
      await page.locator("button.btn-send").click();

      // The card appears while the sub-agent is still working, names it,
      // and says what it is doing.
      const card = page.locator(".subagent-card").first();
      await expect(card).toBeVisible({ timeout: 120_000 });
      await expect(card.locator(".subagent-name")).toHaveText("Explore", {
        timeout: 120_000,
      });

      // The card opens to say what it has actually been doing — a spinner
      // and a token count can't answer that (native-subagents.md §5).
      await card.locator(".subagent-summary-row").click();
      await expect(card.locator(".subagent-step").first()).toBeVisible({
        timeout: 30_000,
      });
      await expect(card.locator(".subagent-prompt")).toContainText(MARKER);

      // …and ends up completed, carrying the answer.
      await expect(page.locator(".subagent-card.subagent-completed").first()).toBeVisible({
        timeout: 180_000,
      });
      await expect(
        page.locator(".subagent-card .subagent-summary").first()
      ).toContainText("notes.txt", { timeout: 30_000 });

      // Progress is live state, not history: nothing extra was written into
      // the transcript beyond the tool call the model made.
      const detail = await request.get(
        `${API}/sessions/${(await sessRes.json()).id}`,
        { headers: { Authorization: `Bearer ${TOKEN}` } }
      );
      const messages = (await detail.json()).messages as { type: string }[];
      expect(messages.some((m) => m.type === "subagent")).toBe(false);
    } finally {
      fs.rmSync(wd, { recursive: true, force: true });
    }
  });
});

test.describe("Cross-turn bg tasks @llm", () => {
  test.setTimeout(180_000);

  test("octox bg run: chip + auto follow-up turn round-trips", async ({
    page,
    request,
  }) => {
    // Per-test tmpdir for the session's working_dir. The bg subprocess
    // runs there; the chip should pick up its exit + output regardless.
    const wd = fs.mkdtempSync(path.join(os.tmpdir(), "octopus-bg-e2e-"));
    const SENTINEL = "BG-E2E-OK-58231";
    try {
      const sessRes = await request.post(`${API}/sessions`, {
        headers: {
          Authorization: `Bearer ${TOKEN}`,
          "Content-Type": "application/json",
        },
        data: { name: "Bg Run E2E", working_dir: wd },
      });
      expect(sessRes.ok()).toBeTruthy();

      await login(page);
      await page
        .locator(".session-item .session-name", { hasText: "Bg Run E2E" })
        .click();
      await expect(page.locator(".chat-header .crumb-current")).toHaveText("Bg Run E2E");

      // Be explicit so the model starts it in the background rather than
      // running the shell inline. The `octox` guide teaches `octox bg run`
      // for long tasks; with a 3s sleep we have to nudge it.
      const prompt =
        "Run this in your shell RIGHT NOW, exactly: " +
        `octox bg run 'sleep 3 && echo ${SENTINEL}' --description 'e2e probe'\n` +
        "After running it, say 'started' and end your turn. When the " +
        "follow-up bg-task-result turn arrives, reply by echoing " +
        `'${SENTINEL}' verbatim.`;
      await page.locator(".chat-input-bar textarea").fill(prompt);
      await page.locator("button.btn-send").click();

      // 1. Chip renders in the running state. The chip lives inside
      //    the tool_use block; .octo-bgtask-chip is on the wrapping div.
      const chip = startedBgChip(page);
      await expect(chip).toBeVisible({ timeout: 90_000 });
      await expect(chip).toContainText(/bg · (running|completed)/i, {
        timeout: 30_000,
      });

      // 2. Chip eventually flips to completed (after the 3s sleep +
      //    plumbing roundtrip).
      await expect(chip).toContainText(/bg · completed/i, { timeout: 30_000 });

      // 3. Synthesized user message arrives with the [bg-task-result]
      //    prefix — frontend renders that as .msg-bg-result.
      const bgResult = page.locator(".msg-bg-result").first();
      await expect(bgResult).toBeVisible({ timeout: 60_000 });
      await expect(bgResult).toContainText(/bg-task result/i);

      // 4. The follow-up assistant turn echoes the sentinel — proves
      //    the auto-injected turn drove the model end-to-end.
      await expect(
        page.locator(".msg-assistant .msg-content").last()
      ).toContainText(SENTINEL, { timeout: 60_000 });
    } finally {
      fs.rmSync(wd, { recursive: true, force: true });
    }
  });

  test("Cancel button on chip stops a running bg task and drives a follow-up turn", async ({
    page,
    request,
  }) => {
    // What this test proves end-to-end (no unit test reaches the UI button):
    //   1. While a bg task is running, the chip exposes a Cancel button.
    //   2. Clicking it hits POST /bg-tasks/{id}/cancel, which SIGTERMs the
    //      process and the manager marks the row status=`cancelled` (NOT
    //      `interrupted` — the latter is reserved for kills we didn't
    //      initiate, see server/bg_tasks.py:494-513).
    //   3. The bg_completed WS event flips the chip label to `cancelled`.
    //   4. deliver_bg_result still fires (cancel is a terminal state like
    //      any other), so the synthesized [bg-task-result] turn lands and
    //      the model gets a chance to react. Without this, a user-cancel
    //      would leave the conversation hanging mid-thought.
    const wd = fs.mkdtempSync(path.join(os.tmpdir(), "octopus-bg-cancel-"));
    const REPLY_SENTINEL = "CANCEL-HANDLED-71920";
    try {
      const sessRes = await request.post(`${API}/sessions`, {
        headers: {
          Authorization: `Bearer ${TOKEN}`,
          "Content-Type": "application/json",
        },
        data: { name: "Bg Idle Watchdog", working_dir: wd },
      });
      expect(sessRes.ok()).toBeTruthy();

      await login(page);
      await page
        .locator(".session-item .session-name", {
          hasText: "Bg Idle Watchdog",
        })
        .click();
      await expect(page.locator(".chat-header .crumb-current")).toHaveText(
        "Bg Idle Watchdog"
      );

      // sleep 60 is long enough that the cancel always wins the race —
      // even on a slow Playwright worker the click lands well inside the
      // first 5 s. The model's follow-up reply uses a sentinel so we can
      // distinguish "the cancel path drove the model" from "the model
      // already responded before cancel completed".
      const prompt =
        "Run this in your shell RIGHT NOW, exactly: " +
        "octox bg run sleep 60 --description 'cancel probe'\n" +
        "After running it, say 'started' and end your turn. When " +
        "the follow-up bg-task-result arrives describing a cancelled " +
        `task, reply with exactly '${REPLY_SENTINEL}' and nothing else.`;
      await page.locator(".chat-input-bar textarea").fill(prompt);
      await page.locator("button.btn-send").click();

      // Chip lands in `running`. The Cancel button is visible only
      // while running — title attribute is the most stable selector
      // (text 'Cancel' is also used inside several dialogs).
      const chip = startedBgChip(page);
      await expect(chip).toBeVisible({ timeout: 90_000 });
      await expect(chip).toContainText(/bg · running/i, { timeout: 30_000 });

      const cancelBtn = chip.locator(
        'button[title="Cancel this background task"]'
      );
      await expect(cancelBtn).toBeVisible();
      await cancelBtn.click();

      // bg_completed → store update → chip header flips. Label must be
      // `cancelled` specifically — `interrupted` would mean we hit the
      // SIGTERM-from-outside branch, not the user-initiated cancel path.
      await expect(chip).toContainText(/bg · cancelled/i, { timeout: 30_000 });
      // Cancel button gone once the task is no longer running (isRunning
      // toggle in BgTaskChip).
      await expect(cancelBtn).toHaveCount(0);

      // Auto-injected follow-up turn lands with status=cancelled in its
      // body. .msg-bg-result is what MessageBubble renders for the
      // [bg-task-result] prefix; the collapsed view shows the first
      // line, which is the "finished with status `cancelled`" summary.
      const bgResult = page.locator(".msg-bg-result").first();
      await expect(bgResult).toBeVisible({ timeout: 60_000 });
      await expect(bgResult).toContainText(/cancelled/i);

      // The model received the follow-up and produced a reply — proves
      // the cancel path still drives a model turn end-to-end, not just
      // a silent terminal state.
      await expect(
        page.locator(".msg-assistant .msg-content").last()
      ).toContainText(REPLY_SENTINEL, { timeout: 60_000 });
    } finally {
      fs.rmSync(wd, { recursive: true, force: true });
    }
  });
});

// ---------------------------------------------------------------------------
// Bg-task pipeline hardening (2026-05-18 work). Three things to prove end-
// to-end against the real Claude CLI + real bg worker:
//   * A bg task whose captured output exceeds the spill threshold
//     (~100 KB) is delivered to the model as an [octopus-large-prompt]
//     pointer, NOT inline — so execve never sees an oversized argv.
//   * A bg task that produces output and then goes silent past the idle
//     watchdog threshold lands with status=`interrupted` (chip label
//     reflects it), not `failed -15`.
// The auto-respawn fix for CLI premature-exit-after-tool-use is covered
// by unit tests; e2e can't reliably synthesize that race against the
// real CLI within a test's wall-clock budget.
// ---------------------------------------------------------------------------

test.describe("Bg-task pipeline hardening @llm", () => {
  test.setTimeout(180_000);

  test("large bg output is delivered to the model via spill pointer", async ({
    page,
    request,
  }) => {
    const wd = fs.mkdtempSync(path.join(os.tmpdir(), "octopus-bg-spill-"));
    // Sentinel small enough that, if the model echoes it back, we
    // know it actually Read the spilled file (the pointer prompt
    // itself doesn't contain the sentinel).
    const SENTINEL = "SPILL-OK-83472";
    try {
      const sessRes = await request.post(`${API}/sessions`, {
        headers: {
          Authorization: `Bearer ${TOKEN}`,
          "Content-Type": "application/json",
        },
        data: { name: "Bg Spill Pipeline", working_dir: wd },
      });
      expect(sessRes.ok()).toBeTruthy();

      await login(page);
      await page
        .locator(".session-item .session-name", { hasText: "Bg Spill Pipeline" })
        .click();
      await expect(page.locator(".chat-header .crumb-current")).toHaveText(
        "Bg Spill Pipeline"
      );

      // A script that prints ~120 KB of filler followed by the sentinel.
      // 120 KB > LARGE_PROMPT_THRESHOLD_BYTES (100 KB) so the
      // bg-task-result prompt MUST be spilled to a file. Written to the
      // working dir so the command the model runs has nothing to quote.
      fs.writeFileSync(
        path.join(wd, "spill.py"),
        // The sentinel is computed, so reading the script does not give it
        // away: only the spilled output carries it.
        'print("X" * 120000)\nprint("SPILL-OK-" + str(83000 + 472))\n',
      );
      const prompt =
        "Run this in your shell RIGHT NOW, exactly: " +
        "octox bg run python3 spill.py --description 'spill probe'\n" +
        "After running it, say 'started' and end your turn. When the follow-up " +
        "bg-task-result arrives, follow its instructions to Read the " +
        `referenced file, then reply with the line containing '${SENTINEL}'.`;
      await page.locator(".chat-input-bar textarea").fill(prompt);
      await page.locator("button.btn-send").click();

      // Chip eventually flips to completed — proves no E2BIG at spawn
      // (the pre-spill argv path would have crashed execve here).
      const chip = startedBgChip(page);
      await expect(chip).toBeVisible({ timeout: 90_000 });
      await expect(chip).toContainText(/bg · completed/i, { timeout: 60_000 });

      // The injected user-turn message renders as .msg-bg-result.
      // Note: by design, persistence keeps the *original* user
      // message body (the 120 KB framed result) so chat history is
      // faithful to what the user "sent". The pointer is only what
      // the backend CLI sees — the frontend sees the full content
      // (possibly truncated to first line by the UI).
      const bgResult = page.locator(".msg-bg-result").first();
      await expect(bgResult).toBeVisible({ timeout: 60_000 });

      // The model received the spill pointer (NOT the 120 KB inline),
      // Read the file as instructed, and surfaced the sentinel — this
      // is the load-bearing claim: a prompt over MAX_ARG_STRLEN
      // round-trips through the bg pipeline without E2BIG and the
      // model still produces a coherent reply tied to the captured
      // output.
      await expect(
        page.locator(".msg-assistant .msg-content").last()
      ).toContainText(SENTINEL, { timeout: 90_000 });
    } finally {
      fs.rmSync(wd, { recursive: true, force: true });
    }
  });
});

test.describe("File viewer (/showme) @llm", () => {
  test.setTimeout(180_000);

  test("/showme on a markdown file opens the viewer with rendered content", async ({
    page,
    request,
  }) => {
    // Stage a working_dir with a markdown file the model can resolve.
    // Using a per-test tmpdir keeps us isolated from anything else
    // running on the box. tmpdir is on the same filesystem as the
    // server since both share this host, so path sandbox checks work
    // as in production.
    const wd = fs.mkdtempSync(path.join(os.tmpdir(), "octopus-viewer-e2e-"));
    fs.writeFileSync(
      path.join(wd, "intro.md"),
      "# Octopus Viewer\n\nThis is the **intro** doc rendered live.\n"
    );

    try {
      const sessRes = await request.post(`${API}/sessions`, {
        headers: {
          Authorization: `Bearer ${TOKEN}`,
          "Content-Type": "application/json",
        },
        data: { name: "Viewer Showme Test", working_dir: wd },
      });
      expect(sessRes.ok()).toBeTruthy();

      await login(page);
      await page
        .locator(".session-item .session-name", {
          hasText: "Viewer Showme Test",
        })
        .click();
      await expect(page.locator(".chat-header .crumb-current")).toHaveText(
        "Viewer Showme Test"
      );

      // Send the slash command. ChatView intercepts /showme client-side
      // and POSTs to the resolver, which runs a one-shot model call.
      // No model turn appears in the chat — the dialog opens directly.
      await page
        .locator(".chat-input-bar textarea")
        .fill("/showme intro.md");
      await page.locator("button.btn-send").click();

      // Dialog opens once the resolver returns the concrete path. Radix
      // Dialog renders role=dialog on the content node; the data-state
      // attribute flips to "open" when mounted.
      const dialog = page.locator('[role="dialog"][data-state="open"]');
      await expect(dialog).toBeVisible({ timeout: 90_000 });

      // Header surfaces the filename.
      await expect(dialog).toContainText("intro.md");

      // Markdown renderer turns # into an <h1>, and the bold span lands
      // as a <strong>. Asserting both proves we mounted the markdown
      // body (not e.g. the plain-text fallback) and that the file
      // bytes actually rendered.
      await expect(
        dialog.locator("h1", { hasText: "Octopus Viewer" })
      ).toBeVisible({ timeout: 15_000 });
      await expect(dialog.locator("strong", { hasText: "intro" })).toBeVisible();

      // Close button (aria-label="Close") returns the dialog state to closed.
      await dialog.locator('button[aria-label="Close"]').click();
      await expect(page.locator('[role="dialog"][data-state="open"]')).toHaveCount(
        0
      );
    } finally {
      // Clean up the tmpdir whatever the test result.
      fs.rmSync(wd, { recursive: true, force: true });
    }
  });
});


// ---------------------------------------------------------------------------
// Composer + transcript affordances: message time, history recall, /model
// ---------------------------------------------------------------------------

test.describe("Message timestamps", () => {
  // A long turn reads as an ordered list with no clock in it, so "did that tool
  // call take four minutes or forty" was unanswerable after the fact.
  //
  // The first version of this test asserted only that a *user* message's label
  // appeared, and shipped two faults it could not see: the label was positioned
  // in the gap ABOVE its row, so it bled onto the message above (and the
  // agent's looked missing), and on a user row it was drawn on top of the
  // "Rewind to here" button. Both are geometry, so this measures geometry —
  // where the box actually lands, for both roles.
  /** The label's box, and what it must not be sitting on. */
  async function boxes(row: import("@playwright/test").Locator) {
    const time = row.locator("time.message-time");
    await row.hover();
    await expect(time).toHaveCSS("opacity", "1");
    const t = (await time.boundingBox())!;
    const r = (await row.boundingBox())!;
    // Glyph extent, not the container's box: padding keeps text out of the
    // corner while the box still reaches the row's edge.
    const overText = await row
      .locator(".msg-content")
      .first()
      .evaluate((el, b) => {
        const range = document.createRange();
        range.selectNodeContents(el);
        return Array.from(range.getClientRects()).filter(
          (x) =>
            x.left < b.x + b.width &&
            b.x < x.right &&
            x.top < b.y + b.height &&
            b.y < x.bottom
        ).length;
      }, t);
    return { t, r, overText };
  }

  /** Every box in the row that paints a border or a fill, and whether the chip
   *  is sitting on its top edge. A filled chip on a 1px stroke breaks the
   *  outline of the very box it is labelling — which is how it shipped. */
  async function onAnyBorder(row: import("@playwright/test").Locator) {
    return row.evaluate((el) => {
      const time = el.querySelector("time.message-time") as HTMLElement | null;
      if (!time) return [];
      const t = time.getBoundingClientRect();
      const offenders: string[] = [];
      el.querySelectorAll("*").forEach((node) => {
        if (node === time) return;
        const cs = getComputedStyle(node as Element);
        const stroke = parseFloat(cs.borderTopWidth) || 0;
        const filled =
          cs.backgroundColor !== "rgba(0, 0, 0, 0)" &&
          !cs.backgroundColor.includes("/ 0)");
        if (!stroke && !filled) return;
        const b = (node as Element).getBoundingClientRect();
        const intersects =
          t.left < b.right && b.left < t.right && t.top < b.bottom && b.top < t.bottom;
        if (intersects && t.top <= b.top + Math.max(1, stroke) && t.bottom > b.top) {
          offenders.push((node as Element).className.toString().slice(0, 40));
        }
      });
      return offenders;
    });
  }

  test("both roles reveal their time, inside their own row and over nothing", async ({
    page,
    request,
  }) => {
    await importSessionApi(request, "Timed Session", [
      { role: "user", type: "text", content: "when did this happen" },
      { role: "assistant", type: "text", content: "the agent's answer here" },
      {
        role: "assistant",
        type: "tool_use",
        tool_name: "Read",
        tool_input: { file_path: "/tmp/x" },
        tool_use_id: "t1",
      },
      { role: "user", type: "tool_result", tool_use_id: "t1", content: "file body" },
    ]);
    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Timed Session" })
      .click();

    const user = page.locator(".msg-row", { hasText: "when did this happen" });
    const agent = page.locator(".msg-row", { hasText: "the agent's answer here" });

    // Hidden until hovered, and a real ISO value behind the clock text.
    const userTime = user.locator("time.message-time");
    await expect(userTime).toHaveCount(1);
    await expect(userTime).toHaveCSS("opacity", "0");
    await expect(userTime).toHaveAttribute("datetime", /\d{4}-\d{2}-\d{2}T/);
    await expect(userTime).toHaveAttribute("title", /.+/);

    for (const [label, row] of [["user", user], ["agent", agent]] as const) {
      const { t, r, overText } = await boxes(row);
      // Inside its OWN row: floated above, it labelled the message above it.
      expect(t.y, `${label}: starts before its row`).toBeGreaterThanOrEqual(r.y - 0.5);
      expect(
        t.y + t.height,
        `${label}: extends past its row`
      ).toBeLessThanOrEqual(r.y + r.height + 0.5);
      expect(overText, `${label}: the label is sitting on the message text`).toBe(0);
      // A clock, not an ISO string.
      await expect(row.locator("time.message-time")).toHaveText(
        /^\d{2}:\d{2}$|^\w{3} \d+ \d{2}:\d{2}$/
      );
    }

    // Bordered shapes — the tool card and its result — are the ones whose
    // outline a flush chip broke. Checked across every row, not just the two
    // text ones, because that is the class of fault rather than the instance.
    const rows = page.locator(".msg-row");
    for (let i = 0; i < (await rows.count()); i++) {
      const row = rows.nth(i);
      await row.hover();
      // Measured once the hover has settled: mid-fade, a hover fill is still
      // transparent and a chip sitting on it went unseen one run in several.
      const time = row.locator("time.message-time");
      if (await time.count()) await expect(time).toHaveCSS("opacity", "1");
      await page.waitForFunction(
        (el) => el.getAnimations({ subtree: true }).length === 0,
        await row.elementHandle()
      );
      expect(
        await onAnyBorder(row),
        `row ${i}: the time chip is sitting on a box's border`
      ).toEqual([]);
    }

    // And it does not cover the affordance that shares that corner.
    const { t } = await boxes(user);
    const fork = (await user.locator(".fork-from-here").boundingBox())!;
    const hits =
      t.x < fork.x + fork.width &&
      fork.x < t.x + t.width &&
      t.y < fork.y + fork.height &&
      fork.y < t.y + t.height;
    expect(hits, "the time is drawn over 'Rewind to here'").toBe(false);
  });
});

test.describe("Message timestamps on a live turn @llm", () => {
  test.describe.configure({ timeout: 180_000 });

  // The imported case above cannot see this one: a live reply arrives over the
  // WebSocket, so its time has to ride on the event rather than come from a
  // snapshot. That is the message the user actually hovers mid-task.
  test("an agent's reply carries its time without a reload", async ({
    page,
    request,
  }) => {
    await createSessionApi(request, "Live Timed");
    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Live Timed" })
      .click();

    const input = page.locator(".chat-input-bar textarea");
    await input.fill("Reply with exactly: PONG. No tools.");
    await page.locator("button.btn-send").click();
    // The reply first: the status still reads "idle" from before the send
    // until the server says the turn is running, so waiting on it alone could
    // pass before the turn had begun.
    await expect(page.locator(".msg-assistant", { hasText: "PONG" })).toBeVisible({ timeout: 150_000 });
    await expect(page.locator(".session-item.active .session-status")).toHaveText(
      "idle",
      { timeout: 150_000 }
    );

    const reply = page.locator(".msg-row", { has: page.locator(".msg-assistant") }).last();
    const time = reply.locator("time.message-time");
    await expect(time).toHaveCount(1);
    await expect(time).toHaveAttribute("datetime", /\d{4}-\d{2}-\d{2}T/);
    await reply.hover();
    await expect(time).toHaveCSS("opacity", "1");
  });
});

test.describe("Composer history", () => {
  // ArrowUp walks back through what you sent, the way every shell does.
  test("ArrowUp recalls previous messages and ArrowDown returns the draft", async ({
    page,
    request,
  }) => {
    await importSessionApi(request, "History Session", [
      { role: "user", type: "text", content: "first thing I asked" },
      { role: "assistant", type: "text", content: "an answer" },
      { role: "user", type: "text", content: "second thing I asked" },
      // Never typed by the user: injected turns must not be recallable.
      { role: "user", type: "text", content: "[bg-task-result] output here" },
    ]);
    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "History Session" })
      .click();
    // History is what the transcript holds, so it is recallable once the
    // transcript has loaded — pressing ArrowUp before then raced the fetch.
    await expect(
      page.locator(".chat-messages .msg-user", { hasText: "second thing I asked" })
    ).toBeVisible();

    const box = page.locator(".chat-input-bar textarea");
    await box.click();
    await box.fill("a draft I was writing");

    await box.press("ArrowUp");
    await expect(box).toHaveValue("second thing I asked");
    await box.press("ArrowUp");
    await expect(box).toHaveValue("first thing I asked");
    // At the oldest it stays put rather than falling through to the caret.
    await box.press("ArrowUp");
    await expect(box).toHaveValue("first thing I asked");

    await box.press("ArrowDown");
    await expect(box).toHaveValue("second thing I asked");
    await box.press("ArrowDown");
    await expect(box).toHaveValue("a draft I was writing");
    await box.fill("");
  });
});

test.describe("/model", () => {
  // Per session, not per agent: a stronger model for one hard question is not a
  // reason to re-point every session the agent owns.
  test("sets the session's model, and the picker offers the way back", async ({
    page,
    request,
  }) => {
    await importSessionApi(request, "Model Session", [
      { role: "user", type: "text", content: "hello" },
    ]);
    await login(page);
    await page
      .locator(".session-item .session-name", { hasText: "Model Session" })
      .click();

    const box = page.locator(".chat-input-bar textarea");
    await box.click();

    // With an argument there is whitespace, so the slash menu is closed and one
    // Enter sends.
    await box.fill("/model opus");
    await box.press("Enter");
    await expect(
      page.locator(".msg-notice, .msg", { hasText: "Model for this session: opus" })
    ).toBeVisible();

    // Bare `/model` opens the picker on one Enter (interaction-review.md §2.9).
    await box.fill("/model");
    await box.press("Enter");
    const dialog = page.locator(".model-picker-dialog");
    await expect(dialog).toBeVisible();
    await expect(dialog.locator(".btn-model-option").first()).toContainText(
      "Agent default"
    );
    await dialog.locator(".btn-model-option", { hasText: "Agent default" }).click();
    await expect(dialog).toBeHidden();
    await expect(
      page.locator(".msg-notice, .msg", { hasText: "the agent's default" })
    ).toBeVisible();
  });
});

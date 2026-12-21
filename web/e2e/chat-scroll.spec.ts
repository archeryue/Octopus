import { test, expect, type Page, type APIRequestContext } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";

// A session opens at its newest message and stays there
// (docs/plans/chat-scroll.md §9). Every case asserts the gap to the bottom —
// scrollHeight − scrollTop − clientHeight — not that the last message is
// "visible": a message can be visible from the middle of the screen, which is
// exactly the bug these tests exist for.
//
// Cases tagged @webkit also run under mobile Safari's engine (the
// `mobile-safari` project), because the iPhone and iPad are where this is read
// most.

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const AT_BOTTOM = 2;

// Every session this spec makes is named "Scroll …"; remove them afterwards.
test.afterAll(async ({ request }) => {
  const res = await request.get(`${API}/sessions`, { headers: { Authorization: `Bearer ${TOKEN}` } });
  if (!res.ok()) return;
  for (const s of (await res.json()) as { id: string; name: string }[]) {
    if (s.name.startsWith("Scroll ")) {
      await request
        .delete(`${API}/sessions/${s.id}`, { headers: { Authorization: `Bearer ${TOKEN}` }, timeout: 3_000 })
        .catch(() => {});
    }
  }
});

async function login(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
}

async function importSession(
  request: APIRequestContext,
  name: string,
  messages: Record<string, unknown>[]
): Promise<string> {
  const res = await request.post(`${API}/sessions/import`, {
    headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
    data: { name, working_dir: "/tmp", messages },
  });
  expect(res.ok()).toBeTruthy();
  return (await res.json()).id;
}

/** Open a session the way a person does — through the sidebar (or, on a
 * phone, its drawer). */
async function open(page: Page, name: string) {
  const item = page.locator(".session-item .session-name", { hasText: name });
  const menu = page.locator(".btn-menu").first();
  if (await menu.isVisible()) {
    await menu.click();
    await page.waitForTimeout(300);
  }
  const row = page.locator(".agent-item", { hasText: "Octo" });
  if ((await row.locator(".agent-fold.rotate-90").count()) === 0) await row.click();
  await item.click();
  await expect(page.locator(".chat-header .crumb-current")).toHaveText(name);
}

const gap = (page: Page) =>
  page
    .locator(".chat-messages")
    .evaluate((el) => Math.round(el.scrollHeight - el.scrollTop - el.clientHeight));

/** The gap as painted, in every frame that shows streamed text — recorded in
 * the page, because a short answer can stream in between two looks from out
 * here. Streamed text grows the footer in a
 * task of its own, and the chat closes the gap in its ResizeObserver callback
 * — after layout, before paint — so between the two a plain read (`gap`)
 * can see a line the reader never does. An observer made here gets its first
 * callback in the next frame, after the chat's own (callbacks run in the
 * order the observers were made), so what it reads is what is on screen. */
const recordStreamingGaps = (page: Page) =>
  page.locator(".chat-messages").evaluate((el) => {
    const gaps: number[] = [];
    (window as unknown as { __gaps: number[] }).__gaps = gaps;
    const frame = () => {
      if (document.querySelector('[data-testid="streaming-text"]')) {
        const ro = new ResizeObserver(() => {
          ro.disconnect();
          gaps.push(Math.round(el.scrollHeight - el.scrollTop - el.clientHeight));
        });
        ro.observe(el);
      }
      requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
  });
const streamingGaps = (page: Page) =>
  page.evaluate(() => (window as unknown as { __gaps: number[] }).__gaps);

/** At the bottom *of a loaded transcript*: an empty list is at its bottom
 * too, and under load a check made before the messages arrive passes for the
 * wrong reason. */
async function expectAtBottom(page: Page, timeout = 10_000) {
  await expect
    .poll(
      () =>
        page.locator(".chat-messages").evaluate((el) =>
          el.querySelectorAll(".msg").length > 0 && el.scrollHeight > el.clientHeight + 100
            ? Math.round(el.scrollHeight - el.scrollTop - el.clientHeight)
            : Number.POSITIVE_INFINITY
        ),
      { timeout }
    )
    .toBeLessThanOrEqual(AT_BOTTOM);
}

/** Where the message at the top of the screen sits, by its text — what the
 * reader sees. `scrollTop` alone is not that: the list corrects estimated
 * heights above the viewport by moving it, and the screen does not change. */
const topMessage = (page: Page) =>
  page.locator(".chat-messages").evaluate((el) => {
    const box = el.getBoundingClientRect();
    const first = Array.from(el.querySelectorAll(".msg")).find(
      (m) => m.getBoundingClientRect().bottom > box.top + 1
    ) as HTMLElement | undefined;
    return first
      ? { text: (first.textContent || "").slice(0, 60), top: Math.round(first.getBoundingClientRect().top - box.top) }
      : null;
  });

/** The first message on screen that is not a folded run of steps — words that
 *  stay as they are when an older page lands — and where it sits. */
const steadyTopMessage = (page: Page) =>
  page.locator(".chat-messages").evaluate((el) => {
    const box = el.getBoundingClientRect();
    const first = Array.from(el.querySelectorAll(".msg-content")).find((m) => {
      const r = m.getBoundingClientRect();
      return r.top >= box.top && r.bottom <= box.bottom && !m.closest("[data-testid=steps-row]");
    }) as HTMLElement | undefined;
    return first
      ? { text: (first.textContent || "").trim(), top: Math.round(first.getBoundingClientRect().top - box.top) }
      : null;
  });

/** Where the message with exactly these words sits now, or null. */
const messageTop = (page: Page, text: string) =>
  page.locator(".chat-messages").evaluate((el, text) => {
    const box = el.getBoundingClientRect();
    const m = Array.from(el.querySelectorAll(".msg-content")).find((x) => (x.textContent || "").trim() === text);
    return m ? Math.round(m.getBoundingClientRect().top - box.top) : null;
  }, text);

const LONG = Array.from({ length: 10 }, (_, i) =>
  `Paragraph ${i}: ` + "the agent explains its reasoning at some length. ".repeat(8)
).join("\n\n");

function transcript(tag: string, pairs: number, last?: string): Record<string, unknown>[] {
  const out: Record<string, unknown>[] = [];
  for (let i = 0; i < pairs; i++) {
    out.push({ role: "user", type: "text", content: `${tag}-q${i}` });
    out.push({ role: "assistant", type: "text", content: i % 2 ? LONG : `${tag}-a${i}` });
  }
  if (last) out.push({ role: "assistant", type: "text", content: last });
  return out;
}

/** A transcript where most of every turn is an Agent's routine steps —
 * commands and their output — between what it says: each turn folds into
 * text, one row of steps, text (interaction-review.md §2.16). */
function stepsTranscript(tag: string, turns: number): Record<string, unknown>[] {
  const out: Record<string, unknown>[] = [];
  for (let i = 0; i < turns; i++) {
    out.push({ role: "user", type: "text", content: `${tag}-q${i}` });
    out.push({ role: "assistant", type: "text", content: `${tag}-working${i}` });
    for (let k = 0; k < 4; k++) {
      const id = `${tag}-t${i}-${k}`;
      // Claude Code records its thinking between steps; drawn as nothing, it
      // must neither split the run nor leave a gap.
      out.push({ role: "assistant", type: "thinking", content: `thinking ${k}` });
      out.push({ role: "assistant", type: "tool_use", tool_name: "Bash", tool_use_id: id, tool_input: { command: `ls step${k}` } });
      out.push({ role: "user", type: "tool_result", tool_use_id: id, content: "x\n".repeat(30) });
    }
    out.push({ role: "assistant", type: "text", content: i % 3 ? `${tag}-a${i}` : LONG });
  }
  return out;
}

/** A finger going down on, or lifting off, the transcript. Chromium builds a
 * real `Touch`; WebKit has no `Touch` constructor ("Illegal constructor"), so
 * there it is a plain event of the same type. The anchor reads only the type
 * — that a finger is down, not where — so both say the same thing to it. */
const finger = (page: Page, type: "touchstart" | "touchend") =>
  page.locator(".chat-messages").evaluate((el, type) => {
    let event: Event;
    try {
      const t = new Touch({ identifier: 1, target: el, clientX: 100, clientY: 300 });
      event = new TouchEvent(type, {
        touches: type === "touchend" ? [] : [t],
        changedTouches: [t],
        bubbles: true,
      });
    } catch {
      event = new Event(type, { bubbles: true });
    }
    el.dispatchEvent(event);
  }, type);

/** Whether a message with exactly this text is wholly on screen — not merely
 * rendered: the list renders 400px past each edge (`increaseViewportBy`). */
const onScreen = (page: Page, text: string) =>
  page.locator(".chat-messages").evaluate((el, text) => {
    const box = el.getBoundingClientRect();
    return Array.from(el.querySelectorAll(".msg-content")).some((m) => {
      if ((m.textContent || "").trim() !== text) return false;
      const r = m.getBoundingClientRect();
      return r.height > 0 && r.top >= box.top && r.bottom <= box.bottom;
    });
  }, text);

/** Scroll up as a reader does: the wheel, or a finger drag on a phone. */
async function leaveBottom(page: Page, touch: boolean) {
  const scroller = page.locator(".chat-messages");
  if (!touch) {
    await scroller.hover();
    await page.mouse.wheel(0, -1500);
    return;
  }
  await finger(page, "touchstart");
  await scroller.evaluate((el) => { el.scrollTop -= 1500; });
  await page.waitForTimeout(50);
  await finger(page, "touchend");
}

/** Grow the newest message by `px`, as late content does (an image arriving,
 * a card filling in) — measured by the list like any other change. */
const growNewest = (page: Page, px: number) =>
  page.evaluate((px) => {
    const msgs = document.querySelectorAll(".chat-messages .msg");
    const msg = msgs[msgs.length - 1] as HTMLElement;
    // Into the message's content column: `.msg` itself is a flex *row*
    // (avatar beside content), where a tall child only adds a column and
    // grows nothing unless it is taller than the message already is.
    const last = (msg.querySelector(".msg-content") as HTMLElement | null) ?? msg;
    const pad = document.createElement("div");
    pad.className = "test-growth";
    pad.style.height = `${px}px`;
    last.appendChild(pad);
  }, px);

test.describe("Chat scroll", () => {
  test("@webkit images that arrive late leave the view at the bottom", async ({ page, request }) => {
    const md = Array.from({ length: 4 }, (_, i) => `![chart ${i}](${E2E_SERVER}/scroll-test-${i}.png)`).join("\n\n");
    await importSession(request, "Scroll Late Images", transcript("img", 40, md));
    await page.route("**/scroll-test-*.png", async (route) => {
      await new Promise((r) => setTimeout(r, 800));
      await route.fulfill({
        status: 200,
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300"><rect width="400" height="300" fill="#2563b8"/></svg>',
      });
    });
    await login(page);
    await open(page, "Scroll Late Images");
    await expectAtBottom(page);
    await page.waitForTimeout(1_500); // the images have landed
    await expectAtBottom(page, 1_000);
  });

  test("content that grows after the open is followed", async ({ page, request }) => {
    await importSession(request, "Scroll Growth", transcript("grow", 40));
    await login(page);
    await open(page, "Scroll Growth");
    await expectAtBottom(page);
    await growNewest(page, 900);
    await expectAtBottom(page);
  });

  test("bg-task chips whose records arrive late leave the view at the bottom", async ({ page, request }) => {
    const msgs = transcript("bg", 30);
    // Two as `octox bg run` shell calls (the server reads them as `octox` on the
    // way out), two as the `mcp__bg__run` calls of transcripts from before it.
    for (let i = 0; i < 4; i++) {
      msgs.push(
        i % 2 === 0
          ? { role: "assistant", type: "tool_use", tool_name: "Bash", tool_use_id: `tu-${i}`,
              tool_input: { command: `octox bg run make test-${i} --description test-${i}` } }
          : { role: "assistant", type: "tool_use", tool_name: "mcp__bg__run",
              tool_use_id: `tu-${i}`, tool_input: { command: `make test-${i}` } },
      );
    }
    await importSession(request, "Scroll Late Chips", msgs);
    await page.route("**/bg-tasks**", async (route) => {
      await new Promise((r) => setTimeout(r, 800));
      await route.continue();
    });
    await login(page);
    await open(page, "Scroll Late Chips");
    await expectAtBottom(page);
    await page.waitForTimeout(1_500);
    await expectAtBottom(page, 1_000);
  });

  test("scrolled up, growth below does not move the message being read", async ({ page, request }) => {
    await importSession(request, "Scroll Reading", transcript("read", 40));
    await login(page);
    await open(page, "Scroll Reading");
    await expectAtBottom(page);
    const scroller = page.locator(".chat-messages");
    await scroller.hover();
    await page.mouse.wheel(0, -1500);
    await page.waitForTimeout(800); // let the list measure what came into view
    const before = await topMessage(page);
    await growNewest(page, 900);
    await page.waitForTimeout(500);
    expect(await topMessage(page)).toEqual(before);
  });

  test("@webkit leaving the bottom shows Latest, which brings it back", async ({ page, request }) => {
    await importSession(request, "Scroll Latest", transcript("latest", 40));
    await login(page);
    await open(page, "Scroll Latest");
    await expectAtBottom(page);
    await expect(page.locator(".btn-latest")).toHaveCount(0);
    // The reader's own scroll: a wheel on a desktop, a finger on a phone —
    // both are intent, a scrollTop change alone is not.
    await leaveBottom(page, test.info().project.use.isMobile === true);
    await expect(page.locator(".chat-scroll-area")).toHaveAttribute("data-stuck", "false");
    await expect(page.locator(".btn-latest")).toBeVisible();
    await page.locator(".btn-latest").click();
    await expectAtBottom(page);
    await expect(page.locator(".btn-latest")).toHaveCount(0);
  });

  test("a reconnect keeps the bottom, and keeps pages already loaded", async ({ page, request }) => {
    await page.addInitScript(() => {
      const Native = window.WebSocket;
      (window as unknown as { __sockets: WebSocket[] }).__sockets = [];
      window.WebSocket = class extends Native {
        constructor(url: string | URL, p?: string | string[]) {
          super(url, p);
          (window as unknown as { __sockets: WebSocket[] }).__sockets.push(this);
        }
      } as typeof WebSocket;
    });
    await importSession(request, "Scroll Reconnect", transcript("rc", 80)); // 160 messages: 100 + 60
    await login(page);
    await open(page, "Scroll Reconnect");
    await expectAtBottom(page);

    const dropSocket = () =>
      page.evaluate(() =>
        (window as unknown as { __sockets: WebSocket[] }).__sockets
          .filter((s) => s.url.includes("/ws?token"))
          .forEach((s) => s.close())
      );

    await dropSocket();
    await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
    await expectAtBottom(page);

    // Back through the older page, then a reconnect: the page stays loaded and
    // the message on screen stays on screen.
    const scroller = page.locator(".chat-messages");
    await scroller.hover();
    for (let i = 0; i < 40 && (await page.getByText("rc-q0", { exact: true }).count()) === 0; i++) {
      await page.mouse.wheel(0, -4000);
      await page.waitForTimeout(150);
    }
    await expect(page.getByText("rc-q0", { exact: true })).toBeVisible({ timeout: 10_000 });
    await dropSocket();
    await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
    await page.waitForTimeout(800);
    await expect(page.getByText("rc-q0", { exact: true })).toBeVisible();
    expect(await page.getByText("rc-q0", { exact: true }).count()).toBe(1);
  });

  test("selecting text pauses following until the selection is let go", async ({ page, request }) => {
    // A name of its own per run, so a repeated run opens its own conversation.
    const name = `Scroll Selecting ${Date.now()}`;
    await importSession(request, name, transcript("sel", 30));
    await login(page);
    await open(page, name);
    await expectAtBottom(page);
    const scroller = page.locator(".chat-messages");
    await page.evaluate(() => {
      const msgs = document.querySelectorAll(".chat-messages .msg");
      const range = document.createRange();
      range.selectNodeContents(msgs[msgs.length - 1]);
      document.getSelection()!.removeAllRanges();
      document.getSelection()!.addRange(range);
    });
    await page.waitForTimeout(200);
    const before = await scroller.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight);
    await growNewest(page, 600);
    await page.waitForTimeout(400);
    // Not followed: the growth is all below the screen now.
    expect(await gap(page)).toBeGreaterThanOrEqual(before + 500);
    await page.evaluate(() => document.getSelection()!.removeAllRanges());
    await expectAtBottom(page);
  });
});

test.describe("Chat scroll over folded steps", () => {
  test("@webkit a transcript of mostly folded steps opens at its newest message", async ({ page, request }) => {
    await importSession(request, "Scroll Steps Open", stepsTranscript("steps", 20));
    await login(page);
    await open(page, "Scroll Steps Open");
    await expectAtBottom(page);
    // The steps are folded, one row a turn, and the last answer is on screen.
    await expect(page.locator(".chat-messages [data-testid=steps-row]").first()).toBeVisible();
    await expect(page.locator(".chat-messages .steps-body")).toHaveCount(0);
    // Waited for, not read once: the bottom is reached a frame before the
    // newest answer's measured height settles, and under load a single read
    // landed between the two (2026-12-16).
    await expect.poll(() => onScreen(page, "steps-a19"), { timeout: 5_000 }).toBe(true);
    // Opening the newest run, at the bottom, keeps the bottom.
    const rows = page.locator(".chat-messages [data-testid=steps-row] .steps-header");
    await rows.last().click();
    await expect(page.locator(".chat-messages .steps-body")).toHaveCount(1);
    await expect(page.locator(".chat-messages .steps-body .msg-tool")).toHaveCount(4);
    await expectAtBottom(page);
  });

  test("paging back over folded steps holds the view, and the run on the seam is one row", async ({ page, request }) => {
    test.setTimeout(120_000);
    // 50 turns of 11 messages: the open returns the newest 200, the rest wait.
    await importSession(request, "Scroll Steps Paging", stepsTranscript("sp", 50));
    let requested = false;
    let release!: () => void;
    const released = new Promise<void>((r) => (release = r));
    await page.route("**/messages?before_seq=*", async (route) => {
      requested = true;
      await released;
      await route.continue();
    });
    await login(page);
    await open(page, "Scroll Steps Paging");
    await expectAtBottom(page);
    const scroller = page.locator(".chat-messages");
    for (let i = 0; i < 200 && !requested; i++) {
      await scroller.hover();
      await page.mouse.wheel(0, -2000);
      await page.waitForTimeout(30);
    }
    expect(requested).toBe(true);
    await page.waitForTimeout(300);
    // The reader's place, by a message whose words cannot change: not a
    // folded run, whose summary grows when the page brings the rest of a
    // turn the seam had cut ("Ran 3 commands" becomes "Ran 4 commands").
    // Read off the folded row, that change failed this test whenever the
    // wheel stopped on the seam (2026-12-21).
    const before = await steadyTopMessage(page);
    expect(before).not.toBeNull();
    const landed = page.waitForResponse("**/messages?before_seq=*");
    release();
    await landed;
    await page.waitForTimeout(500);
    const after = await messageTop(page, before!.text);
    expect(after, "the message on screen is still there").not.toBeNull();
    expect(Math.abs(after! - before!.top), "the view moved when the page landed").toBeLessThanOrEqual(200);
    // Every turn is one folded row: none split where the page joined.
    await expect
      .poll(() => scroller.evaluate((el) => {
        const texts = Array.from(el.querySelectorAll(".msg-content")).map((m) => (m.textContent || "").trim());
        return texts.filter((x) => /^sp-working\d+$/.test(x)).length;
      }))
      .toBeGreaterThan(0);
    const counts = await scroller.evaluate((el) =>
      Array.from(el.querySelectorAll("[data-testid=steps-row] .steps-summary")).map((s) => s.textContent)
    );
    for (const c of counts) expect(c).toBe("Ran 4 commands");
  });
});

test.describe("Chat scroll on a phone", () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });

  test("@webkit a finger drag up releases; a fling back to the end re-engages", async ({ page, request }) => {
    await importSession(request, "Scroll Touch", transcript("touch", 40));
    await login(page);
    await open(page, "Scroll Touch");
    await expectAtBottom(page);
    const scroller = page.locator(".chat-messages");
    const touch = (type: "touchstart" | "touchend") => finger(page, type);

    await touch("touchstart");
    await scroller.evaluate((el) => { el.scrollTop -= 1500; });
    await touch("touchend");
    await page.waitForTimeout(600);
    const before = await topMessage(page);
    await growNewest(page, 600);
    await page.waitForTimeout(400);
    expect(await topMessage(page)).toEqual(before);

    // Back to within reach of the end, then let go: anchored again.
    await touch("touchstart");
    await scroller.evaluate((el) => { el.scrollTop = el.scrollHeight - el.clientHeight - 40; });
    await touch("touchend");
    await expectAtBottom(page);
    await growNewest(page, 400);
    await expectAtBottom(page);
  });

  test("@webkit dragging to the top pages back, and the view holds when the page lands", async ({ page, request }) => {
    // On a phone each long assistant message is ~2,600px tall, so this is a
    // long way to drag — and mobile Safari's engine is where §3.5 was found.
    test.setTimeout(240_000);
    // 160 messages: the open returns the newest 100 (`MESSAGE_WINDOW`) and 60
    // wait behind them.
    await importSession(request, "Scroll Paging", transcript("page", 80));

    // The older page is held until the view it lands in has been recorded, so
    // "before" and "after" are each a settled screen — not a race with the
    // fetch.
    let requested = false;
    let release!: () => void;
    const released = new Promise<void>((r) => (release = r));
    await page.route("**/messages?before_seq=*", async (route) => {
      requested = true;
      await released;
      await route.continue();
    });

    await login(page);
    await open(page, "Scroll Paging");
    await expectAtBottom(page);
    const scroller = page.locator(".chat-messages");

    // The message at the top of the screen, by the list's own index — which
    // stays with a message when older ones are prepended (`firstItemIndex`)
    // — and where it sits, once the list has come to rest. On iOS WebKit
    // Virtuoso holds a height correction in an offset of its own while
    // scrolling and applies it when scrolling stops (§3.5): mid-correction,
    // positions read thousands of px off, and that is not what the reader is
    // left looking at.
    const look = (idx?: number) =>
      scroller.evaluate((el, idx) => {
        const box = el.getBoundingClientRect();
        const items = Array.from(el.querySelectorAll<HTMLElement>("[data-item-index]"));
        const f = idx === undefined
          ? items.find((m) => m.getBoundingClientRect().bottom > box.top + 1 && m.getBoundingClientRect().top < box.bottom)
          : items.find((m) => Number(m.dataset.itemIndex) === idx);
        return f ? { idx: Number(f.dataset.itemIndex), top: Math.round(f.getBoundingClientRect().top - box.top) } : null;
      }, idx);
    const settled = async (idx?: number) => {
      let last = await look(idx);
      for (let k = 0; k < 50; k++) {
        await page.waitForTimeout(50);
        const now = await look(idx);
        if (now && last && now.idx === last.idx && now.top === last.top) return now;
        last = now;
      }
      return last;
    };
    const drag = async () => {
      await finger(page, "touchstart");
      await scroller.evaluate((el) => { el.scrollTop -= 600; }); // under a screen
      await finger(page, "touchend");
      await page.waitForTimeout(30);
    };

    // A thumb, drag after drag, until reaching the top asks for the page.
    for (let i = 0; i < 400 && !requested; i++) await drag();
    expect(requested).toBe(true);

    // What the reader is looking at as the page arrives…
    const before = await settled();
    expect(before).not.toBeNull();
    const landed = page.waitForResponse("**/messages?before_seq=*");
    release();
    await landed;
    await expect(page.locator(".chat-older-notice")).toHaveCount(0);
    // …is still there, where it was: prepending 60 messages above it must not
    // move it (`firstItemIndex`). Measured at 0px in both engines; a page
    // landing under the view moves it by the page — thousands of px here —
    // so the allowance only absorbs layout rounding, not a jump.
    const after = await settled(before!.idx);
    expect(after, "the message being read is still rendered").not.toBeNull();
    expect(Math.abs(after!.top - before!.top), "the view moved when the page landed").toBeLessThanOrEqual(200);

    // The real beginning is reachable, and is there once.
    for (let i = 0; i < 400 && !(await onScreen(page, "page-q0")); i++) await drag();
    expect(await onScreen(page, "page-q0")).toBe(true);
    expect(await page.getByText("page-q0", { exact: true }).count()).toBe(1);
    // Paging back is the reader's doing: it did not re-anchor to the bottom.
    await expect(page.locator(".btn-latest")).toBeVisible();
  });
});

test.describe("Chat scroll with a real turn @llm", () => {
  test.describe.configure({ timeout: 180_000 });

  test("streamed text keeps the view at the bottom", async ({ page, request }) => {
    await importSession(request, "Scroll Streaming", transcript("st", 30));
    await login(page);
    await open(page, "Scroll Streaming");
    await expectAtBottom(page);
    await recordStreamingGaps(page);
    await page.locator("textarea").first().fill("Write five short numbered lines about the sea. No tools.");
    await page.keyboard.press("Enter");
    await expect.poll(async () => (await streamingGaps(page)).length, { timeout: 90_000 }).toBeGreaterThan(0);
    await expect(page.locator(".msg-loading, [data-testid=\"streaming-text\"]")).toHaveCount(0, { timeout: 120_000 });
    expect(Math.max(...(await streamingGaps(page)))).toBeLessThanOrEqual(AT_BOTTOM + 4);
    await expectAtBottom(page);
  });

  test("messages that arrive while the tab is away are at its bottom after the reconnect", async ({ browser, request }) => {
    await importSession(request, "Scroll Away", transcript("away", 30));
    const ctxA = await browser.newContext();
    const a = await ctxA.newPage();
    await a.addInitScript(() => {
      const Native = window.WebSocket;
      (window as unknown as { __sockets: WebSocket[]; __block: boolean }).__sockets = [];
      window.WebSocket = class extends Native {
        constructor(url: string | URL, p?: string | string[]) {
          super(url, p);
          const w = window as unknown as { __sockets: WebSocket[]; __block: boolean };
          w.__sockets.push(this);
          // While "away", every reconnect attempt fails at once.
          if (w.__block && String(url).includes("/ws?token")) setTimeout(() => this.close(), 0);
        }
      } as typeof WebSocket;
    });
    await login(a);
    await open(a, "Scroll Away");
    await expectAtBottom(a);
    await a.evaluate(() => {
      const w = window as unknown as { __sockets: WebSocket[]; __block: boolean };
      w.__block = true;
      w.__sockets.filter((s) => s.url.includes("/ws?token")).forEach((s) => s.close());
    });

    const ctxB = await browser.newContext();
    const b = await ctxB.newPage();
    await login(b);
    await open(b, "Scroll Away");
    await b.locator("textarea").first().fill("Reply with exactly: AWAY-REPLY-OK");
    await b.keyboard.press("Enter");
    await expect(b.getByText("AWAY-REPLY-OK").last()).toBeVisible({ timeout: 120_000 });

    await a.evaluate(() => {
      (window as unknown as { __block: boolean }).__block = false;
    });
    await expect(a.locator(".conn-status.on")).toBeVisible({ timeout: 20_000 });
    await expect(a.getByText("AWAY-REPLY-OK").last()).toBeVisible({ timeout: 15_000 });
    await expectAtBottom(a);
    await ctxA.close();
    await ctxB.close();
  });
});

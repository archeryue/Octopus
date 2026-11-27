import { test, expect, type Page, type APIRequestContext } from "@playwright/test";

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
const API = "http://localhost:8765/api";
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

/** Scroll up as a reader does: the wheel, or a finger drag on a phone. */
async function leaveBottom(page: Page, touch: boolean) {
  const scroller = page.locator(".chat-messages");
  if (!touch) {
    await scroller.hover();
    await page.mouse.wheel(0, -1500);
    return;
  }
  await scroller.evaluate((el) => {
    const t = new Touch({ identifier: 1, target: el, clientX: 100, clientY: 300 });
    el.dispatchEvent(new TouchEvent("touchstart", { touches: [t], changedTouches: [t], bubbles: true }));
    el.scrollTop -= 1500;
  });
  await page.waitForTimeout(50);
  await scroller.evaluate((el) => {
    const t = new Touch({ identifier: 1, target: el, clientX: 100, clientY: 300 });
    el.dispatchEvent(new TouchEvent("touchend", { touches: [], changedTouches: [t], bubbles: true }));
  });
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
    const md = Array.from({ length: 4 }, (_, i) => `![chart ${i}](http://localhost:8765/scroll-test-${i}.png)`).join("\n\n");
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
    for (let i = 0; i < 4; i++) {
      msgs.push({ role: "assistant", type: "tool_use", tool_name: "mcp__bg__run",
                  tool_use_id: `tu-${i}`, tool_input: { command: `make test-${i}` } });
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
    await importSession(request, "Scroll Selecting", transcript("sel", 30));
    await login(page);
    await open(page, "Scroll Selecting");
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

test.describe("Chat scroll on a phone", () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });

  test("@webkit a finger drag up releases; a fling back to the end re-engages", async ({ page, request }) => {
    await importSession(request, "Scroll Touch", transcript("touch", 40));
    await login(page);
    await open(page, "Scroll Touch");
    await expectAtBottom(page);
    const scroller = page.locator(".chat-messages");
    const touch = (type: string) =>
      scroller.evaluate((el, type) => {
        const t = new Touch({ identifier: 1, target: el, clientX: 100, clientY: 300 });
        el.dispatchEvent(new TouchEvent(type, { touches: type === "touchend" ? [] : [t], changedTouches: [t], bubbles: true }));
      }, type);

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
});

test.describe("Chat scroll with a real turn @llm", () => {
  test.describe.configure({ timeout: 180_000 });

  test("streamed text keeps the view at the bottom", async ({ page, request }) => {
    await importSession(request, "Scroll Streaming", transcript("st", 30));
    await login(page);
    await open(page, "Scroll Streaming");
    await expectAtBottom(page);
    await page.locator("textarea").first().fill("Write five short numbered lines about the sea. No tools.");
    await page.keyboard.press("Enter");
    await expect(page.locator('[data-testid="streaming-text"]')).toBeVisible({ timeout: 90_000 });
    for (let i = 0; i < 5; i++) {
      expect(await gap(page)).toBeLessThanOrEqual(AT_BOTTOM + 4);
      await page.waitForTimeout(300);
    }
    await expect(page.locator(".msg-loading, [data-testid=\"streaming-text\"]")).toHaveCount(0, { timeout: 120_000 });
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

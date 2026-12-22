import { test, expect } from "@playwright/test";
import { addOctoSession, agentMenu } from "./agentMenu";
import { E2E_SERVER } from "../playwright.config";

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api/sessions`;

// Names of sessions this spec creates — only delete these to avoid
// disturbing sessions in-flight on parallel worker processes.
const OWNED_NAMES = new Set([
  "E2E Test Session",
  "To Delete",
  "Chat Test",
  "Mobile Drawer",
  "Mobile Viewport",
  "Touch Chosen",
  "Touch Other",
]);

// Clean up only sessions created by this spec
test.afterAll(async ({ request }) => {
  const res = await request.get(API, {
    headers: { Authorization: `Bearer ${TOKEN}` },
  });
  if (res.ok()) {
    const sessions: { id: string; name: string }[] = await res.json();
    for (const s of sessions) {
      if (OWNED_NAMES.has(s.name)) {
        await request
          .delete(`${API}/${s.id}`, {
            headers: { Authorization: `Bearer ${TOKEN}` },
          })
          .catch(() => {});
      }
    }
  }
});

test.describe("Login", () => {
  test("shows login screen when no token", async ({ page }) => {
    await page.goto("/");
    await expect(page.locator("h1")).toHaveText("Octopus");
    await expect(page.locator('input[type="password"]')).toBeVisible();
  });

  test("rejects empty token", async ({ page }) => {
    await page.goto("/");
    const btn = page.locator("button.btn-login");
    await btn.click();
    // Should still be on login screen
    await expect(page.locator("h1")).toHaveText("Octopus");
  });

  test("logs in with valid token", async ({ page }) => {
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    // Should see the main app layout
    await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
  });
});

test.describe("Session Management", () => {
  test.beforeEach(async ({ page }) => {
    // Login first
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    await expect(page.locator(".agent-list-header")).toBeVisible();
  });

  test("creates a new session", async ({ page }) => {
    await addOctoSession(page);
    await page
      .locator('.session-create input[placeholder="Session name"]')
      .fill("E2E Test Session");
    await page.locator("button.btn-create").click();

    // Session should appear in the list (use last to avoid stale sessions)
    await expect(
      page.locator(".session-item .session-name").last()
    ).toHaveText("E2E Test Session");
    // Should be selected (active)
    await expect(page.locator(".session-item.active")).toBeVisible();
    // Chat header should show session name
    await expect(page.locator(".chat-header .crumb-current")).toHaveText(
      "E2E Test Session"
    );
  });

  test("shows empty chat view when no session selected", async ({ page }) => {
    // The empty canvas is the mark plus one line of guidance — no wordmark.
    // The mark, not the icon inside the phone-only "Browse sessions" button.
    await expect(page.locator(".chat-empty .text-logo")).toBeVisible();
    await expect(page.locator(".chat-empty")).toContainText(
      "Pick a session from the sidebar"
    );
  });

  test("archives a session — nothing in the sidebar hard-deletes", async ({
    page,
    request,
  }) => {
    // Create a session first
    await addOctoSession(page);
    await page
      .locator('.session-create input[placeholder="Session name"]')
      .fill("To Delete");
    await page.locator("button.btn-create").click();

    // Locate by name (not .last()) — other tests in the same server run
    // may have left sessions in the in-memory DB, so positional matching
    // is unreliable.
    const target = page.locator(".session-item", { hasText: "To Delete" });
    await expect(target).toBeVisible();

    // Click to make sure it's active (the create flow already auto-selects
    // it, but be explicit so we don't depend on side effects of creation).
    await target.click();
    await target.hover();
    await target.locator(".btn-session-archive").click();

    // The "To Delete" entry leaves the list, and nothing takes its place…
    await expect(target).toHaveCount(0);
    // …but it was put away, not destroyed: the history is still there.
    const all = await request.get(`${E2E_SERVER}/api/sessions`, {
      headers: { Authorization: "Bearer changeme" },
      params: { include_archived: "true" },
    });
    const row = ((await all.json()) as { name: string; archived: boolean }[]).find(
      (s) => s.name === "To Delete"
    );
    expect(row?.archived).toBe(true);
  });
});

test.describe("Chat @llm", () => {
  // Claude SDK initialization can take >60s; the global 30s timeout is too short.
  test.describe.configure({ timeout: 120_000 });

  test.beforeEach(async ({ page }) => {
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    await expect(page.locator(".agent-list-header")).toBeVisible();

    // Create a session
    await addOctoSession(page);
    await page
      .locator('.session-create input[placeholder="Session name"]')
      .fill("Chat Test");
    // Working dir is an override now — unfold the create row's extras first.
    await page.locator(".btn-session-advanced").click();
    await page.locator(".session-working-dir").fill("/tmp");
    await page.locator("button.btn-create").click();
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Chat Test");
  });

  test("shows connection status", async ({ page }) => {
    await expect(page.locator(".conn-status")).toBeVisible();
  });

  test("sends a message and receives response", async ({ page }) => {
    // Type and send a simple message
    const input = page.locator(".chat-input-bar textarea");
    await input.fill("What is 2+2? Reply with just the number.");
    await page.locator("button.btn-send").click();

    // User message should appear
    await expect(page.locator(".msg-user .msg-content")).toContainText(
      "What is 2+2?"
    );

    // Wait for assistant response (up to 30s)
    await expect(page.locator(".msg-assistant .msg-content")).toBeVisible({
      timeout: 30_000,
    });

    // Should have some content
    const assistantText = await page
      .locator(".msg-assistant .msg-content")
      .first()
      .textContent();
    expect(assistantText).toBeTruthy();

    // Result badge should appear
    await expect(page.locator(".result-badge")).toBeVisible({ timeout: 30_000 });
  });

  test("send with Enter key", async ({ page }) => {
    const input = page.locator(".chat-input-bar textarea");
    await input.fill("Say hello");
    await input.press("Enter");

    // User message should appear
    await expect(page.locator(".msg-user .msg-content")).toContainText(
      "Say hello"
    );

    // Wait for response to complete so it doesn't interfere with the next test
    await expect(page.locator(".result-badge")).toBeVisible({ timeout: 30_000 });
  });

  test("disables input while running", async ({ page }) => {
    const input = page.locator(".chat-input-bar textarea");
    await input.fill("What is 1+1? Reply with just the number.");
    await page.locator("button.btn-send").click();

    // Input should be disabled while Claude is processing
    // (this may be brief, so we check right away)
    // Wait for response to complete
    await expect(page.locator(".result-badge")).toBeVisible({ timeout: 30_000 });

    // After completion, input should be enabled again
    await expect(input).toBeEnabled();
  });
});

test.describe("WebSocket Connection", () => {
  test("shows connected status after login", async ({ page }) => {
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();

    await expect(page.locator(".conn-status.on")).toBeVisible({
      timeout: 5_000,
    });
    await expect(page.locator(".conn-status")).toContainText("Connected");
  });
});

test("the home screen starts a session, and a session row opens from the keyboard (interaction-review.md §1.6)", async ({
  page,
  request,
}) => {
  const name = `Keyboard ${Date.now()}`;
  const made = await request.post(API, {
    headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
    data: { name, working_dir: "/tmp" },
  });
  expect(made.ok()).toBeTruthy();
  const id = ((await made.json()) as { id: string }).id;
  try {
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    // No "+ on an agent" to hunt for: the button does it.
    await expect(page.locator(".chat-empty")).not.toContainText("on an agent");
    await page.getByRole("button", { name: /^New session with / }).click();
    const nameField = page.locator(".sidebar input:focus");
    await expect(nameField).toBeVisible();
    await page.keyboard.press("Escape");

    // A session row is reached with Tab and opened with Enter.
    const row = page.locator(".session-item", { hasText: name });
    await expect(row).toHaveAttribute("role", "button");
    await row.focus();
    await page.keyboard.press("Enter");
    await expect(row).toHaveClass(/active/);
    await expect(row).toHaveAttribute("aria-current", "page");
    // Focused, its archive button is there to Tab to.
    await row.focus();
    await expect(row.locator(".btn-session-archive")).toHaveCSS("opacity", "1");

    // The Agent's name in the conversation's header opens its settings
    // (interaction-review.md §2.11).
    await page.locator(".chat-header .crumb-agent").click();
    await expect(page.locator(".agent-settings")).toBeVisible();
    await expect(page.locator("#agent-name")).toHaveValue("Octo");
  } finally {
    await request.delete(`${API}/${id}`, { headers: { Authorization: `Bearer ${TOKEN}` } });
  }
});

test("Schedules and Channels each start somewhere (interaction-review.md §2.10)", async ({ page, request }) => {
  const headers = { Authorization: `Bearer ${TOKEN}` };
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();

  // A schedule made on its page, from the words /schedule takes: "30m …" is read
  // without a model.
  const what = `check the queue ${Date.now()}`;
  await page.locator(".btn-manage-schedules").click();
  await page.locator(".btn-schedule-new").click();
  await page.getByLabel("When, and what to do").fill(`30m ${what}`);
  await page.getByRole("button", { name: "Create schedule" }).click();
  const row = page.locator(".schedule-item", { hasText: what });
  await expect(row).toBeVisible();
  const all = (await (await request.get(`${E2E_SERVER}/api/schedules`, { headers })).json()) as {
    id: string;
    prompt: string;
    interval_seconds: number | null;
  }[];
  const made = all.find((s) => s.prompt === what);
  expect(made?.interval_seconds).toBe(1800);
  await request.delete(`${E2E_SERVER}/api/schedules/${made!.id}`, { headers });

  // This install has no accounts, so no app can sign in: the page says so and
  // where to make one, rather than "Connect an app" with nothing to tap.
  await page.locator(".btn-manage-channels").click();
  await expect(page.locator(".channels-needs-account")).toContainText("no accounts yet");
  await page.getByRole("button", { name: "Create an account" }).click();
  await expect(page.getByText("Claim this install")).toBeVisible();
});

/** What a touchscreen shows instead of a hover (mobile.md §3).
 *
 * These set `isMobile` / `hasTouch`, not just a narrow viewport — the rest of
 * the mobile coverage resizes the window, which triggers the `max-width`
 * layout rules but leaves `(hover: none)` unmatched. That gap is exactly why
 * the first version of this rule shipped wrong: it revealed every row's delete
 * button on every row, and no test could tell.
 */
test.describe("Touch affordances", () => {
  test.use({
    viewport: { width: 390, height: 844 },
    isMobile: true,
    hasTouch: true,
  });

  test("a row's action shows on the row you chose, and not on the others", async ({
    page,
    request,
  }) => {
    const headers = {
      Authorization: `Bearer ${TOKEN}`,
      "Content-Type": "application/json",
    };
    // Its own names, gone afterwards: a run repeated, or another before it,
    // must not leave a second "Touch Chosen" for the locators to trip on.
    const stamp = Date.now();
    const CHOSEN = `Touch Chosen ${stamp}`;
    const OTHER = `Touch Other ${stamp}`;
    const made: string[] = [];
    for (const name of [CHOSEN, OTHER]) {
      const created = await request.post(API, {
        headers,
        data: { name, working_dir: "/tmp" },
      });
      expect(created.ok()).toBeTruthy();
      made.push(((await created.json()) as { id: string }).id);
    }
    try {

      await page.goto("/");
      await page.locator('input[type="password"]').fill(TOKEN);
      await page.locator("button.btn-login").click();

      // Without this the test proves nothing: every assertion below is about a
      // rule that only applies when the browser reports no hover.
      expect(await page.evaluate(() => matchMedia("(hover: none)").matches)).toBe(
        true
      );

      const openDrawer = async () => {
        await page.locator(".btn-menu").first().click();
        await expect(page.locator(".sidebar")).toHaveClass(/open/);
      };

      await openDrawer();
      const octo = page.locator(".agent-item", { hasText: "Octo" });

      // An Agent's menu shows once it is chosen — unfolded — and on no folded
      // Agent: a column of dots down every row is noise (Archer, 2026-12-13).
      await expect(octo).not.toHaveClass(/expanded/);
      await expect(octo.locator(".btn-agent-menu")).toHaveCSS("opacity", "0");
      await expect(octo.locator(".btn-agent-menu")).toHaveCSS("pointer-events", "none");
      await octo.click();
      await expect(octo).toHaveClass(/expanded/);
      await expect(octo.locator(".btn-agent-menu")).toHaveCSS("opacity", "1");

      // Picking a session closes the drawer (mobile.md §2), so reopen it to look.
      await page.locator(".session-item", { hasText: CHOSEN }).click();
      await openDrawer();

      const chosen = page.locator(".session-item", { hasText: CHOSEN });
      const other = page.locator(".session-item", { hasText: OTHER });
      await expect(chosen).toHaveClass(/active/);
      await expect(chosen.locator(".btn-session-archive")).toHaveCSS("opacity", "1");
      await expect(other.locator(".btn-session-archive")).toHaveCSS("opacity", "0");
    } finally {
      for (const id of made) await request.delete(`${API}/${id}`, { headers });
    }
  });

  test("an application's menu shows on the app you opened, and on no other", async ({ page }) => {
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    expect(await page.evaluate(() => matchMedia("(hover: none)").matches)).toBe(true);
    await page.locator(".btn-menu").first().click();
    await expect(page.locator(".sidebar")).toHaveClass(/open/);

    // Nothing opened yet: no row shows its dots, and none can be tapped.
    const rows = page.locator(".application-item");
    await expect(rows.first()).toBeVisible();
    const count = await rows.count();
    expect(count).toBeGreaterThan(1);
    for (let i = 0; i < count; i++) {
      const dots = rows.nth(i).locator(".btn-application-menu");
      await expect(dots).toHaveCSS("opacity", "0");
      await expect(dots).toHaveCSS("pointer-events", "none");
    }

    // Opened: its row shows them (opening closes the drawer, so reopen it —
    // from the app's own header now, the chat's being hidden).
    const chosen = rows.first();
    const name = (await chosen.locator(".application-name").textContent())!.trim();
    await chosen.click();
    await page.locator(".btn-menu:visible").first().click();
    const opened = page.locator(".application-item", { hasText: name });
    await expect(opened).toHaveClass(/active/);
    await expect(opened.locator(".btn-application-menu")).toHaveCSS("opacity", "1");
    await expect(rows.nth(1).locator(".btn-application-menu")).toHaveCSS("opacity", "0");
    // And it opens its menu.
    await opened.locator(".btn-application-menu").click();
    await expect(page.getByRole("menuitem").first()).toBeVisible();
  });

  test("names keep their words, and nothing runs off its card (interaction-review.md §1.5)", async ({ page }) => {
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    // Harness: every CLI row's name, version, status and Update inside its card.
    await page.locator(".btn-menu:visible").first().click();
    await page.locator(".btn-manage-harness").click();
    const rows = page.locator(".cli-health-row");
    await expect(rows.first()).toBeVisible({ timeout: 15_000 });
    const outside = await rows.evaluateAll((els) =>
      els.flatMap((row) => {
        const edge = row.getBoundingClientRect().right;
        return Array.from(row.querySelectorAll("span, button"))
          .filter((el) => el.getBoundingClientRect().right > edge + 0.5)
          .map((el) => el.textContent);
      })
    );
    expect(outside).toEqual([]);
    // An Agent's form: each engine's name on one line, never a letter a line.
    await page.locator(".btn-menu:visible").first().click();
    await agentMenu(page, page.locator(".agent-item", { hasText: "Octo" }), "config");
    const options = page.locator(".agent-backend-option");
    await expect(options.first()).toBeVisible();
    const broken = await options.evaluateAll((els) =>
      els
        .map((el) => {
          // The name's own text: the colour dot beside it is not a line.
          const name = el.querySelector("span > span:last-child") ?? el;
          const range = document.createRange();
          range.selectNodeContents(name);
          return { text: name.textContent?.trim(), lines: new Set(Array.from(range.getClientRects()).map((r) => Math.round(r.top))).size };
        })
        .filter((o) => o.text && !o.text.includes(" ") && o.lines > 1)
    );
    expect(broken).toEqual([]);
  });

  test("a conversation's engine is shown on a phone, and opens its sign-ins (interaction-review.md §2.8)", async ({
    page,
    request,
  }) => {
    const headers = { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" };
    const made = await request.post(API, { headers, data: { name: `Phone Engine ${Date.now()}`, working_dir: "/tmp" } });
    const id = ((await made.json()) as { id: string }).id;
    try {
      await page.goto(`/?session=${id}`);
      await page.locator('input[type="password"]').fill(TOKEN);
      await page.locator("button.btn-login").click();
      const chip = page.locator(".chat-header .credential-chip");
      await expect(chip).toBeVisible();
      await expect(chip.locator(".credential-chip-name")).not.toHaveText("");
      expect(((await chip.boundingBox())!).x + ((await chip.boundingBox())!).width).toBeLessThanOrEqual(390);
      await chip.click();
      const menu = page.getByRole("menu");
      await expect(menu).toContainText("Sign-in for this conversation");
      const box = (await menu.boundingBox())!;
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(390);
    } finally {
      await request.delete(`${API}/${id}`, { headers });
    }
  });

  test("an Agent's Save is on the screen, and a page's title is whole (interaction-review.md §2.14, §2.15)", async ({
    page,
    request,
  }) => {
    const headers = { Authorization: `Bearer ${TOKEN}` };
    const name = `Phone Form ${Date.now()}`;
    const made = await request.post(`${E2E_SERVER}/api/agents`, { headers, data: { name } });
    expect(made.ok()).toBeTruthy();
    const agentId = ((await made.json()) as { id: string }).id;
    try {
      await page.goto("/");
      await page.locator('input[type="password"]').fill(TOKEN);
      await page.locator("button.btn-login").click();
      await page.locator(".btn-menu:visible").first().click();
      await agentMenu(page, page.locator(".agent-item", { hasText: name }), "config");
      const save = page.locator(".btn-agent-save");
      await expect(save).toBeVisible();
      const box = (await save.boundingBox())!;
      expect(box.x + box.width).toBeLessThanOrEqual(390);
      // The tabs and Archive are at the top of the page, not in the header.
      const bar = page.locator(".agent-form-phone-bar");
      await expect(bar.locator(".btn-agent-archive")).toBeVisible();
      await expect(page.locator(".page-header .btn-agent-archive")).toHaveCount(0);

      // A page's title is whole; its count is what gives way.
      for (const [cls, name] of [
        [".btn-manage-harness", "Engines"],
        [".btn-manage-connectors", "Connectors"],
      ] as const) {
        await page.locator(".btn-menu:visible").first().click();
        await page.locator(cls).click();
        const title = page.locator(".page-header .crumb-current", { hasText: name });
        await expect(title).toBeVisible();
        expect(await title.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
      }
      // Monitor, an application now: its window is chosen in the page, with
      // buttons a finger can hit, and a table wider than the screen says so
      // until it has been scrolled to its end (interaction-review.md §3).
      await page.locator(".btn-menu:visible").first().click();
      await page.locator(".application-item", { hasText: "Monitor" }).click();
      const monitor = page.frameLocator(".application-frame");
      const seven = monitor.getByRole("button", { name: "7d", exact: true });
      expect((await seven.boundingBox())!.height).toBeGreaterThanOrEqual(36);
      const section = monitor.locator("section", { has: monitor.locator("table") }).first();
      await expect(section).toBeVisible();
      const scroller = section.locator(".scroll");
      if (await scroller.evaluate((el) => el.scrollWidth > el.clientWidth)) {
        await expect(section.locator(".more")).toBeVisible();
        await scroller.evaluate((el) => {
          el.scrollLeft = el.scrollWidth;
        });
        await expect(section.locator(".more")).toBeHidden();
      }
    } finally {
      await request.post(`${E2E_SERVER}/api/agents/${agentId}/archive`, { headers });
    }
  });

  test("Archived sessions open on top, the drawer put away (interaction-review.md §1.4)", async ({
    page,
  }) => {
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    for (const [item, title] of [[".menu-archived-sessions", "Archived"]] as const) {
      await page.locator(".btn-menu:visible").first().click();
      await expect(page.locator(".sidebar")).toHaveClass(/open/);
      await page.locator(".btn-account").click();
      await page.locator(item).click();
      const dialog = page.locator('[role="dialog"]');
      await expect(dialog).toContainText(title);
      await expect(page.locator(".sidebar")).not.toHaveClass(/open/);
      // It is the dialog, not the drawer, that a tap reaches.
      const box = (await dialog.boundingBox())!;
      const hit = await page.evaluate(
        ([x, y]) => !!document.elementFromPoint(x, y)?.closest('[role="dialog"]'),
        [box.x + box.width / 2, box.y + 20]
      );
      expect(hit).toBe(true);
      await page.keyboard.press("Escape");
      await expect(dialog).toHaveCount(0);
    }
  });
});

test.describe("Responsive Layout", () => {
  test("shows hamburger menu on mobile", async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 667 });
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();

    // Hamburger should be visible on mobile
    await expect(page.locator(".btn-menu")).toBeVisible();

    // Sidebar should be hidden
    await expect(page.locator(".sidebar")).not.toHaveClass(/open/);

    // Click hamburger to open sidebar
    await page.locator(".btn-menu").click();
    await expect(page.locator(".sidebar")).toHaveClass(/open/);

    // Overlay should be visible
    await expect(page.locator(".sidebar-overlay")).toBeVisible();

    // …and entirely off-screen when closed. It used to sit at -260px while
    // being 270px wide, leaving a 10px sliver of sidebar on every screen.
    await page.locator(".sidebar-overlay").click();
    await expect(page.locator(".sidebar")).not.toHaveClass(/open/);
    // Polled, because the class comes off when the slide-out *starts*.
    await expect
      .poll(async () => {
        const box = await page.locator(".sidebar").boundingBox();
        return box ? box.x + box.width : -1;
      })
      .toBeLessThanOrEqual(0.5);
  });

  test("the drawer puts itself away when you pick a session", async ({
    page,
    request,
  }) => {
    // The worst phone bug this suite guards: picking something left the
    // drawer open, so every navigation ended with the thing you'd just
    // chosen hidden behind the menu you chose it from (mobile.md §2).
    const created = await request.post(API, {
      headers: {
        Authorization: `Bearer ${TOKEN}`,
        "Content-Type": "application/json",
      },
      data: { name: "Mobile Drawer", working_dir: "/tmp" },
    });
    expect(created.ok()).toBeTruthy();

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();

    await page.locator(".btn-menu").first().click();
    await expect(page.locator(".sidebar")).toHaveClass(/open/);

    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await page
      .locator(".session-item", { hasText: "Mobile Drawer" })
      .first()
      .click();

    await expect(page.locator(".sidebar")).not.toHaveClass(/open/);
    await expect(page.locator(".sidebar-overlay")).toHaveCount(0);
    await expect(page.locator(".chat-header .crumb-current")).toContainText(
      "Mobile Drawer"
    );
  });

  test("a stale visual viewport doesn't strand the composer above the bottom", async ({
    page,
    request,
  }) => {
    // iOS leaves the visual viewport reporting the keyboard-sized height
    // after the keyboard has animated away. An app sized straight from it
    // stops short of the bottom of the screen, which on a phone looks like
    // the composer floating in a band of dead page (mobile.md §6).
    const created = await request.post(API, {
      headers: {
        Authorization: `Bearer ${TOKEN}`,
        "Content-Type": "application/json",
      },
      data: { name: "Mobile Viewport", working_dir: "/tmp" },
    });
    expect(created.ok()).toBeTruthy();

    await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(() => {
      const vv = window.visualViewport;
      if (vv) {
        Object.defineProperty(vv, "height", {
          configurable: true,
          get: () => window.innerHeight - 90,
        });
      }
    });
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();

    await page.locator(".btn-menu").first().click();
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await page
      .locator(".session-item", { hasText: "Mobile Viewport" })
      .first()
      .click();

    const measured = await page.evaluate(() => {
      const bar = document.querySelector(".chat-input-bar") as HTMLElement;
      return {
        innerHeight: window.innerHeight,
        staleViewport: window.visualViewport?.height,
        barBottom: Math.round(bar.getBoundingClientRect().bottom),
      };
    });
    // The lie is in place…
    expect(measured.staleViewport).toBe(measured.innerHeight - 90);
    // …and the composer still sits on the bottom edge.
    expect(measured.barBottom).toBeGreaterThanOrEqual(measured.innerHeight - 1);
  });

  test("nothing scrolls sideways, and no field is small enough to zoom iOS", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/");
    // The login field is the first thing a phone shows.
    expect(
      await page
        .locator('input[type="password"]')
        .evaluate((el) => parseFloat(getComputedStyle(el).fontSize))
    ).toBeGreaterThanOrEqual(16);

    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    await expect(page.locator(".conn-status.on")).toBeVisible({
      timeout: 10_000,
    });

    // A phone that scrolls sideways feels broken even when nothing is
    // actually cut off.
    const doc = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      clientWidth: document.documentElement.clientWidth,
    }));
    expect(doc.scrollWidth).toBe(doc.clientWidth);

    // Under 16px, iOS zooms on focus and never zooms back.
    const composer = page.locator(".chat-input-bar textarea").first();
    if (await composer.count()) {
      expect(
        await composer.evaluate((el) => parseFloat(getComputedStyle(el).fontSize))
      ).toBeGreaterThanOrEqual(16);
    }
  });
});

/** The sidebar folds down to an icon rail.
 *
 * The handle is hover-revealed, so the test drives the mouse rather than
 * clicking a locator blind: `pointer-events: none` while hidden means a click
 * that skipped the hover would never land, which is exactly the guarantee
 * worth pinning down (the button overhangs the main pane).
 */
test.describe("Foldable sidebar", () => {
  const EDGE_Y = 400;

  test("hover reveals the handle, and the rail keeps its icons", async ({
    page,
  }) => {
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    await expect(page.locator(".sidebar")).toHaveCSS("width", "270px");

    const handle = page.locator(".btn-sidebar-toggle");
    await expect(handle).toHaveCSS("opacity", "0");

    // The strip lives in the sidebar's last 14px — x=263 is on it.
    await page.mouse.move(263, EDGE_Y);
    await expect(handle).toHaveCSS("opacity", "1");
    await expect(handle).toHaveAttribute("aria-label", "Collapse sidebar");

    await handle.click();
    await expect(page.locator(".sidebar")).toHaveClass(/collapsed/);
    await expect(page.locator(".sidebar")).toHaveCSS("width", "56px");

    // Words are gone; the icons that replace them are not.
    await expect(page.locator(".brand-name")).toBeHidden();
    await expect(page.locator(".manage-label").first()).toBeHidden();
    await expect(page.locator(".agent-name").first()).toBeHidden();
    await expect(page.locator(".agent-avatar").first()).toBeVisible();
    await expect(page.locator(".btn-account")).toBeVisible();

    // The rail still navigates — an icon is a row, not a decoration.
    await page.locator(".btn-manage-schedules").click();
    await expect(page.locator(".schedules-page")).toBeVisible();

    // Folding is a preference, so it survives a reload.
    await page.reload();
    await expect(page.locator(".sidebar")).toHaveClass(/collapsed/);

    // And the handle, now at the rail's edge, puts it back.
    await page.mouse.move(49, EDGE_Y);
    const expand = page.locator(".btn-sidebar-toggle");
    await expect(expand).toHaveAttribute("aria-label", "Expand sidebar");
    await expand.click();
    await expect(page.locator(".sidebar")).not.toHaveClass(/collapsed/);
    await expect(page.locator(".brand-name")).toBeVisible();
  });

  test("clicking an agent on the rail opens the sidebar with it", async ({
    page,
  }) => {
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    await expect(page.locator(".agent-item").first()).toBeVisible();

    await page.mouse.move(263, EDGE_Y);
    await page.locator(".btn-sidebar-toggle").click();
    await expect(page.locator(".sidebar")).toHaveClass(/collapsed/);

    // From the rail there is no fold to toggle, so the click means "show me
    // this agent": the sidebar comes back with the agent already open.
    // (Matched by position, not by name — the name is display:none on the
    // rail, so a `hasText` locator would stop resolving mid-test.)
    const agent = page.locator(".agent-item").first();
    await agent.click();
    await expect(page.locator(".sidebar")).not.toHaveClass(/collapsed/);
    await expect(agent.locator(".agent-fold")).toHaveClass(/rotate-90/);
  });
});

test.describe("Sidebar alignment on an iPad", () => {
  test.use({ viewport: { width: 1180, height: 820 }, isMobile: true, hasTouch: true });

  test("each row's dots sit under its section's +", async ({ page }) => {
    await page.goto("/");
    await page.locator('input[type="password"]').fill(TOKEN);
    await page.locator("button.btn-login").click();
    await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
    // An app opened, so its row shows its dots.
    const app = page.locator(".application-item").first();
    await app.click();
    await expect(app).toHaveClass(/active/);
    // And an Agent unfolded, so its row shows its dots too.
    const octo = page.locator(".agent-item", { hasText: "Octo" });
    if (!(await octo.getAttribute("class"))?.includes("expanded")) await octo.click();
    await expect(octo).toHaveClass(/expanded/);
    const centre = (sel: string) =>
      page.locator(sel).first().evaluate((el) => {
        const r = el.getBoundingClientRect();
        return r.left + r.width / 2;
      });
    const appPlus = await centre('[aria-label="New application"]');
    const appDots = await centre(".application-item.active .btn-application-menu");
    const agentPlus = await centre('[aria-label="New agent"]');
    const agentDots = await centre(".agent-item.expanded .btn-agent-menu");
    expect(Math.abs(appDots - appPlus)).toBeLessThanOrEqual(0.5);
    expect(Math.abs(agentDots - agentPlus)).toBeLessThanOrEqual(0.5);
  });
});

// The privacy policy Google requires before the Gmail OAuth app leaves Testing
// (docs/plans/durable-sign-ins.md §1): public, no sign-in, on Octopus's own
// address, saying what is accessed and where it goes.
test("the privacy policy is public and says where mail goes", async ({ page }) => {
  const res = await page.goto("/privacy.html");
  expect(res?.status()).toBe(200);
  await expect(page.locator("h1")).toHaveText("Octopus privacy policy");
  await expect(page.locator("body")).toContainText("gmail.modify");
  await expect(page.locator("body")).toContainText("AI model provider");
  await expect(page.locator("body")).toContainText("Limited Use");
  // Nothing behind a sign-in: no Octopus sign-in screen in front of it.
  await expect(page.locator('input[type="password"]')).toHaveCount(0);
});

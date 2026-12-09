/**
 * Artifacts (docs/plans/apps-in-the-conversation.md §6), in a real browser:
 * a file the user sends is an artifact the moment it lands; a working-dir file
 * opened in the viewer is saved with "Save as artifact" and opens in the
 * bundled Artifacts app beside the conversation; the app's list searches and
 * filters, its artifact page renders by kind — HTML inside a sandboxed frame
 * that can't reach Octopus — and "Open the conversation" goes back to the
 * session the artifact came from.
 *
 * Pure UI. The one model call on the way — `/showme`'s resolver, which turns
 * what the user typed into a path — is answered by the test, so the bucket
 * needs no CLI; everything after it (the viewer, the save, the app) is real.
 */

import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as zlib from "node:zlib";
import { expect, test, type Browser, type BrowserContextOptions, type Page } from "@playwright/test";
import { E2E_SERVER, E2E_WEB } from "../playwright.config";

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const headers = { Authorization: `Bearer ${TOKEN}` };
const jsonHeaders = { ...headers, "Content-Type": "application/json" };

// Unique per run: the e2e backend's data outlives a run, and the app lists
// every artifact the account has.
const RUN = Math.random().toString(36).slice(2, 8);
const SESSION_NAME = `Artifacts Probe ${RUN}`;
const UPLOAD = `brief-${RUN}.txt`;
const REPORT = `report-${RUN}.md`;
const PAGE = `page-${RUN}.html`;

let wd: string;
let sessionId: string;

test.describe.configure({ mode: "serial" });

test.beforeAll(async ({ request }) => {
  wd = fs.mkdtempSync(path.join(os.tmpdir(), "octopus-artifacts-e2e-"));
  fs.writeFileSync(path.join(wd, REPORT), "# Quarterly report\n\nRevenue is **up**.\n");
  // A page that, were it run on Octopus's origin, would read the app's
  // cookie and the parent's DOM. Sandboxed, it can do neither.
  fs.writeFileSync(
    path.join(wd, PAGE),
    `<!doctype html><html><body><h1 id="hello">Hello from the page</h1>
<p id="probe"></p>
<script>
  var out = [];
  try { out.push("cookie:" + (document.cookie ? "read" : "none")); } catch (e) { out.push("cookie:blocked"); }
  try { out.push("parent:" + (parent.document ? "reached" : "none")); } catch (e) { out.push("parent:blocked"); }
  document.getElementById("probe").textContent = out.join(" ");
</script></body></html>`
  );

  const created = await request.post(`${API}/sessions`, {
    headers: jsonHeaders,
    data: { name: SESSION_NAME, working_dir: wd },
  });
  expect(created.ok(), await created.text()).toBeTruthy();
  sessionId = (await created.json()).id;

  const sent = await request.post(`${API}/sessions/${sessionId}/attachments`, {
    headers,
    multipart: {
      file: { name: UPLOAD, mimeType: "text/plain", buffer: Buffer.from("the brief, as sent\n") },
    },
  });
  expect(sent.ok(), await sent.text()).toBeTruthy();
});

test.afterAll(async ({ request }) => {
  if (sessionId) {
    await request.delete(`${API}/sessions/${sessionId}`, { headers, timeout: 5_000 }).catch(() => {});
  }
  if (wd) fs.rmSync(wd, { recursive: true, force: true });
});

async function openSession(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
  const menu = page.locator(".btn-menu").first();
  if (await menu.isVisible()) await menu.click();
  const row = page.locator(".agent-item", { hasText: "Octo" });
  if ((await row.locator(".agent-fold.rotate-90").count()) === 0) await row.click();
  await page.locator(".session-item .session-name", { hasText: SESSION_NAME }).click();
  await expect(page.locator(".chat-header .crumb-current")).toHaveText(SESSION_NAME);
}

/** `/showme <name>` with the resolver answered by the test: the viewer opens
 *  on that working-dir file exactly as it would after a real resolve. */
async function showme(page: Page, name: string) {
  await page.route(`**/api/sessions/${sessionId}/showme/resolve`, (route) =>
    route.fulfill({ json: { path: path.join(wd, name) } })
  );
  await page.locator(".chat-input-bar textarea").fill(`/showme ${name}`);
  await page.locator("button.btn-send").click();
  const viewer = page.locator('[role="dialog"][data-state="open"]');
  await expect(viewer).toContainText(name);
  return viewer;
}

const panel = (page: Page) => page.getByTestId("app-panel");
const frame = (page: Page) => page.frameLocator(".app-panel-frame");

test("an upload is an artifact, and the app lists it with its conversation", async ({ request, page }) => {
  const listed = (await (
    await request.get(`${API}/artifacts?session_id=${sessionId}`, { headers })
  ).json()) as { name: string; origin: string; exists: boolean }[];
  expect(listed.map((a) => [a.name, a.origin, a.exists])).toEqual([[UPLOAD, "upload", true]]);

  await openSession(page);
  // Artifacts ships pinned, so it is in the sidebar of every account.
  const row = page.locator(".application-item", { hasText: "Artifacts" });
  await row.hover();
  await row.getByRole("button", { name: "Open Artifacts beside the conversation" }).click();
  await expect(panel(page)).toBeVisible();

  const app = frame(page);
  await app.getByLabel("Search artifacts").fill(RUN);
  const item = app.locator(".item", { hasText: UPLOAD });
  await expect(item).toHaveCount(1);
  // A tile: the conversation and when.
  await expect(item).toContainText(SESSION_NAME);
  // The list says who, too.
  await app.getByRole("button", { name: "List", exact: true }).click();
  await expect(app.locator(".item.row", { hasText: UPLOAD })).toContainText("Sent by you");

  await item.click();
  await expect(app.locator("h1")).toHaveText(UPLOAD);
  await expect(app.locator(".stage pre")).toHaveText("the brief, as sent");
  // The app reports where it is; the panel's header follows.
  await expect(panel(page).locator(".app-panel-title")).toContainText(UPLOAD);
});

test("Save as artifact from the viewer opens it in Artifacts beside the conversation", async ({ page }) => {
  await openSession(page);
  const viewer = await showme(page, REPORT);
  const save = viewer.getByTestId("save-artifact");
  await expect(save).toHaveAccessibleName("Save as artifact");
  await save.click();
  await expect(save).toHaveAccessibleName("Saved — open it in Artifacts");
  await save.click();

  await expect(page.locator('[role="dialog"][data-state="open"]')).toHaveCount(0);
  await expect(panel(page)).toBeVisible();
  const app = frame(page);
  await expect(app.locator(".heading h1")).toHaveText(REPORT);
  // Markdown, rendered — not the source.
  await expect(app.locator(".md h1")).toHaveText("Quarterly report");
  await expect(app.locator(".md strong")).toHaveText("up");

  // It is a reference: what the file says now is what the app shows.
  fs.writeFileSync(path.join(wd, REPORT), "# Quarterly report\n\nRevenue is **flat**.\n");
  await app.locator("a.back").click();
  await app.getByLabel("Search artifacts").fill(REPORT);
  await app.locator(".item", { hasText: REPORT }).click();
  await expect(app.locator(".md strong")).toHaveText("flat");

  // Saving the same file again is the same artifact, not a second one.
  const again = await showme(page, REPORT);
  await again.getByTestId("save-artifact").click();
  await expect(again.getByTestId("save-artifact")).toHaveAccessibleName("Saved — open it in Artifacts");
  const listed = (await (
    await page.request.get(`${API}/artifacts?session_id=${sessionId}`, { headers })
  ).json()) as { name: string }[];
  expect(listed.filter((a) => a.name === REPORT)).toHaveLength(1);
});

test("an HTML artifact runs in a sandbox that can't reach Octopus", async ({ page }) => {
  await openSession(page);
  const viewer = await showme(page, PAGE);
  const save = viewer.getByTestId("save-artifact");
  await save.click();
  await expect(save).toHaveAccessibleName("Saved — open it in Artifacts");
  await save.click();

  const page_ = frame(page).frameLocator(".html-frame");
  await expect(page_.locator("#hello")).toHaveText("Hello from the page");
  // An opaque origin: no cookie of Octopus's, no way into the app around it.
  await expect(page_.locator("#probe")).toHaveText("cookie:blocked parent:blocked");
  // Its source is one toggle away.
  await frame(page).getByRole("tab", { name: "Source" }).click();
  await expect(frame(page).locator(".stage pre")).toContainText('<h1 id="hello">');
});

test("a missing file says so, and Open the conversation returns to it", async ({ page }) => {
  fs.rmSync(path.join(wd, REPORT));
  await openSession(page);
  // Full width this time: the app's own view, away from the session.
  await page.locator(".application-item", { hasText: "Artifacts" }).click();
  await expect(page.locator(".application-view")).toBeVisible();
  const app = page.frameLocator(".application-frame");
  await app.getByLabel("Search artifacts").fill(REPORT);
  const item = app.locator(".item", { hasText: REPORT });
  await expect(item.locator(".badge.warn")).toHaveText("Missing");
  await item.click();
  await expect(app.locator(".notice-title")).toHaveText("This file no longer exists");

  await app.getByRole("button", { name: "Open the conversation" }).click();
  await expect(page.locator(".chat-header .crumb-current")).toHaveText(SESSION_NAME);
  await expect(page.locator(".application-view")).toHaveCount(0);
});

// ------------------------------------------------ the gallery and the viewer
// (artifacts-gallery-and-versions.md §5): opened as the app itself, at its own
// URL, with the cookie the Octopus page would set — what the panel loads.

const NOTES = `notes-${RUN}.md`;
const DOC = `doc-${RUN}.pdf`;
const PICTURES = [`a-${RUN}.png`, `b-${RUN}.png`, `c-${RUN}.png`];

/** A PNG of one colour, made here so the test needs no fixture file. */
function png(width: number, height: number, rgb: [number, number, number]): Buffer {
  const crcTable = Array.from({ length: 256 }, (_, n) => {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    return c >>> 0;
  });
  const crc = (buf: Buffer) => {
    let c = 0xffffffff;
    for (const b of buf) c = crcTable[(c ^ b) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
  };
  const chunk = (type: string, data: Buffer) => {
    const len = Buffer.alloc(4);
    len.writeUInt32BE(data.length);
    const body = Buffer.concat([Buffer.from(type, "ascii"), data]);
    const sum = Buffer.alloc(4);
    sum.writeUInt32BE(crc(body));
    return Buffer.concat([len, body, sum]);
  };
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 2; // truecolour
  const row = Buffer.concat([Buffer.from([0]), Buffer.alloc(width * 3)]);
  for (let x = 0; x < width; x++) row.set(rgb, 1 + x * 3);
  const raw = Buffer.concat(Array.from({ length: height }, () => row));
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk("IHDR", ihdr),
    chunk("IDAT", zlib.deflateSync(raw)),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

/** A valid two-page PDF, its cross-reference table computed. */
function pdf(): Buffer {
  const text = (s: string) => `BT /F1 24 Tf 72 700 Td (${s}) Tj ET`;
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R /Resources << /Font << /F1 7 0 R >> >> >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 6 0 R /Resources << /Font << /F1 7 0 R >> >> >>",
    `<< /Length ${text("Page one").length} >>\nstream\n${text("Page one")}\nendstream`,
    `<< /Length ${text("Page two").length} >>\nstream\n${text("Page two")}\nendstream`,
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
  ];
  let out = "%PDF-1.4\n";
  const offsets: number[] = [];
  objects.forEach((body, i) => {
    offsets.push(Buffer.byteLength(out));
    out += `${i + 1} 0 obj\n${body}\nendobj\n`;
  });
  const xref = Buffer.byteLength(out);
  out += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`;
  for (const o of offsets) out += `${String(o).padStart(10, "0")} 00000 n \n`;
  out += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  return Buffer.from(out, "latin1");
}

let appId: string;

async function artifactsApp(request: import("@playwright/test").APIRequestContext): Promise<string> {
  if (appId) return appId;
  const apps = (await (await request.get(`${API}/applications`, { headers })).json()) as {
    id: string;
    bundled?: string | null;
  }[];
  const app = apps.find((a) => a.bundled === "artifacts");
  expect(app, "the bundled Artifacts app").toBeTruthy();
  appId = app!.id;
  return appId;
}

/** The app in a page of its own, signed in as the panel would sign it in. */
async function openApp(browser: Browser, hash: string, opts: BrowserContextOptions = {}) {
  const context = await browser.newContext({ baseURL: `${E2E_WEB}`, ...opts });
  await context.addCookies([{ name: "octopus_app_token", value: TOKEN, url: `${E2E_WEB}/apps` }]);
  const page = await context.newPage();
  await page.goto(`/apps/${appId}/index.html${hash}`);
  return { context, page };
}

/** Publish as an agent does (`octox artifacts publish`): `/api/v1/artifacts`,
 *  naming the session, since the install token is not a session's own. */
async function publish(request: import("@playwright/test").APIRequestContext, name: string) {
  const res = await request.post(`${API}/v1/artifacts`, {
    headers: jsonHeaders,
    data: { path: name, session: sessionId },
  });
  expect(res.ok(), await res.text()).toBeTruthy();
  return (await res.json()).artifact as { id: string; version: number; versions: number };
}

test("the gallery draws a picture's tile from its thumbnail", async ({ request, browser }) => {
  await artifactsApp(request);
  const colours: [number, number, number][] = [
    [37, 99, 184],
    [192, 57, 43],
    [47, 122, 70],
  ];
  for (const [i, name] of PICTURES.entries()) {
    const sent = await request.post(`${API}/sessions/${sessionId}/attachments`, {
      headers,
      multipart: { file: { name, mimeType: "image/png", buffer: png(640, 480, colours[i]) } },
    });
    expect(sent.ok(), await sent.text()).toBeTruthy();
  }
  const { context, page } = await openApp(browser, "#/");
  const thumb = page.waitForResponse((r) => r.url().includes("/thumbnail?k=") && r.status() === 200);
  await page.getByLabel("Search artifacts").fill(`a-${RUN}`);
  await expect(page.locator(".count")).toHaveText("1");
  const tile = page.locator(".item.tile", { hasText: PICTURES[0] });
  await expect(tile).toHaveCount(1);
  expect((await thumb).headers()["content-type"]).toBe("image/webp");
  const img = tile.locator(".pv img");
  await expect(img).toHaveAttribute("src", /^blob:/);
  await expect.poll(() => img.evaluate((el: HTMLImageElement) => el.naturalWidth)).toBeGreaterThan(0);
  // A section by date, and the list as the alternative — remembered.
  await expect(page.locator(".section-title").first()).toHaveText("Today");
  await page.getByRole("button", { name: "List", exact: true }).click();
  await expect(page.locator(".item.row", { hasText: PICTURES[0] })).toBeVisible();
  await page.reload();
  await expect(page.getByRole("button", { name: "List", exact: true })).toHaveAttribute("aria-pressed", "true");
  await context.close();
});

test("an image steps through the gallery's order and zooms", async ({ request, browser }) => {
  await artifactsApp(request);
  const { context, page } = await openApp(browser, "#/");
  await page.getByLabel("Search artifacts").fill(`-${RUN}.png`);
  await expect(page.locator(".item.tile")).toHaveCount(3);
  const order = await page.locator(".item.tile .tile-title").allTextContents();
  await page.locator(".item.tile").first().click();

  await expect(page.locator(".heading h1")).toHaveText(order[0]);
  await expect(page.locator(".vtools .position")).toHaveText("1 of 3");
  await expect(page.getByRole("button", { name: "Previous image" })).toBeHidden();
  await page.keyboard.press("ArrowRight");
  await expect(page.locator(".heading h1")).toHaveText(order[1]);
  await expect(page.locator(".vtools .position")).toHaveText("2 of 3");
  await page.getByRole("button", { name: "Next image" }).click();
  await expect(page.locator(".heading h1")).toHaveText(order[2]);
  await expect(page.getByRole("button", { name: "Next image" })).toBeHidden();
  await page.keyboard.press("ArrowLeft");
  await expect(page.locator(".heading h1")).toHaveText(order[1]);

  // Zoom: fitted, then larger, then back to fit.
  const level = page.locator(".zoom-level");
  await expect(level).toHaveText(/%$/);
  const fitted = parseInt((await level.textContent()) || "0", 10);
  await page.keyboard.press("+");
  await expect.poll(async () => parseInt((await level.textContent()) || "0", 10)).toBeGreaterThan(fitted);
  await page.keyboard.press("0");
  await expect(level).toHaveText(`${fitted}%`);
  // Stepping replaced the entry: Back is the gallery, its search kept.
  await page.goBack();
  await expect(page.getByLabel("Search artifacts")).toHaveValue(`-${RUN}.png`);
  await context.close();
});

test("a PDF is drawn by pdf.js inside the app", async ({ request, browser }) => {
  await artifactsApp(request);
  fs.writeFileSync(path.join(wd, DOC), pdf());
  const a = await publish(request, DOC);
  const { context, page } = await openApp(browser, `#/a/${a.id}`);
  const canvas = page.locator(".pdf-page canvas").first();
  await expect(canvas).toBeVisible({ timeout: 15_000 });
  expect(await canvas.evaluate((el: HTMLCanvasElement) => el.width)).toBeGreaterThan(100);
  await expect(page.locator(".vtools .position")).toHaveText("Page 1 of 2");
  await expect(page.locator(".pdf-page")).toHaveCount(2);
  // Zoom changes the page's size; fit width puts it back.
  const width = () => page.locator(".pdf-page").first().evaluate((el) => el.getBoundingClientRect().width);
  const fitted = await width();
  await page.getByRole("button", { name: "Zoom in" }).click();
  await expect.poll(width).toBeGreaterThan(fitted);
  await page.getByRole("button", { name: "Fit width" }).click();
  await expect.poll(width).toBeCloseTo(fitted, 0);
  await context.close();

  // And its tile is its first page.
  const gallery = await openApp(browser, "#/");
  await gallery.page.getByLabel("Search artifacts").fill(DOC);
  await expect(gallery.page.locator(".item.tile", { hasText: DOC }).locator(".pv img")).toHaveAttribute(
    "src",
    /^blob:/,
    { timeout: 15_000 }
  );
  await gallery.context.close();
});

test("versions: the switcher, the changes, and restoring one", async ({ request, browser }) => {
  await artifactsApp(request);
  const file = path.join(wd, NOTES);
  const first = ["# Notes", "", "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"];
  fs.writeFileSync(file, first.join("\n") + "\n");
  const v1 = await publish(request, NOTES);
  expect(v1.version).toBe(1);
  const second = [...first];
  second[4] = "CHARLIE, rewritten";
  fs.writeFileSync(file, second.join("\n") + "\n");
  const v2 = await publish(request, NOTES);
  expect([v2.id, v2.version, v2.versions]).toEqual([v1.id, 2, 2]);

  const { context, page } = await openApp(browser, `#/a/${v1.id}`);
  const switcher = page.getByLabel("Version", { exact: true });
  await expect(switcher).toHaveValue("2");
  await expect(switcher.locator("option")).toHaveCount(2);

  await page.getByRole("tab", { name: "Changes from v1" }).click();
  await expect(page.locator(".diff-summary")).toContainText("+1");
  await expect(page.locator(".diff-summary")).toContainText("−1");
  await expect(page.locator(".dl-add .dl-text")).toHaveText("CHARLIE, rewritten");
  await expect(page.locator(".dl-del .dl-text")).toHaveText("charlie");
  // The unchanged run after the change is folded, and opens.
  const fold = page.locator(".dl-fold");
  await expect(fold).toHaveText("Show 2 unchanged lines");
  await fold.click();
  await expect(page.locator(".dl-same .dl-text", { hasText: "hotel" })).toBeVisible();

  // Edited since v2 — not published, so not a version.
  fs.writeFileSync(file, second.join("\n") + "\nan edit nobody published\n");
  await page.reload();
  await expect(switcher).toHaveValue("current");
  await expect(switcher.locator("option").first()).toHaveText("Current file (edited)");

  // v1, as it was kept, and restored over the edited file.
  await switcher.selectOption("1");
  await expect(page).toHaveURL(new RegExp(`#/a/${v1.id}/v/1$`));
  await page.getByRole("tab", { name: "Source" }).click();
  await expect(page.locator(".stage pre")).toContainText("charlie");
  await expect(page.locator(".stage pre")).not.toContainText("CHARLIE");
  await page.getByRole("button", { name: "Restore this version" }).click();
  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toContainText("is overwritten with v1");
  await expect(dialog.locator(".warn")).toContainText("not a version");
  await dialog.getByRole("button", { name: "Restore v1" }).click();
  await expect(page).toHaveURL(new RegExp(`#/a/${v1.id}$`));
  await expect(switcher).toHaveValue("3");
  expect(fs.readFileSync(file, "utf8")).toBe(first.join("\n") + "\n");
  // v3 is v1 again: nothing changed from it but the line v2 rewrote.
  await page.getByRole("tab", { name: "Changes from v2" }).click();
  await expect(page.locator(".dl-add .dl-text")).toHaveText("charlie");
  await context.close();
});

test("a picture's versions are shown as what each was", async ({ request, browser }) => {
  await artifactsApp(request);
  const name = `chart-${RUN}.png`;
  fs.writeFileSync(path.join(wd, name), png(320, 240, [37, 99, 184]));
  const v1 = await publish(request, name);
  fs.writeFileSync(path.join(wd, name), png(320, 240, [192, 57, 43]));
  expect((await publish(request, name)).version).toBe(2);

  const { context, page } = await openApp(browser, `#/a/${v1.id}`);
  const strip = page.getByRole("navigation", { name: "Versions" });
  await expect(strip.locator(".vstrip-item")).toHaveCount(2);
  await expect(strip.locator('[aria-current="page"]')).toHaveText("v2");
  for (const img of await strip.locator("img").all()) await expect(img).toHaveAttribute("src", /^blob:/);
  await strip.getByText("v1", { exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`#/a/${v1.id}/v/1$`));
  await expect(page.getByLabel("Version", { exact: true })).toHaveValue("1");
  await expect(page.getByRole("button", { name: "Restore this version" })).toBeVisible();
  await context.close();
});

test("on a phone: two columns, a toolbar that wraps, fields iOS won't zoom", async ({ request, browser }) => {
  await artifactsApp(request);
  const { context, page } = await openApp(browser, "#/", {
    viewport: { width: 390, height: 844 },
    isMobile: true,
    hasTouch: true,
  });
  await page.getByLabel("Search artifacts").fill(RUN);
  await expect(page.locator(".item.tile").first()).toBeVisible();
  const columns = await page
    .locator(".tiles")
    .first()
    .evaluate((el) => getComputedStyle(el).gridTemplateColumns.split(" ").length);
  expect(columns).toBe(2);
  expect(await page.getByLabel("Search artifacts").evaluate((el) => getComputedStyle(el).fontSize)).toBe("16px");
  const noSideways = () => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
  expect(await noSideways()).toBe(true);

  await page.locator(".item.tile", { hasText: PICTURES[0] }).click();
  await expect(page.locator(".heading h1")).toHaveText(PICTURES[0]);
  for (const name of ["Copy", "Download", "Full screen", "Remove"]) {
    const box = await page.getByRole("button", { name, exact: true }).boundingBox();
    expect(box!.height, name).toBeGreaterThanOrEqual(40);
    expect(box!.width, name).toBeGreaterThanOrEqual(40);
  }
  await expect(page.locator(".stage img.zoomable")).toHaveAttribute("src", /^blob:/);
  expect(await noSideways()).toBe(true);
  await context.close();
});

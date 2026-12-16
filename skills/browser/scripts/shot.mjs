// A screenshot of a page in one command (see SKILL.md §2).
//   node shot.mjs <url> <out.png> [--phone] [--width N] [--height N] [--full]
//                 [--wait-for "<selector>"] [--click "<selector>"]... [--wait <ms>]
import { execFileSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const args = process.argv.slice(2);
const usage =
  "usage: node shot.mjs <url> <out.png> [--phone] [--width N] [--height N] [--full] " +
  '[--wait-for "<selector>"] [--click "<selector>"]... [--wait <ms>]';
const opts = { width: 1280, height: 800, full: false, phone: false, clicks: [], waitFor: null, wait: 0 };
const pos = [];
for (let i = 0; i < args.length; i++) {
  const a = args[i];
  if (a === "--phone") opts.phone = true;
  else if (a === "--full") opts.full = true;
  else if (a === "--width") opts.width = Number(args[++i]);
  else if (a === "--height") opts.height = Number(args[++i]);
  else if (a === "--click") opts.clicks.push(args[++i]);
  else if (a === "--wait-for") opts.waitFor = args[++i];
  else if (a === "--wait") opts.wait = Number(args[++i]);
  else if (a.startsWith("--")) { console.error(`unknown option ${a}\n${usage}`); process.exit(2); }
  else pos.push(a);
}
if (pos.length !== 2) { console.error(usage); process.exit(2); }
const [url, out] = pos;

const here = dirname(fileURLToPath(import.meta.url));
const pw = process.env.PW || execFileSync("bash", [join(here, "ensure.sh")], { encoding: "utf8" }).trim();
const { chromium, devices } = await import(`${pw}/index.mjs`);

const browser = await chromium.launch();
try {
  const ctx = await browser.newContext(
    opts.phone ? { ...devices["iPhone 13"] } : { viewport: { width: opts.width, height: opts.height } }
  );
  const page = await ctx.newPage();
  await page.goto(url, { waitUntil: "load", timeout: 45_000 });
  await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});
  if (opts.waitFor) await page.locator(opts.waitFor).first().waitFor({ timeout: 30_000 });
  for (const sel of opts.clicks) {
    await page.locator(sel).first().click({ timeout: 30_000 });
    await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});
  }
  if (opts.wait) await page.waitForTimeout(opts.wait);
  await page.screenshot({ path: out, fullPage: opts.full });
  console.log(JSON.stringify({ title: await page.title(), url: page.url(), screenshot: out }));
} finally {
  await browser.close();
}

---
name: browser
description: Use whenever a task needs a real web browser — opening or screenshotting a page, clicking through a web UI, filling a form, reading a page built by JavaScript, checking a deployed site or web app, or showing the user what something looks like. This machine has headless Chromium driven by Playwright; never tell the user you have no browser.
---

# Browser: headless Chromium + Playwright

You have a real browser. Chromium (headless, no display needed) is installed in
this machine's image at `$PLAYWRIGHT_BROWSERS_PATH` (`/opt/ms-playwright`), and
Playwright drives it from Node. Use it instead of saying you cannot see a page,
and instead of guessing from `curl` output when the page is drawn by
JavaScript.

`<skill>` below is the directory this SKILL.md is in.

## 1. Get Playwright

```bash
PW=$(bash <skill>/scripts/ensure.sh)
```

It installs the Playwright package that matches the image's Chromium into
`~/.cache/octopus-playwright/` the first time (a second or two; it never
downloads a browser), is instant after that, and prints the package's
directory. Always import Playwright from `$PW`: another copy (an `npx
playwright`, a project's own `node_modules`) may want a Chromium this machine
does not have.

## 2. A screenshot in one command

```bash
node <skill>/scripts/shot.mjs <url> <out.png> [--phone] [--width 1280] [--height 800] \
  [--full] [--wait-for "<selector>"] [--click "<selector>"]... [--wait <ms>]
```

`--phone` is an iPhone 13 (touch and a phone's user agent, not only a narrow
window). `--click` may repeat; each click happens in order before the shot.
It prints the page's title and final URL, so you know where you ended up.

## 3. Anything more: a script

```js
// walk.mjs — run with:  PW=$(bash <skill>/scripts/ensure.sh) node walk.mjs
const { chromium, devices } = await import(`${process.env.PW}/index.mjs`);
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
await page.goto("https://example.com");
await page.getByRole("link", { name: "Learn more" }).click();
await page.screenshot({ path: "after-click.png" });
console.log(await page.title(), page.url());
await browser.close();
```

- A phone: `const ctx = await browser.newContext({ ...devices["iPhone 13"] })`.
- Find things the way a person does — `getByRole`, `getByText`,
  `getByLabel` — or by CSS with `page.locator(...)`. Every action waits for
  its element; wait for something that proves the content arrived
  (`await page.getByText("Saved").waitFor()`), never a fixed sleep.
- `page.content()` or `locator.innerText()` read what the page shows;
  `page.on("console", m => console.log(m.text()))` shows its console errors.
- Put the script in your working directory, not in `<skill>`.

A walk that takes longer than a few seconds (many pages, waiting on a slow
app) runs in the background: `octox bg run node walk.mjs ...` (with `PW` set,
e.g. `octox bg run bash -c 'PW=$(bash <skill>/scripts/ensure.sh) node walk.mjs'`).

## 4. Look, then show

- **Look at every screenshot yourself** (open the image with your file-reading
  tool) before you say what it shows. A page that drew an error, a sign-in
  screen or a cookie banner is not the page you meant to check.
- The user sees a file only once it is published:
  `octox artifacts publish <file> --title "<what it shows>"`, the file in your
  working directory. Publish the screenshots worth seeing, not every one.

## 5. Where it may go

- `localhost` is this machine: a server you started yourself is reachable
  there, and so is anything else running beside you.
- A site that needs the user's own sign-in: ask them. Never type, reuse or go
  looking for their passwords, tokens or cookies in files, logs or settings —
  signing in is theirs alone.
- Do not press what buys, sends, posts, publishes or deletes on a real site
  without the user's yes. Looking, clicking through and screenshotting need no
  permission.

## 6. When it fails

- `Executable doesn't exist at …/chromium…` — the Playwright imported is not
  the one `ensure.sh` printed; import from `$PW`.
- `ensure.sh` says the Chromium it wants is missing — the image's Playwright
  changed. It follows `$PLAYWRIGHT_VERSION` when the image sets it; tell the
  user what it printed.
- A timeout on a click or a wait — take a screenshot at that moment and look
  at it: the element is usually hidden behind something, or the page is
  elsewhere.

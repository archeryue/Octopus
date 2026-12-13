import type { Locator, Page } from "@playwright/test";

/** Whether this page's pointer cannot hover — a touch screen, where a row's
 * menu shows only on the row its person chose (index.css, `hover: none`). */
const touch = (page: Page) => page.evaluate(() => matchMedia("(hover: none)").matches);

/** Choose an item of an Agent row's three-dots menu (skills.md §7): New chat,
 * Config, Pin or Unpin. The button shows on hover; on a touch screen only on
 * an Agent that is unfolded, so there the row is unfolded first, as a finger
 * would. */
export async function agentMenu(
  page: Page,
  row: Locator,
  item: "new-chat" | "pin" | "unpin" | "config"
): Promise<void> {
  if (await touch(page)) {
    if (!((await row.getAttribute("class")) ?? "").split(/\s+/).includes("expanded")) await row.click();
  } else {
    await row.hover();
  }
  await row.locator(".btn-agent-menu").click();
  await page.locator(`.agent-menu .menu-agent-${item}`).click();
}

/** A new session for the system Agent, Octo. Scoped to its row: specs share
 * one backend, and another spec's Agent may be in the sidebar too. */
export const addOctoSession = (page: Page) =>
  agentMenu(page, page.locator(".agent-item", { hasText: "Octo" }), "new-chat");

/** Choose an item of an Application row's three-dots menu: Open in side
 * panel, Open in a new tab, Pin or Unpin — the same shape as an Agent's. On a
 * touch screen the button shows only on the app that is open, so there the
 * app is opened first. */
export async function appMenu(
  page: Page,
  row: Locator,
  item: "beside" | "tab" | "pin" | "unpin"
): Promise<void> {
  if (await touch(page)) {
    if (!((await row.getAttribute("class")) ?? "").split(/\s+/).includes("active")) await row.click();
  } else {
    await row.hover();
  }
  await row.locator(".btn-application-menu").click();
  await page.locator(`.application-menu .menu-application-${item}`).click();
}

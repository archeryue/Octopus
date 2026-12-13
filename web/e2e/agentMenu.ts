import type { Locator, Page } from "@playwright/test";

/** Choose an item of an Agent row's three-dots menu (skills.md §7): New chat,
 * Pin or Unpin, Config. The button shows on hover (always on a touch screen),
 * so the row is hovered first, as a pointer would. */
export async function agentMenu(
  page: Page,
  row: Locator,
  item: "new-chat" | "pin" | "unpin" | "config"
): Promise<void> {
  await row.hover();
  await row.locator(".btn-agent-menu").click();
  await page.locator(`.agent-menu .menu-agent-${item}`).click();
}

/** A new session for the system Agent, Octo. Scoped to its row: specs share
 * one backend, and another spec's Agent may be in the sidebar too. */
export const addOctoSession = (page: Page) =>
  agentMenu(page, page.locator(".agent-item", { hasText: "Octo" }), "new-chat");

/** Choose an item of an Application row's three-dots menu: Open beside the
 * conversation, Open in a new tab, Pin or Unpin — the same shape as an Agent's. */
export async function appMenu(
  page: Page,
  row: Locator,
  item: "beside" | "tab" | "pin" | "unpin"
): Promise<void> {
  await row.hover();
  await row.locator(".btn-application-menu").click();
  await page.locator(`.application-menu .menu-application-${item}`).click();
}

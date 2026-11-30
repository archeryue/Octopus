import type { Locator, Page } from "@playwright/test";

/**
 * The chip of the `mcp__bg__run` call that started a task.
 *
 * Not simply the first chip: a model sometimes calls a tool before it has
 * loaded its schema, gets "Field required" back, and calls again — the first
 * call's chip then says "bg · not started" (lib/bgRunOutcome.ts), and the
 * run under test is the next one. The real model is under test only as a
 * caller; what these specs pin is that a call which did start a task has a
 * live chip.
 */
export function startedBgChip(page: Page): Locator {
  return page.locator(".octo-bgtask-chip:not(.octo-bgtask-not-started)").first();
}

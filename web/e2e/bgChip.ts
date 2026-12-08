import type { Locator, Page } from "@playwright/test";

/**
 * The chip of the `octox bg run` call that started a task.
 *
 * Not simply the first chip: a model sometimes gets a call wrong first —
 * a missing argument, a refusal — and runs it again. The first call's chip
 * then says "bg · not started" (lib/bgRunOutcome.ts), and the run under
 * test is the next one. The real model is under test only as a caller; what
 * these specs pin is that a call which did start a task has a live chip.
 */
export function startedBgChip(page: Page): Locator {
  return page.locator(".octo-bgtask-chip:not(.octo-bgtask-not-started)").first();
}

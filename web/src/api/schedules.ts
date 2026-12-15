/** Making a schedule from words — "every weekday at 9am, sum up yesterday's
 * PRs" — the same way `/schedule` does: the server reads the time (instantly
 * for "30m …", else with a one-shot of the Agent's own engine). */

import type { Schedule } from "../stores/sessionStore";

/** A schedule could not be made from the words; `message` is for the person. */
export class ScheduleRefused extends Error {}

export async function scheduleFromText(
  token: string,
  agentId: string,
  text: string,
  /** The conversation it was asked in: each run is added there. */
  sessionId?: string,
  /** Whether a run may tell the person on their devices (agent-notify.md). */
  notify = false
): Promise<Schedule> {
  let res: Response;
  try {
    res = await fetch(`${window.location.origin}/api/agents/${encodeURIComponent(agentId)}/schedules/from_text`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify({
        text,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        ...(sessionId ? { session_id: sessionId } : {}),
        ...(notify ? { notify: true } : {}),
      }),
    });
  } catch {
    throw new ScheduleRefused("Couldn't create the schedule — network error.");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => null)) as { detail?: unknown } | null;
    throw new ScheduleRefused(
      typeof body?.detail === "string" ? body.detail : `Couldn't create the schedule (HTTP ${res.status}).`
    );
  }
  return (await res.json()) as Schedule;
}

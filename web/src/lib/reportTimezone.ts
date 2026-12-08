import { useSessionStore } from "../stores/sessionStore";

/** Tell Octopus which time zone this person is in (schedule-tool.md §10).
 *
 * A schedule an agent sets with `octox schedule create --cron "0 9 * * *"` and
 * no `--tz` fires at 9am on the person's clock, and the browser is the only
 * thing that knows that clock: the server's may be a container's UTC.
 *
 * Run where the identity is checked — on sign-in and whenever the tab comes
 * back — so a laptop that crossed a time zone reports the new one. It writes
 * only when the (token, zone) pair changes, so refocusing a tab costs nothing.
 * A failure is retried the next time; nothing here may disturb the page.
 */
let reported: string | null = null;

export function browserTimezone(): string | null {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null;
  } catch {
    return null;
  }
}

export async function reportTimezone(): Promise<void> {
  const { token } = useSessionStore.getState();
  const zone = browserTimezone();
  if (!token || !zone) return;
  const key = `${token}\n${zone}`;
  if (reported === key) return;
  try {
    const res = await fetch(`${window.location.origin}/api/preferences`, {
      method: "PUT",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ timezone: zone }),
    });
    if (res.ok) reported = key;
  } catch {
    // Offline or mid-restart: the next check reports it.
  }
}

/** For tests: forget what was reported. */
export function resetReportedTimezone(): void {
  reported = null;
}

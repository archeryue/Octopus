/**
 * The Schedules page's run history.
 *
 * "It ran at 07:18" is half an answer — what it *did* is in the session that
 * fire ran in, so the row opens it (native scheduling parity, VM0 links its
 * schedules to `lastRunId` for the same reason).
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { SchedulesPage } from "./SchedulesPage";
import { useSessionStore, type Schedule } from "../stores/sessionStore";

const schedule = (o: Partial<Schedule> = {}): Schedule =>
  ({
    id: "sch1",
    agent_id: "ag1",
    name: "Daily digest",
    prompt: "summarize the inbox",
    interval_seconds: null,
    cron: "18 7 * * *",
    timezone: "America/Los_Angeles",
    recurrence_label: "Every day at 7:18 AM",
    enabled: true,
    created_at: "2026-01-01T00:00:00Z",
    last_run_at: new Date().toISOString(),
    origin_session_id: null,
    run_at: null,
    next_run_at: null,
    last_run_session_id: null,
    ...o,
  }) as Schedule;

function mount(schedules: Schedule[]) {
  useSessionStore.setState({
    token: "tok",
    schedules,
    agents: [
      { id: "ag1", name: "Octo", avatar: "🐙" } as unknown as ReturnType<
        typeof useSessionStore.getState
      >["agents"][number],
    ],
    sessions: [],
    activeSessionId: null,
  });
  return render(<SchedulesPage onToggleSidebar={() => {}} />);
}

beforeEach(() => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response("[]", {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
    )
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("SchedulesPage run history", () => {
  it("opens the session a run happened in", async () => {
    const { container } = mount([
      schedule({ last_run_session_id: "sess-42" }),
    ]);
    // The card starts collapsed; open it to reach the run history.
    fireEvent.click(screen.getByText("Daily digest"));

    const row = container.querySelector(".schedule-last-run");
    expect(row).toBeTruthy();
    fireEvent.click(row!);

    await waitFor(() =>
      expect(useSessionStore.getState().activeSessionId).toBe("sess-42")
    );
  });

  it("leaves the row inert when the fire predates the link", () => {
    // Rows that ran before the column existed still say when they ran; they
    // just have nothing to open.
    const { container } = mount([schedule({ last_run_session_id: null })]);
    fireEvent.click(screen.getByText("Daily digest"));
    expect(container.querySelector(".schedule-last-run")).toBeNull();
    expect(screen.getByText(/last run/)).toBeTruthy();
  });
});

describe("a new schedule from the page (interaction-review.md §2.10)", () => {
  it("is made from words for the chosen Agent, and the list is read again", async () => {
    const calls: { url: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: unknown, init?: RequestInit) => {
        if (init?.method === "POST") {
          calls.push({ url: String(url), body: JSON.parse(String(init.body)) });
          return new Response(JSON.stringify(schedule({ id: "new" })), { status: 201 });
        }
        return new Response("[]", { status: 200 });
      })
    );
    mount([]);
    // The empty page offers it, not a command to go and type.
    fireEvent.click(screen.getByRole("button", { name: "New schedule" }));
    fireEvent.change(screen.getByLabelText("When, and what to do"), {
      target: { value: "every weekday at 9am, sum up the PRs" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].url).toMatch(/\/api\/agents\/ag1\/schedules\/from_text$/);
    expect(calls[0].body).toMatchObject({ text: "every weekday at 9am, sum up the PRs" });
    expect(calls[0].body).not.toHaveProperty("session_id");
    await waitFor(() => expect(document.querySelector(".schedule-new")).toBeNull());
  });

  it("may let its runs notify, off unless chosen (agent-notify.md §3)", async () => {
    const calls: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: unknown, init?: RequestInit) => {
        if (init?.method === "POST") {
          calls.push(JSON.parse(String(init.body)));
          return new Response(JSON.stringify(schedule({ id: "new" })), { status: 201 });
        }
        return new Response("[]", { status: 200 });
      })
    );
    mount([]);
    fireEvent.click(screen.getByRole("button", { name: "New schedule" }));
    const notify = screen.getByRole("checkbox", { name: /Notify me/ }) as HTMLInputElement;
    expect(notify.checked).toBe(false);
    fireEvent.click(notify);
    fireEvent.change(screen.getByLabelText("When, and what to do"), {
      target: { value: "tomorrow at 8am remind me to bring the scope" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]).toMatchObject({ notify: true });
  });

  it("keeps the words and says why when they cannot be read as a time", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: unknown, init?: RequestInit) =>
        init?.method === "POST"
          ? new Response(JSON.stringify({ detail: "Couldn't tell when to run it." }), { status: 422 })
          : new Response("[]", { status: 200 })
      )
    );
    mount([]);
    fireEvent.click(screen.getByRole("button", { name: "New schedule" }));
    const box = screen.getByLabelText("When, and what to do") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: "sometime" } });
    fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Couldn't tell when to run it.");
    expect(box.value).toBe("sometime");
  });
});

describe("whether a schedule's runs may notify you (agent-notify.md §5)", () => {
  it("is a switch on each schedule, flipped with a PATCH", async () => {
    const patches: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: unknown, init?: RequestInit) => {
        if (init?.method === "PATCH") patches.push(JSON.parse(String(init.body)));
        return new Response("[]", { status: 200 });
      })
    );
    const { container } = mount([schedule({ notify: false })]);
    expect(container.querySelector(".schedule-notify-pill")).toBeNull();
    expect(screen.getByText(/results wait here for you to read/)).toBeTruthy();
    const sw = screen.getByRole("switch", { name: "Let Daily digest notify you" });
    expect(sw.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(sw);
    await waitFor(() => expect(patches).toEqual([{ notify: true }]));
  });

  it("says it is on, and opens the run that last told you", async () => {
    const { container } = mount([
      schedule({
        notify: true,
        last_notified_at: new Date().toISOString(),
        last_notified_title: "Bring the scope",
        last_notified_session_id: "sess-7",
      }),
    ]);
    expect(container.querySelector(".schedule-notify-pill")?.textContent).toContain("Notifies you");
    expect(screen.getByRole("switch", { name: "Stop Daily digest notifying you" }).getAttribute("aria-checked")).toBe(
      "true"
    );
    fireEvent.click(screen.getByText("Bring the scope"));
    await waitFor(() => expect(useSessionStore.getState().activeSessionId).toBe("sess-7"));
  });
});

import { useCallback, useEffect, useState } from "react";
import { IconArrowRight, IconBell, IconClock, IconTrash } from "@tabler/icons-react";
import { useSessionStore, type Agent, type Schedule } from "../stores/sessionStore";
import { formatWhen } from "../lib/formatWhen";
import { refreshSchedules } from "../lib/refreshSchedules";
import { selectSession } from "../lib/selectSession";
import { PageHeader } from "./PageHeader";
import { Button } from "./ui/button";
import { ScheduleRefused, scheduleFromText } from "../api/schedules";

const API = window.location.origin;

/** Format the next fire the way the design's header does: "next 09:00". */
function formatNext(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  const time = d.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
  return d.toDateString() === new Date().toDateString()
    ? time
    : `${d.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

/** The Schedules manage page — one card per schedule in the main area.
 *
 * Replaces the old overview dialog. Each card leads with the name and its
 * recurrence in mono (the cron string is the truth; the label is the reading
 * of it), then the two things you actually want when auditing a schedule: the
 * agent it runs as, and the prompt it will send. Creation still happens from
 * chat — `/schedule 30m …` — because that's where you know what you want run.
 */
export function SchedulesPage({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const agents = useSessionStore((s) => s.agents);
  const schedules = useSessionStore((s) => s.schedules);
  const [creating, setCreating] = useState(false);

  const headers = {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
  };

  // Shared with the WebSocket `schedules_changed` handler, so a schedule an
  // agent sets for itself shows up here without a reload.
  const fetchSchedules = useCallback(() => refreshSchedules(), []);

  useEffect(() => {
    fetchSchedules();
  }, [fetchSchedules]);

  const toggle = async (sched: Schedule) => {
    await fetch(`${API}/api/schedules/${sched.id}`, {
      method: "PATCH",
      headers,
      body: JSON.stringify({ enabled: !sched.enabled }),
    });
    fetchSchedules();
  };

  // Whether a run may tell the person on their devices (agent-notify.md §2):
  // the Agent decides in each run whether to, and only while this is on.
  const toggleNotify = async (sched: Schedule) => {
    await fetch(`${API}/api/schedules/${sched.id}`, {
      method: "PATCH",
      headers,
      body: JSON.stringify({ notify: !sched.notify }),
    });
    fetchSchedules();
  };

  const remove = async (sched: Schedule) => {
    if (!window.confirm(`Delete the schedule "${sched.name}"?`)) return;
    await fetch(`${API}/api/schedules/${sched.id}`, {
      method: "DELETE",
      headers,
    });
    fetchSchedules();
  };

  const agentById = (id: string): Agent | undefined =>
    agents.find((a) => a.id === id);
  const soonest = schedules
    .filter((s) => s.enabled && s.next_run_at)
    .map((s) => s.next_run_at as string)
    .sort()[0];

  return (
    <div className="schedules-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={["Schedules"]}
        meta={
          <>
            {schedules.length} schedule{schedules.length === 1 ? "" : "s"}
            {soonest && ` · next ${formatNext(soonest)}`}
          </>
        }
        onToggleSidebar={onToggleSidebar}
        actions={
          !creating && (
            <Button className="btn-schedule-new" onClick={() => setCreating(true)}>
              + New schedule
            </Button>
          )
        }
      />

      <div className="page-body">
        {creating && (
          <NewSchedule
            agents={agents}
            onDone={() => setCreating(false)}
          />
        )}
        {schedules.length === 0 ? (
          !creating && (
            <div className="schedules-empty card px-6 py-12 text-center">
              <IconClock size={22} className="mx-auto mb-3 text-gray-600" />
              <p className="text-sm text-gray-900">No schedules yet.</p>
              <p className="mx-auto mt-1.5 max-w-md text-[13px] text-gray-700">
                An Agent can run something for you on its own — every morning, every
                hour, or once at a time you choose.
              </p>
              <Button className="btn-schedule-new-empty mt-4" onClick={() => setCreating(true)}>
                New schedule
              </Button>
              <p className="mt-3 text-[12px] text-gray-700">
                Or type <code className="font-mono text-primary">/schedule</code> in a chat.
              </p>
            </div>
          )
        ) : (
          <div className="schedules-list flex flex-col gap-3.5">
            {schedules.map((sched) => {
              const agent = agentById(sched.agent_id);
              return (
                <div key={sched.id} className={`schedule-item card overflow-hidden ${sched.enabled ? "" : "disabled"}`}>
                  <div className="flex items-start gap-3.5 px-5 py-4">
                    <span className="tile tile-lg tile-blue mt-0.5">
                      <IconClock size={15} />
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="schedule-name truncate text-[15px] font-semibold text-gray-950">
                        {sched.name}
                      </div>
                      <div className="schedule-interval mt-1 flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-gray-700">
                        {sched.cron && <span>{sched.cron}</span>}
                        <span className="text-gray-800">
                          {sched.recurrence_label}
                        </span>
                        {sched.timezone && (
                          <span className="text-primary-300">{sched.timezone}</span>
                        )}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-2.5">
                      <span
                        className={`pill ${
                          sched.enabled ? "pill-success" : "pill-neutral"
                        }`}
                      >
                        {sched.enabled && <span className="dot" />}
                        {sched.enabled ? "Active" : "Paused"}
                      </span>
                      {sched.notify && (
                        <span
                          className="schedule-notify-pill pill pill-neutral max-sm:hidden"
                          title="A run may tell you on your devices"
                        >
                          <IconBell size={12} />
                          Notifies you
                        </span>
                      )}
                      <button
                        type="button"
                        role="switch"
                        aria-checked={sched.enabled}
                        aria-label={sched.enabled ? "Pause schedule" : "Resume schedule"}
                        className={`btn-toggle ${
                          sched.enabled ? "on" : "off"
                        } relative h-6 w-11 shrink-0 rounded-full transition-colors ${
                          sched.enabled ? "bg-primary" : "bg-gray-400"
                        }`}
                        onClick={() => toggle(sched)}
                      >
                        <span
                          className={`absolute top-0.5 size-5 rounded-full bg-white shadow transition-all ${
                            sched.enabled ? "left-[22px]" : "left-0.5"
                          }`}
                        />
                      </button>
                      <button
                        type="button"
                        className="btn-delete inline-flex size-8 items-center justify-center rounded-lg text-gray-600 transition-colors hover:bg-danger-bg hover:text-destructive"
                        onClick={() => remove(sched)}
                        title="Delete schedule"
                        aria-label={`Delete ${sched.name}`}
                      >
                        <IconTrash size={15} />
                      </button>
                    </div>
                  </div>

                  <div className="grid gap-x-8 gap-y-4 border-t border-gray-300 px-5 py-4 md:grid-cols-2">
                    <div>
                      <div className="text-[12.5px] text-gray-700">Target Agent</div>
                      <div className="mt-1.5 flex items-center gap-2">
                        <span className="tile tile-plain">
                          {agent?.avatar || "🐙"}
                        </span>
                        <span className="truncate text-[13.5px] text-gray-900">
                          {agent?.name ?? "Unknown agent"}
                        </span>
                      </div>
                      <div className="mt-4 text-[12.5px] text-gray-700">
                        First message
                      </div>
                      <div className="schedule-prompt mt-1.5 rounded-lg border border-gray-300 bg-gray-50 px-3.5 py-2.5 text-[13px] leading-relaxed text-gray-900">
                        {sched.prompt}
                      </div>
                    </div>
                    <div>
                      <div className="text-[12.5px] text-gray-700">Recent runs</div>
                      <div className="mt-1.5 flex flex-col">
                        {sched.last_run_at ? (
                          // Clickable when we know which session the fire ran
                          // in: "it ran at 07:18" is only half the answer —
                          // what it *did* is in that session.
                          <div
                            className={`flex items-center gap-2.5 border-b border-gray-200 py-2 last:border-0 ${
                              sched.last_run_session_id
                                ? "schedule-last-run cursor-pointer rounded-md transition-colors hover:bg-gray-100"
                                : ""
                            }`}
                            onClick={() =>
                              sched.last_run_session_id &&
                              selectSession(
                                sched.last_run_session_id,
                                sched.agent_id
                              )
                            }
                            title={
                              sched.last_run_session_id
                                ? "Open the session this run happened in"
                                : undefined
                            }
                          >
                            <span className="inline-block size-1.5 shrink-0 rounded-full bg-success" />
                            <span className="text-[13px] text-gray-900">
                              {formatWhen(sched.last_run_at)}
                            </span>
                            <span className="ml-auto font-mono text-[11px] text-gray-700">
                              last run
                            </span>
                            {sched.last_run_session_id && (
                              <IconArrowRight
                                size={13}
                                className="shrink-0 text-gray-700"
                              />
                            )}
                          </div>
                        ) : (
                          <div className="py-2 text-[13px] text-gray-700">
                            Hasn't run yet
                          </div>
                        )}
                        {sched.next_run_at && (
                          <div className="flex items-center gap-2.5 py-2">
                            <span className="inline-block size-1.5 shrink-0 rounded-full bg-primary-200" />
                            <span className="text-[13px] text-gray-900">
                              {formatWhen(sched.next_run_at)}
                            </span>
                            <span className="ml-auto font-mono text-[11px] text-gray-700">
                              next
                            </span>
                          </div>
                        )}
                      </div>
                      <NotifyRow schedule={sched} onToggle={() => toggleNotify(sched)} />
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}

/** Whether a run may tell the person on their devices, and when one last
 *  did (agent-notify.md §5). Off, every result waits here to be read. */
function NotifyRow({ schedule: sched, onToggle }: { schedule: Schedule; onToggle: () => void }) {
  return (
    <div className="schedule-notify mt-4">
      <div className="flex items-center gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5 text-[12.5px] text-gray-700">
            <IconBell size={13} />
            Notify me
          </div>
          <div className="mt-0.5 text-[12.5px] text-gray-800">
            {sched.notify
              ? "A run tells you on your devices when it has something you'd want to know now."
              : "Off: results wait here for you to read."}
          </div>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={!!sched.notify}
          aria-label={sched.notify ? `Stop ${sched.name} notifying you` : `Let ${sched.name} notify you`}
          className={`btn-schedule-notify relative h-6 w-11 shrink-0 rounded-full transition-colors ${
            sched.notify ? "bg-primary" : "bg-gray-400"
          }`}
          onClick={onToggle}
        >
          <span
            className={`absolute top-0.5 size-5 rounded-full bg-white shadow transition-all ${
              sched.notify ? "left-[22px]" : "left-0.5"
            }`}
          />
        </button>
      </div>
      {sched.last_notified_at && (
        <button
          type="button"
          className="schedule-last-notified mt-2 flex w-full items-center gap-2.5 rounded-md py-2 text-left transition-colors hover:bg-gray-100"
          onClick={() =>
            sched.last_notified_session_id && selectSession(sched.last_notified_session_id, sched.agent_id)
          }
          disabled={!sched.last_notified_session_id}
          title="Open the run that told you"
        >
          <IconBell size={13} className="shrink-0 text-primary" />
          <span className="min-w-0 flex-1 truncate text-[13px] text-gray-900">
            {sched.last_notified_title}
          </span>
          <span className="shrink-0 font-mono text-[11px] text-gray-700">
            {formatWhen(sched.last_notified_at)}
          </span>
          {sched.last_notified_session_id && <IconArrowRight size={13} className="shrink-0 text-gray-700" />}
        </button>
      )}
    </div>
  );
}

/** A schedule from words, as `/schedule` takes them (interaction-review.md
 *  §2.10): which Agent, and when and what. */
function NewSchedule({ agents, onDone }: { agents: Agent[]; onDone: () => void }) {
  const token = useSessionStore((s) => s.token);
  const picked = useSessionStore((s) => s.activeAgentId);
  const [agentId, setAgentId] = useState(
    () => (agents.find((a) => a.id === picked) ?? agents.find((a) => a.is_system) ?? agents[0])?.id ?? ""
  );
  const [text, setText] = useState("");
  const [notify, setNotify] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const create = async () => {
    if (!agentId || !text.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      await scheduleFromText(token, agentId, text.trim(), undefined, notify);
      await refreshSchedules();
      onDone();
    } catch (e) {
      setError(e instanceof ScheduleRefused ? e.message : "Couldn't create the schedule.");
      setBusy(false);
    }
  };

  return (
    <form
      className="schedule-new card mb-4 grid gap-3 px-5 py-4"
      onSubmit={(e) => {
        e.preventDefault();
        void create();
      }}
    >
      <h2 className="text-[15px] font-semibold text-gray-950">New schedule</h2>
      <div className="grid gap-1.5">
        <label htmlFor="schedule-new-agent" className="text-[13px] text-gray-900">
          Agent
        </label>
        <select
          id="schedule-new-agent"
          className="h-10 rounded-lg border border-gray-400 bg-card px-3 text-[14px]"
          value={agentId}
          onChange={(e) => setAgentId(e.target.value)}
        >
          {agents.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name}
            </option>
          ))}
        </select>
      </div>
      <div className="grid gap-1.5">
        <label htmlFor="schedule-new-text" className="text-[13px] text-gray-900">
          When, and what to do
        </label>
        <textarea
          id="schedule-new-text"
          aria-describedby="schedule-new-hint"
          className="min-h-20 rounded-lg border border-gray-400 bg-card px-3 py-2 text-[14px]"
          value={text}
          onChange={(e) => setText(e.target.value)}
          autoFocus
        />
        <span id="schedule-new-hint" className="text-[12px] text-gray-700">
          e.g. “every weekday at 9am, sum up yesterday's pull requests” or “30m check the queue”
        </span>
      </div>
      <label className="schedule-new-notify flex items-start gap-2.5 text-[13px] text-gray-900">
        <input
          type="checkbox"
          className="mt-0.5 size-4"
          checked={notify}
          onChange={(e) => setNotify(e.target.checked)}
        />
        <span>
          Notify me
          <span className="block text-[12px] text-gray-700">
            For a reminder, or a watch: a run may tell you on your devices when it has something you'd want
            to know now.
          </span>
        </span>
      </label>
      {error && (
        <p role="alert" className="schedule-new-error text-[13px] text-destructive">
          {error}
        </p>
      )}
      <div className="flex justify-end gap-2">
        <Button type="button" variant="ghost" onClick={onDone} disabled={busy}>
          Cancel
        </Button>
        <Button type="submit" className="btn-schedule-create" disabled={busy || !text.trim() || !agentId}>
          {busy ? "Creating…" : "Create schedule"}
        </Button>
      </div>
    </form>
  );
}

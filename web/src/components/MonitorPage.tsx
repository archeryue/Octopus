import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { IconActivity, IconRefresh } from "@tabler/icons-react";
import { useSessionStore } from "../stores/sessionStore";
import { PageHeader } from "./PageHeader";

const API = window.location.origin;

const WINDOWS = ["1h", "24h", "7d", "30d"] as const;
type Window = (typeof WINDOWS)[number];

type Row = Record<string, string | number | null>;
type Overview = {
  window: string;
  counts: Row[];
  turns: Row[];
  errors: Row[];
  resources: Row[];
};

/** Column labels the raw SQL aliases do not read well as. */
const HEADINGS: Record<string, string> = {
  n: "count",
  ok_n: "ok",
  avg_ms: "avg",
  max_ms: "max",
  p50_ms: "p50",
  p95_ms: "p95",
  p99_ms: "p99",
  last_seen: "last seen",
  error_code: "error",
  installation: "connector",
  metric: "measure",
  kind: "what",
};

/** What each measure is, in words: the server's names are for queries
 *  (interaction-review.md §2.7). An unknown one is shown as it is. */
const NAMES: Record<string, string> = {
  engine_pss_mb: "engine memory (MB)",
  engine_process_count: "engines running",
  held_process_count: "engines held open",
  server_pss_mb: "Octopus's memory (MB)",
  mcp_sidecar_pss_mb: "connector helpers' memory (MB)",
  mcp_sidecar_count: "connector helpers running",
  turn: "turns",
  access: "sign-ins and API use",
  bg_task: "background tasks",
  connector_call: "connector calls",
  connector_reconnect_needed: "connectors needing a new sign-in",
  connector_refresh: "connector sign-ins renewed",
  connector_revoke: "connectors disconnected",
  delegation: "requests between Agents",
  http: "web requests",
  refresh: "sign-ins renewed",
  schedule_fire: "scheduled runs",
};

function heading(key: string): string {
  return HEADINGS[key] ?? key.replace(/_/g, " ");
}

function cell(key: string, value: string | number | null): string {
  if (value === null || value === undefined) return "—";
  if ((key === "metric" || key === "kind") && typeof value === "string") return NAMES[value] ?? value;
  if (key === "last_seen" && typeof value === "number") {
    return new Date(value * 1000).toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  }
  if (key.endsWith("_ms") && typeof value === "number") {
    return value >= 1000 ? `${(value / 1000).toFixed(1)}s` : `${Math.round(value)}ms`;
  }
  if (typeof value === "number") {
    return Number.isInteger(value) ? value.toLocaleString() : value.toFixed(2);
  }
  return String(value);
}

/** One report as a table. Empty says so, because a blank panel reads as
 *  "nothing wrong" when it means "nothing recorded". */
function Table({ title, rows }: { title: string; rows: Row[] }) {
  if (!rows?.length) {
    return (
      <section className="mb-6">
        <h3 className="mb-1.5 text-xs font-medium uppercase tracking-wide text-gray-700">
          {title}
        </h3>
        <p className="text-sm text-gray-500">Nothing recorded in this window.</p>
      </section>
    );
  }
  return <FilledTable title={title} rows={rows} />;
}

/** Wider than its box on a phone: the first column stays put, and the right
 *  edge says there is more until the reader has scrolled to it
 *  (interaction-review.md §3). */
function FilledTable({ title, rows }: { title: string; rows: Row[] }) {
  const cols = Object.keys(rows[0]);
  const scroller = useRef<HTMLDivElement | null>(null);
  const [more, setMore] = useState(false);
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el) return;
    const measure = () => setMore(el.scrollLeft + el.clientWidth < el.scrollWidth - 1);
    measure();
    el.addEventListener("scroll", measure, { passive: true });
    const ro = typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null;
    ro?.observe(el);
    return () => {
      el.removeEventListener("scroll", measure);
      ro?.disconnect();
    };
  }, [rows]);
  return (
    <section className="mb-6">
      <h3 className="mb-1.5 text-xs font-medium uppercase tracking-wide text-gray-700">
        {title}
      </h3>
      <div className="relative">
      {more && (
        <div
          className="monitor-more pointer-events-none absolute inset-y-0 right-0 z-10 flex w-14 items-center justify-end rounded-r-md bg-gradient-to-l from-white via-white/90 to-transparent pr-1.5 text-[11px] text-gray-700"
          aria-hidden
        >
          more →
        </div>
      )}
      <div ref={scroller} className="overflow-x-auto rounded-md border border-gray-200">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-gray-200 bg-gray-50 text-left">
              {cols.map((c, ci) => (
                <th
                  key={c}
                  className={`px-3 py-1.5 font-medium text-gray-700 ${ci === 0 ? "sticky left-0 bg-gray-50" : ""}`}
                >
                  {heading(c)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={i} className="border-b border-gray-100 last:border-0">
                {cols.map((c, ci) => (
                  <td
                    key={c}
                    className={`whitespace-nowrap px-3 py-1.5 ${
                      typeof r[c] === "number" ? "font-mono tabular-nums" : ""
                    } ${ci === 0 ? "sticky left-0 bg-white" : ""}`}
                  >
                    {cell(c, r[c])}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      </div>
    </section>
  );
}

export function MonitorPage({ onToggleSidebar }: { onToggleSidebar?: () => void }) {
  const token = useSessionStore((s) => s.token);
  const [window_, setWindow] = useState<Window>("24h");
  const [data, setData] = useState<Overview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(`${API}/api/monitor/overview?window=${window_}`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) {
        // 503 is the honest "no metrics file yet" case, not a failure.
        const body = await res.json().catch(() => ({}));
        setError(body.detail ?? `Request failed (${res.status})`);
        setData(null);
        return;
      }
      setData((await res.json()) as Overview);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, [token, window_]);

  useEffect(() => {
    void load();
  }, [load]);

  const turnCount = data?.counts.find((c) => c.kind === "turn")?.n ?? 0;

  return (
    <div className="monitor-page flex h-full min-h-0 flex-col">
      <PageHeader
        icon={<IconActivity size={15} />}
        crumbs={["Monitor"]}
        meta={<>{Number(turnCount).toLocaleString()} turns · last {window_}</>}
        actions={
          <button
            onClick={() => void load()}
            aria-label="Refresh"
            className="inline-flex size-9 items-center justify-center rounded-lg text-gray-700 hover:bg-gray-100 md:size-8"
          >
            <IconRefresh size={15} />
          </button>
        }
        onToggleSidebar={onToggleSidebar}
      />

      <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
        {/* In the page, not the header: on a phone the header has no room for
            it, and its buttons were 20 px tall (interaction-review.md §2.14). */}
        <div className="monitor-window mb-4 inline-flex rounded-lg border border-gray-300 p-0.5" role="group" aria-label="Window">
          {WINDOWS.map((w) => (
            <button
              key={w}
              onClick={() => setWindow(w)}
              aria-pressed={w === window_}
              className={`min-h-9 min-w-11 rounded-md px-3 text-[13px] md:min-h-8 ${
                w === window_ ? "bg-gray-200 font-medium text-gray-900" : "text-gray-700 hover:bg-gray-100"
              }`}
            >
              {w}
            </button>
          ))}
        </div>
        {error && (
          <p className="mb-4 rounded-md border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-700">
            {error}
          </p>
        )}
        {loading && !data && <p className="text-sm text-gray-500">Loading…</p>}
        {data && (
          <>
            <Table title="activity" rows={data.counts} />
            <Table title="turns" rows={data.turns} />
            <Table title="top errors" rows={data.errors} />
            <Table title="resources" rows={data.resources} />
            <p className="text-xs text-gray-500">Kept 30 days.</p>
            <details className="monitor-operators mt-2 text-xs text-gray-500">
              <summary className="cursor-pointer">For operators</summary>
              <p className="mt-1">
                Anything not shown here is a query away —{" "}
                <code className="font-mono">octopus monitor --since {window_}</code>, or
                sqlite3 against octopus-metrics.db.
              </p>
            </details>
          </>
        )}
      </div>
    </div>
  );
}

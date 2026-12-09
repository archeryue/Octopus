import { useCallback, useEffect, useState } from "react";
import { IconRefresh } from "@tabler/icons-react";
import { backendLabel } from "../lib/backends";
import { useSessionStore } from "../stores/sessionStore";

/** One harness CLI's last check (harness-errors.md §5) — `/api/backends` →
 * `health`. */
export interface CliHealth {
  backend: string;
  status: "ok" | "outdated" | "missing" | "broken";
  version: string | null;
  latest: string | null;
  path: string | null;
  detail: string | null;
  checked_at: string;
}

const PILL: Record<CliHealth["status"], { cls: string; label: string }> = {
  ok: { cls: "pill-success", label: "Installed" },
  outdated: { cls: "pill-warn", label: "Update available" },
  missing: { cls: "pill-warn", label: "Not installed" },
  broken: { cls: "pill-danger", label: "Not working" },
};

/** The engines this host can run, as installed: which CLI, which version,
 * whether it is current and — when it isn't working — what it said. A turn
 * that fails because the CLI is missing or broken otherwise reads like the
 * provider's fault. */
export function HarnessCliStatus() {
  const token = useSessionStore((s) => s.token);
  const identity = useSessionStore((s) => s.identity);
  // The recheck is the operator's (it spawns processes on the host): an admin,
  // or the one person on an install that has no accounts yet.
  const canRecheck = !!identity && (identity.is_admin || identity.user_id === null);
  const [health, setHealth] = useState<Record<string, CliHealth> | null>(null);
  const display = useSessionStore((s) => s.backendDisplay);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const res = await fetch(`${window.location.origin}/api/backends`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (res.ok) {
        const body = await res.json();
        setHealth((body.health ?? {}) as Record<string, CliHealth>);
        useSessionStore.getState().setBackendInfo(body);
      }
    } catch {
      // The page still works without it; the section says "not checked yet".
    }
  }, [token]);

  useEffect(() => {
    load();
  }, [load]);

  const recheck = async () => {
    setChecking(true);
    setError(null);
    try {
      const res = await fetch(`${window.location.origin}/api/backends/health`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) {
        setError(`Could not check again (${res.status}).`);
        return;
      }
      setHealth(((await res.json()).health ?? {}) as Record<string, CliHealth>);
    } catch {
      setError("Could not check again — the server is unreachable.");
    } finally {
      setChecking(false);
    }
  };

  const rows = Object.values(health ?? {}).sort((a, b) =>
    a.backend.localeCompare(b.backend)
  );

  return (
    <section className="cli-health mt-5" aria-label="Engine CLIs">
      <div className="mb-2.5 flex items-center gap-3">
        <h2 className="font-mono text-[11px] uppercase tracking-wide text-gray-700">
          Engine CLIs on this host
        </h2>
        {canRecheck && (
          <button
            type="button"
            className="btn-cli-recheck ml-auto inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-[12px] text-gray-800 hover:bg-gray-100 disabled:opacity-50"
            onClick={recheck}
            disabled={checking}
          >
            <IconRefresh size={13} className={checking ? "animate-spin" : ""} />
            {checking ? "Checking…" : "Check again"}
          </button>
        )}
      </div>
      {error && <p className="mb-2 text-[12.5px] text-destructive">{error}</p>}
      {rows.length === 0 ? (
        <p className="cli-health-empty text-[13px] text-gray-700">
          {health === null ? "Loading…" : "Not checked yet."}
        </p>
      ) : (
        <div className="card divide-y divide-gray-300">
          {rows.map((h) => {
            const pill = PILL[h.status];
            return (
              <div
                key={h.backend}
                className={`cli-health-row cli-${h.backend} px-5 py-3`}
                data-status={h.status}
              >
                <div className="flex items-center gap-3">
                  <span className="text-[14px] font-semibold text-gray-950">
                    {backendLabel(display, h.backend)}
                  </span>
                  <span className="font-mono text-[12px] text-gray-800">
                    {h.version ?? "—"}
                    {h.status === "outdated" && h.latest && ` → ${h.latest}`}
                  </span>
                  <span className={`pill ${pill.cls} ml-auto`}>{pill.label}</span>
                </div>
                {h.detail && h.status !== "ok" && (
                  <p className="cli-health-detail mt-1.5 break-words font-mono text-[11.5px] text-gray-800">
                    {h.detail}
                  </p>
                )}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}

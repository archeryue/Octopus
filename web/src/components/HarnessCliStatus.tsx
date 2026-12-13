import { useCallback, useEffect, useMemo, useState } from "react";
import { IconRefresh } from "@tabler/icons-react";
import type { CliUpdateStarted } from "../api";
import { backendLabel } from "../lib/backends";
import { addSessionInfo } from "../lib/hydrateSession";
import { selectSession } from "../lib/selectSession";
import { Button } from "./ui/button";
import { useSessionStore, type Agent } from "../stores/sessionStore";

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

/** The agents an update can be handed to: the sidebar's first, then the rest
 * by name. */
function releaseAgents(agents: Agent[]): Agent[] {
  return agents
    .filter((a) => !a.archived)
    .sort((a, b) => {
      if (a.pinned !== b.pinned) return a.pinned ? -1 : 1;
      if (a.pinned) return (a.pin_order ?? 0) - (b.pin_order ?? 0);
      return a.name.localeCompare(b.name);
    });
}

/** The engines this host can run, as installed: which CLI, which version,
 * whether it is current and — when it isn't working — what it said. A turn
 * that fails because the CLI is missing or broken otherwise reads like the
 * provider's fault.
 *
 * Only the admin is told a newer release exists — the server leaves it out
 * for everyone else — and only the admin can start one (harness-errors.md
 * §5.1). A CLI is pinned in the image, so **Update** installs nothing: it
 * hands the release to one of the admin's agents, in a session of its own
 * that moves the pin and goes through staging before production. */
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
  const agents = useSessionStore((s) => s.agents);
  const candidates = useMemo(() => releaseAgents(agents), [agents]);
  // The CLI whose release is being set up, and who is to do it.
  const [updating, setUpdating] = useState<string | null>(null);
  const [agentId, setAgentId] = useState("");
  const [starting, setStarting] = useState(false);
  const [updateError, setUpdateError] = useState<string | null>(null);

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

  const openUpdate = (backend: string) => {
    setUpdating(backend);
    setUpdateError(null);
    setAgentId(candidates[0]?.id ?? "");
  };

  const startUpdate = async (backend: string) => {
    setStarting(true);
    setUpdateError(null);
    try {
      const res = await fetch(
        `${window.location.origin}/api/backends/${encodeURIComponent(backend)}/update`,
        {
          method: "POST",
          headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
          body: JSON.stringify({ agent_id: agentId }),
        }
      );
      if (!res.ok) {
        const body = await res.json().catch(() => null);
        setUpdateError(
          typeof body?.detail === "string" ? body.detail : `Could not start it (${res.status}).`
        );
        return;
      }
      const { session } = (await res.json()) as CliUpdateStarted;
      setUpdating(null);
      addSessionInfo(session);
      await selectSession(session.id, session.agent_id);
    } catch {
      setUpdateError("Could not start it — the server is unreachable.");
    } finally {
      setStarting(false);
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
                {/* Wraps on a phone: the status and Update go under the
                    name and version rather than off the card
                    (interaction-review.md §1.5). */}
                <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                  <span className="whitespace-nowrap text-[14px] font-semibold text-gray-950">
                    {backendLabel(display, h.backend)}
                  </span>
                  <span className="whitespace-nowrap font-mono text-[12px] text-gray-800">
                    {h.version ?? "—"}
                    {h.status === "outdated" && h.latest && ` → ${h.latest}`}
                  </span>
                  <span className={`pill ${pill.cls} ml-auto`}>{pill.label}</span>
                  {canRecheck && h.status === "outdated" && updating !== h.backend && (
                    <Button
                      variant="outline"
                      size="sm"
                      className="btn-cli-update"
                      onClick={() => openUpdate(h.backend)}
                    >
                      Update…
                    </Button>
                  )}
                </div>
                {h.detail && h.status !== "ok" && (
                  <p className="cli-health-detail mt-1.5 break-words font-mono text-[11.5px] text-gray-800">
                    {h.detail}
                  </p>
                )}
                {updating === h.backend && h.latest && (
                  <div className="cli-update mt-3 rounded-md border border-gray-300 bg-gray-50 px-4 py-3">
                    <p className="text-[13px] text-gray-900">
                      {backendLabel(display, h.backend)} is pinned in the Octopus image, so
                      updating it to {h.latest} is a release: an agent moves the pin, runs
                      every suite against the new version, and ships it — staging first,
                      then production, which waits for your Confirm.
                    </p>
                    {candidates.length === 0 ? (
                      <p className="mt-2 text-[12.5px] text-destructive">
                        You have no agent to hand it to.
                      </p>
                    ) : (
                      <label className="mt-2.5 flex items-center gap-2 text-[13px] text-gray-900">
                        Released by
                        <select
                          className="cli-update-agent h-9 max-w-[16rem] rounded-lg border border-gray-400 bg-card px-3 text-[13.5px] text-gray-900 outline-none transition-colors focus:border-primary focus:ring-[3px] focus:ring-primary/10"
                          value={agentId}
                          onChange={(e) => setAgentId(e.target.value)}
                        >
                          {candidates.map((a) => (
                            <option key={a.id} value={a.id}>
                              {a.name}
                            </option>
                          ))}
                        </select>
                      </label>
                    )}
                    {updateError && (
                      <p className="cli-update-error mt-2 text-[12.5px] text-destructive">
                        {updateError}
                      </p>
                    )}
                    <div className="mt-3 flex gap-2">
                      <Button
                        size="sm"
                        className="btn-cli-update-start"
                        disabled={!agentId || starting}
                        onClick={() => startUpdate(h.backend)}
                      >
                        {starting ? "Starting…" : `Release ${h.latest}`}
                      </Button>
                      <Button
                        variant="outline"
                        size="sm"
                        className="btn-cli-update-cancel"
                        onClick={() => setUpdating(null)}
                        disabled={starting}
                      >
                        Cancel
                      </Button>
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}

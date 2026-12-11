import { useEffect, useState } from "react";
import { IconPlugConnected } from "@tabler/icons-react";

import {
  fetchAppConnectors,
  fetchCatalog,
  fetchInstallations,
  setAppConnectors,
} from "../api/connectors";
import { useSessionStore } from "../stores/sessionStore";
import { Popover } from "./ui/popover";

/** Which of the user's connectors an application may run actions of
 * (endlexapi-connector.md §6) — the app-side twin of an agent's Connectors
 * section. Only kinds with host-executed actions can be used by an app, so
 * only those are offered. Each toggle saves at once.
 *
 * A header popover, like the backend panel: the app keeps the whole pane. */
export function AppConnectorsPanel({ appId }: { appId: string }) {
  const token = useSessionStore((s) => s.token);
  const catalog = useSessionStore((s) => s.connectorCatalog);
  const installations = useSessionStore((s) => s.connectorInstallations);
  const setCatalog = useSessionStore((s) => s.setConnectorCatalog);
  const setInstallations = useSessionStore((s) => s.setConnectorInstallations);
  const [open, setOpen] = useState(false);
  const [enabled, setEnabled] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);

  const withActions = new Set(
    catalog.filter((c) => (c.actions ?? []).length > 0).map((c) => c.kind)
  );
  const usable = installations.filter((i) => withActions.has(i.kind));

  // The catalog says which kinds have actions; it is otherwise loaded only by
  // the Connectors page.
  useEffect(() => {
    if (!token) return;
    if (catalog.length === 0)
      fetchCatalog(token)
        .then((c) => Array.isArray(c) && setCatalog(c))
        .catch(() => {});
    if (installations.length === 0)
      fetchInstallations(token)
        .then((i) => Array.isArray(i) && setInstallations(i))
        .catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token]);

  useEffect(() => {
    if (!token) return;
    fetchAppConnectors(token, appId)
      .then((ids) => setEnabled(Array.isArray(ids) ? ids : []))
      .catch(() => setEnabled([]));
  }, [token, appId]);

  const toggle = async (id: string, on: boolean) => {
    const next = on ? [...enabled, id] : enabled.filter((x) => x !== id);
    setError(null);
    setEnabled(next);
    try {
      setEnabled(await setAppConnectors(token, appId, next));
    } catch (e) {
      setEnabled(enabled);
      setError((e as Error).message);
    }
  };

  if (usable.length === 0 && enabled.length === 0) return null;

  return (
    <Popover
      open={open}
      onClose={() => setOpen(false)}
      label="Connectors"
      panelClassName="w-[320px]"
      trigger={
        <button
          type="button"
          className="btn-application-connectors inline-flex h-8 items-center gap-1.5 rounded-lg px-2 text-gray-700 transition-colors hover:bg-gray-100 hover:text-gray-950"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          title="Connectors this app may use"
        >
          <IconPlugConnected size={16} />
          {enabled.length > 0 && (
            <span className="font-mono text-[11px]">{enabled.length}</span>
          )}
        </button>
      }
    >
      <div className="app-connectors space-y-2">
        <p className="text-[12.5px] leading-relaxed text-gray-800">
          Connectors this app may run actions of. It never sees their
          credentials; actions that move something live run only from the
          app&apos;s own page.
        </p>
        <div className="card divide-y divide-gray-300">
          {usable.map((inst) => {
            const on = enabled.includes(inst.id);
            return (
              <label
                key={inst.id}
                className="app-connector-item flex cursor-pointer items-center gap-2.5 px-3 py-2"
              >
                <input
                  type="checkbox"
                  checked={on}
                  onChange={(e) => toggle(inst.id, e.target.checked)}
                  aria-label={`Let this app use ${inst.label}`}
                />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-[13px] font-medium text-gray-950">
                    {inst.label}
                  </span>
                  <span className="block font-mono text-[11px] text-gray-700">{inst.kind}</span>
                </span>
              </label>
            );
          })}
        </div>
        {error && <p className="text-xs text-destructive">{error}</p>}
      </div>
    </Popover>
  );
}

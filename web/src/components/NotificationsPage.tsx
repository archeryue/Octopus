import { useCallback, useEffect, useMemo, useState } from "react";
import { IconBell, IconPlus, IconX } from "@tabler/icons-react";
import type { NotifierInfo } from "../api";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { Label } from "./ui/label";
import { PageHeader } from "./PageHeader";
import { setApplicationNotifications } from "../api/applications";
import { useSessionStore, type Application } from "../stores/sessionStore";
import { AppIcon } from "./AppIcon";
import { NotifyToggle } from "./NotifyToggle";

const API = `${window.location.origin}/api`;

/** Where you are told (agent-notify.md §5): this device's switch, every
 * device of yours and every webhook, each removable. A page of its own, next
 * to Account in the account menu, because it answers a question of its own —
 * what can reach you, and where — and because the switch is per device, so a
 * person turning it on on a new phone has to find it at once. And which of
 * their apps may tell them anything (§8), each switched on by them alone. */
export function NotificationsPage({ onToggleSidebar }: { onToggleSidebar: () => void }) {
  const token = useSessionStore((s) => s.token);
  const [devices, setDevices] = useState(0);
  return (
    <div className="notifications-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        className="notifications-header"
        icon={<IconBell size={17} className="shrink-0 text-gray-700" />}
        crumbs={["Octopus", "Notifications"]}
        onToggleSidebar={onToggleSidebar}
      />
      <div className="min-h-0 flex-1 overflow-y-auto px-5 py-5">
        <div className="mx-auto flex w-full max-w-2xl flex-col gap-8">
          <section className="account-section notifications">
            <h2 className="text-[15px] font-semibold text-gray-950">This device</h2>
            <p className="mb-3 mt-1 text-[12.5px] leading-relaxed text-gray-700">
              Told when an Agent asks you something, or tells you something that can&apos;t wait — a reminder
              that is due, a watch that found what it waits for. Each device is turned on by itself.
            </p>
            {/* This device's switch, and the list it is one of: turning it on
                or off shows in the list at once. */}
            <NotifyToggle onChange={() => setDevices((n) => n + 1)} />
          </section>
          <section className="account-section app-notifications">
            <h2 className="text-[15px] font-semibold text-gray-950">App notifications</h2>
            <p className="mb-3 mt-1 text-[12.5px] leading-relaxed text-gray-700">
              An app of yours can tell you on your devices when something happens — a job done, a value
              crossing its line — once you let it. Each is off until you turn it on; a tap opens the app.
            </p>
            <AppNotificationsPanel token={token} />
          </section>
          <section className="account-section notification-targets">
            <h2 className="text-[15px] font-semibold text-gray-950">Devices and webhooks</h2>
            <p className="mb-3 mt-1 text-[12.5px] leading-relaxed text-gray-700">
              Everywhere Octopus tells you. Remove a device you no longer have here.
            </p>
            <NotifierPanel token={token} refresh={devices} />
          </section>
        </div>
      </div>
    </div>
  );
}

/** One switch per app of the person's (agent-notify.md §8). The apps that
 * ship with Octopus are not listed: none of them sends notifications, and a
 * switch that does nothing is noise. Archived apps leave the list; their
 * grant is kept for when they come back. */
function AppNotificationsPanel({ token }: { token: string }) {
  const applications = useSessionStore((s) => s.applications);
  const [busy, setBusy] = useState<string | null>(null);
  const [failed, setFailed] = useState<{ id: string; message: string } | null>(null);
  const apps = useMemo(
    () =>
      applications
        .filter((a) => !a.archived && !a.bundled)
        .sort((a, b) => a.name.localeCompare(b.name)),
    [applications]
  );

  const toggle = async (app: Application) => {
    if (busy) return;
    setBusy(app.id);
    setFailed(null);
    try {
      const updated = await setApplicationNotifications(token, app.id, !app.allow_notifications);
      useSessionStore.getState().upsertApplication(updated as Application);
    } catch (e) {
      setFailed({ id: app.id, message: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy(null);
    }
  };

  if (apps.length === 0) {
    return (
      <div className="app-notifications-empty text-sm text-muted-foreground italic px-1 py-2">
        No apps of yours yet. An app you or an Agent builds shows here.
      </div>
    );
  }
  return (
    <div className="app-notification-list flex flex-col gap-1">
      {apps.map((app) => {
        const on = !!app.allow_notifications;
        return (
          <div
            key={app.id}
            className="app-notification-item flex items-center gap-3 rounded-lg border-[0.7px] border-border px-3 py-2"
            data-app={app.id}
          >
            <AppIcon app={app} />
            <span className="min-w-0 flex-1">
              <span className="block truncate text-sm text-foreground">{app.name}</span>
              <span className="block truncate text-xs text-muted-foreground">
                {failed?.id === app.id ? (
                  <span className="text-destructive">{failed.message}</span>
                ) : on ? (
                  "May notify you"
                ) : (
                  "Off: it cannot notify you"
                )}
              </span>
            </span>
            <button
              type="button"
              role="switch"
              aria-checked={on}
              aria-label={on ? `Stop ${app.name} notifying you` : `Let ${app.name} notify you`}
              disabled={busy === app.id}
              className={`btn-app-notify relative h-6 w-11 shrink-0 rounded-full transition-colors disabled:opacity-60 ${
                on ? "bg-primary" : "bg-gray-400"
              }`}
              onClick={() => toggle(app)}
            >
              <span
                className={`absolute top-0.5 size-5 rounded-full bg-white shadow transition-all ${
                  on ? "left-[22px]" : "left-0.5"
                }`}
              />
            </button>
          </div>
        );
      })}
    </div>
  );
}

function NotifierPanel({ token, refresh = 0 }: { token: string; refresh?: number }) {
  const [items, setItems] = useState<NotifierInfo[]>([]);
  const [showForm, setShowForm] = useState(false);
  const [label, setLabel] = useState("");
  const [url, setUrl] = useState("");
  const [error, setError] = useState<string | null>(null);

  // Memoized so the reference is stable across renders. As a plain object it
  // was rebuilt every render, which meant fetchItems could not list it as a
  // dependency without re-firing the effect below on every render — so it was
  // omitted, and React Compiler then refused to preserve the memoization at
  // all. Stable identity fixes both.
  const headers = useMemo(
    () => ({
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
    }),
    [token]
  );

  const fetchItems = useCallback(async () => {
    try {
      const res = await fetch(`${API}/notifiers`, { headers });
      if (!res.ok) return;
      const body: unknown = await res.json();
      // Only a list is a list of targets: anything else leaves it as it was.
      if (Array.isArray(body)) setItems(body as NotifierInfo[]);
    } catch {
      // The list stays as it was; the next visit reads it again.
    }
  }, [headers]);

  // Load-on-mount. The rule is aimed at setState called *synchronously* in
  // an effect body, which cascades renders; here the only setState is
  // setItems inside fetchItems, after `await fetch(...)` has resolved. React's
  // own guidance treats fetching-to-sync-with-an-external-system in an effect
  // as correct — the lint cannot see through the async boundary to tell the
  // two cases apart.
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    fetchItems();
  }, [fetchItems, refresh]);

  const create = async () => {
    setError(null);
    if (!label.trim() || !url.trim()) {
      setError("Both label and URL are required.");
      return;
    }
    try {
      const res = await fetch(`${API}/notifiers`, {
        method: "POST",
        headers,
        body: JSON.stringify({
          type: "webhook",
          label: label.trim(),
          config: { url: url.trim() },
        }),
      });
      if (!res.ok) {
        setError(`Server returned ${res.status}.`);
        return;
      }
      const created: NotifierInfo = await res.json();
      setItems([...items, created]);
      setLabel("");
      setUrl("");
      setShowForm(false);
    } catch (e) {
      setError(String(e));
    }
  };

  const remove = async (id: string) => {
    try {
      const res = await fetch(`${API}/notifiers/${id}`, {
        method: "DELETE",
        headers,
      });
      if (res.ok) setItems(items.filter((n) => n.id !== id));
    } catch {
      // ignore
    }
  };

  return (
    <div className="notifier-panel space-y-3">
      <div className="text-xs text-muted-foreground leading-relaxed">
        Webhook targets receive a POST with{" "}
        <code className="font-mono">
          {"{type, title, message, session_id, session_name}"}
        </code>{" "}
        when a session goes idle, and when an Agent tells you something.
      </div>

      <div className="notifier-list flex flex-col gap-1">
        {items.length === 0 && !showForm && (
          <div className="text-sm text-muted-foreground italic px-1 py-2">
            No devices or webhooks yet.
          </div>
        )}
        {items.map((n) => (
          <div
            key={n.id}
            className="notifier-item group flex items-center gap-2 rounded-lg border-[0.7px] border-border px-3 py-2"
          >
            <span className="text-[10px] font-semibold uppercase tracking-wider text-primary-700 bg-primary-100 px-1.5 py-0.5 rounded">
              {n.type === "browser_push" ? "device" : n.type}
            </span>
            <span className="flex-1 min-w-0">
              <span className="block text-sm text-foreground truncate">
                {n.label}
              </span>
              <span className="block text-xs text-muted-foreground font-mono truncate">
                {n.type === "browser_push"
                  ? "Told when an Agent asks or tells you"
                  : (n.config as { url?: string }).url || ""}
              </span>
            </span>
            {/* Shown on touch, where there is no hover to reveal it
                (ui-principles.md): a device listed here may be one the
                person no longer has, and this is the only way to drop it. */}
            <button
              className="btn-delete inline-flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground hover:bg-destructive/10 hover:text-destructive opacity-0 group-hover:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100 transition-opacity"
              onClick={() => remove(n.id)}
              title={n.type === "browser_push" ? "Stop telling this device" : "Delete notifier"}
            >
              <IconX size={14} />
            </button>
          </div>
        ))}
      </div>

      {!showForm && (
        <Button
          variant="outline"
          size="sm"
          className="btn-notifier-add"
          onClick={() => setShowForm(true)}
        >
          <IconPlus size={14} />
          Add webhook
        </Button>
      )}

      {showForm && (
        <div className="notifier-form rounded-lg border-[0.7px] border-border bg-card p-4 space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="notifier-label">Label</Label>
            <Input
              id="notifier-label"
              placeholder="e.g. ntfy.sh / Slack hook"
              value={label}
              onChange={(e) => setLabel(e.target.value)}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="notifier-url">Webhook URL</Label>
            <Input
              id="notifier-url"
              placeholder="https://example.com/hook"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
            />
          </div>
          {error && (
            <div className="text-xs text-destructive">{error}</div>
          )}
          <div className="flex justify-end gap-2">
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                setShowForm(false);
                setError(null);
              }}
            >
              Cancel
            </Button>
            <Button
              className="btn-notifier-create"
              size="sm"
              onClick={create}
            >
              Save
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

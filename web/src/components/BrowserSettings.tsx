import { useCallback, useEffect, useMemo, useState } from "react";
import {
  IconCheck,
  IconCopy,
  IconEye,
  IconEyeOff,
  IconKey,
  IconLogout,
  IconPlus,
  IconX,
} from "@tabler/icons-react";
import type { NotifierInfo } from "../api";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { Label } from "./ui/label";
import { useSessionStore } from "../stores/sessionStore";
import { turnOff } from "../lib/browserNotifications";
import { NotifyToggle } from "./NotifyToggle";

const API = `${window.location.origin}/api`;

/** What was the Settings dialog, as sections of the Account page
 * (interaction-review.md §2.11): this browser's connection and its token —
 * hidden until asked for, since a token on screen is one a passer-by can read
 * — changing the install token while there are no accounts, and where
 * notifications go. */
export function BrowserSettings({ installToken }: { installToken: boolean }) {
  const token = useSessionStore((s) => s.token);
  const setToken = useSessionStore((s) => s.setToken);
  const [shown, setShown] = useState(false);
  const [copied, setCopied] = useState(false);
  const [devices, setDevices] = useState(0);

  const serverUrl = typeof window !== "undefined" ? window.location.origin : "";

  const copyToken = () => {
    navigator.clipboard?.writeText(token).catch(() => {});
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  };

  const signOut = async () => {
    // This browser stops being told about the account it is leaving.
    await turnOff(token).catch(() => {});
    setToken("");
    window.location.reload();
  };

  const masked = token ? `${"•".repeat(12)}${token.slice(-4)}` : "";

  return (
    <>
      <section className="account-section browser-settings">
        <h2 className="text-[15px] font-semibold text-gray-950">This browser</h2>
        <p className="mt-1 text-[12.5px] leading-relaxed text-gray-700">
          Where it is connected, and the token it signs in with.
        </p>
        <dl className="mt-3 grid gap-3 text-sm">
          <div className="settings-row grid gap-1">
            <dt className="text-[12px] text-gray-700">Server</dt>
            <dd className="settings-value break-all font-mono text-[13px] text-foreground">{serverUrl}</dd>
          </div>
          <div className="settings-row grid gap-1">
            <dt className="text-[12px] text-gray-700">Access token</dt>
            <dd className="flex flex-wrap items-center gap-2">
              <code className="token-value min-w-0 flex-1 break-all rounded-lg border-[0.7px] border-gray-400 bg-input px-3 py-2 font-mono text-[13px] text-foreground">
                {token ? (shown ? token : masked) : <span className="text-muted-foreground">(none)</span>}
              </code>
              <Button
                className="btn-show-token"
                variant="outline"
                size="sm"
                onClick={() => setShown(!shown)}
                disabled={!token}
                aria-pressed={shown}
              >
                {shown ? <IconEyeOff size={16} /> : <IconEye size={16} />}
                {shown ? "Hide" : "Show"}
              </Button>
              <Button className="btn-copy-token" variant="outline" size="sm" onClick={copyToken} disabled={!token}>
                {copied ? (
                  <>
                    <IconCheck size={16} />
                    Copied
                  </>
                ) : (
                  <>
                    <IconCopy size={16} />
                    Copy
                  </>
                )}
              </Button>
            </dd>
          </div>
        </dl>
        {installToken && <RotateTokenPanel token={token} />}
        <div className="mt-4">
          <Button className="btn-signout" variant="outline" onClick={signOut}>
            <IconLogout size={16} />
            Sign out
          </Button>
        </div>
      </section>
      <section className="account-section notifications">
        <h2 className="text-[15px] font-semibold text-gray-950">Notifications</h2>
        <p className="mb-3 mt-1 text-[12.5px] leading-relaxed text-gray-700">
          Where you are told when an Agent asks you something, and the
          addresses Octopus calls when a conversation finishes its work.
        </p>
        {/* This browser's switch, and the list it is one of: turning it on
            or off shows in the list at once. */}
        <NotifyToggle onChange={() => setDevices((n) => n + 1)} />
        <div className="mt-4">
          <NotifierPanel token={token} refresh={devices} />
        </div>
      </section>
    </>
  );
}

// ---------------------------------------------------------------------------
// Notifier panel — list / add / delete webhook targets
// ---------------------------------------------------------------------------

/** Change the access token (token-rotation.md).
 *
 * One button, because rotating is one operation: the server re-encrypts every
 * stored secret with the new key, writes it to the env file it actually reads,
 * swaps its own live setting and hands the new token to the clients already
 * signed in — so this tab, and every other one, carries on without a
 * re-login. No file to edit, no restart, nothing to keep in sync by hand.
 */
function RotateTokenPanel({ token }: { token: string }) {
  const [next, setNext] = useState("");
  const [revoke, setRevoke] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);

  const rotate = async () => {
    if (!next.trim() || busy) return;
    setBusy(true);
    setError(null);
    setDone(null);
    try {
      const res = await fetch(`${window.location.origin}/api/auth/rotate`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({
          new_token: next.trim(),
          revoke_other_clients: revoke,
        }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => null);
        throw new Error(body?.detail || `HTTP ${res.status}`);
      }
      const body = (await res.json()) as {
        env_files: string[];
        reencrypted: Record<string, number>;
      };
      const secrets = Object.values(body.reencrypted).reduce((a, b) => a + b, 0);
      // The token this client uses arrives over the WebSocket, so by the time
      // this renders the tab is already on the new one.
      setDone(
        `Rotated. ${secrets} stored secret${secrets === 1 ? "" : "s"} re-encrypted; ` +
          `wrote ${body.env_files.join(", ")}.`
      );
      setNext("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Rotation failed");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="settings-row rotate-token space-y-1.5 border-t border-border pt-3">
      <div className="settings-label text-xs font-semibold uppercase tracking-wider text-muted-foreground">
        Change token
      </div>
      <p className="text-xs leading-relaxed text-muted-foreground">
        Re-encrypts every stored credential with the new token and updates the
        env file — no restart. Signed-in devices keep working unless you revoke
        them.
      </p>
      <div className="flex items-center gap-2">
        <Input
          className="input-new-token flex-1 font-mono"
          type="password"
          autoComplete="new-password"
          placeholder="New token (12+ characters)"
          value={next}
          onChange={(e) => setNext(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") rotate();
          }}
        />
        <Button
          className="btn-rotate-token"
          variant="outline"
          size="sm"
          onClick={rotate}
          disabled={busy || !next.trim()}
        >
          <IconKey size={16} />
          {busy ? "Rotating…" : "Rotate"}
        </Button>
      </div>
      <label className="flex items-center gap-2 text-xs text-muted-foreground">
        <input
          type="checkbox"
          className="input-revoke-others"
          checked={revoke}
          onChange={(e) => setRevoke(e.target.checked)}
        />
        Sign out other devices (use when the old token leaked)
      </label>
      {error && (
        <p className="rotate-token-error text-xs text-destructive">{error}</p>
      )}
      {done && <p className="rotate-token-done text-xs text-success">{done}</p>}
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
        when a session goes idle.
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
                  ? "Told when an Agent asks you"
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

import { useState } from "react";
import {
  IconCheck,
  IconCopy,
  IconEye,
  IconEyeOff,
  IconKey,
  IconLogout,
} from "@tabler/icons-react";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { useSessionStore } from "../stores/sessionStore";
import { turnOff } from "../lib/browserNotifications";

/** What was the Settings dialog, as sections of the Account page
 * (interaction-review.md §2.11): this browser's connection and its token —
 * hidden until asked for, since a token on screen is one a passer-by can read
 * — and changing the install token while there are no accounts. Where
 * notifications go is a page of its own (`NotificationsPage`). */
export function BrowserSettings({ installToken }: { installToken: boolean }) {
  const token = useSessionStore((s) => s.token);
  const setToken = useSessionStore((s) => s.setToken);
  const [shown, setShown] = useState(false);
  const [copied, setCopied] = useState(false);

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
  );
}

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

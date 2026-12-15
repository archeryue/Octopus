import { useCallback, useEffect, useState } from "react";
import { IconBell, IconBellOff } from "@tabler/icons-react";

import { currentState, turnOff, turnOn, type NotifyState } from "../lib/browserNotifications";
import { useSessionStore } from "../stores/sessionStore";
import { Button } from "./ui/button";

const SAID = {
  on: "On in this browser: when an Agent asks you something or has something to tell you, this device is told.",
  off: "Get a notification on this device when an Agent asks you something or has something to tell you.",
  blocked: "This browser was told not to show Octopus's notifications. Allow them in its site settings, then come back.",
  "needs-home-screen":
    "On an iPhone or iPad, notifications come to Octopus added to the home screen: Share, then Add to Home Screen, and open it from there.",
  unsupported: "This browser cannot show notifications from a site.",
} satisfies Record<NotifyState, string>;

/** Where the prompt under an Agent's question was put away, per browser. */
const DISMISSED = "octopus.notify.offer-dismissed";

/**
 * Notifications in this browser (browser-notifications.md): the switch on the
 * Notifications page, and — `offer` — the one line under an Agent's question, which
 * is where a person learns they want them. The offer shows only while they
 * are off and can be turned on, and goes for good once put away.
 */
export function NotifyToggle({ offer = false, onChange }: { offer?: boolean; onChange?: () => void }) {
  const token = useSessionStore((s) => s.token);
  const [state, setState] = useState<NotifyState | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [dismissed, setDismissed] = useState(() => offer && localStorage.getItem(DISMISSED) === "1");

  useEffect(() => {
    let live = true;
    void currentState().then((s) => {
      if (live) setState(s);
    });
    return () => {
      live = false;
    };
  }, []);

  const flip = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      if (state === "on") {
        await turnOff(token);
        setState("off");
      } else {
        setState(await turnOn(token));
      }
      onChange?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }, [state, token, onChange]);

  if (state === null) return null;

  if (offer) {
    if (state !== "off" || dismissed) return null;
    return (
      <div className="notify-offer flex flex-wrap items-center gap-2 px-3 pb-3 text-[12.5px] text-muted-foreground" data-testid="notify-offer">
        <IconBell size={14} className="shrink-0 text-primary" />
        <span className="min-w-0 flex-1">Not looking when an Agent asks or has something to tell you? Get a notification on this device.</span>
        <Button size="sm" variant="outline" className="btn-notify-on" disabled={busy} onClick={flip}>
          Turn on
        </Button>
        <button
          type="button"
          className="btn-notify-dismiss min-h-8 px-2 text-[12px] underline decoration-dotted"
          onClick={() => {
            localStorage.setItem(DISMISSED, "1");
            setDismissed(true);
          }}
        >
          Not now
        </button>
        {error && <span className="w-full text-destructive">{error}</span>}
      </div>
    );
  }

  const canFlip = state === "on" || state === "off";
  return (
    <div className="notify-toggle space-y-2 rounded-lg border-[0.7px] border-border px-3 py-3" data-state={state}>
      <div className="flex flex-wrap items-center gap-3">
        {state === "on" ? (
          <IconBell size={18} className="shrink-0 text-primary" />
        ) : (
          <IconBellOff size={18} className="shrink-0 text-muted-foreground" />
        )}
        <span className="min-w-0 flex-1 text-sm text-foreground">{SAID[state]}</span>
        {canFlip && (
          <Button size="sm" variant={state === "on" ? "outline" : "default"} className="btn-notify-toggle" disabled={busy} onClick={flip}>
            {state === "on" ? "Turn off" : "Turn on"}
          </Button>
        )}
      </div>
      {error && <div className="text-[12.5px] text-destructive">{error}</div>}
    </div>
  );
}

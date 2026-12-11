/**
 * An Application beside the conversation (apps-in-the-conversation.md §5).
 *
 * `ConversationSplit` is the session page's frame: the chat, and — when this
 * session has a panel open — a drag handle and the panel. On a narrow screen
 * the panel is a full-height sheet over the chat instead (index.css, `max-width`
 * as mobile.md has it): the same component, a different frame.
 *
 * The panel shows one app at a time with a back stack (stores/panelStore.ts).
 * It moves an already-open app to a new page the way the app's `octopus.json`
 * says (`navigate`): by its hash, by an `octopus:v1:navigate` message, or —
 * with no manifest, always correct — by reloading the frame at the new URL.
 * It listens to the app (`octopus:v1:location`, `octopus:v1:open`) only from
 * the frame it mounted, on this origin, and only in the protocol's shapes.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import type { KeyboardEvent, PointerEvent, ReactNode } from "react";
import {
  IconAlertTriangle,
  IconArrowLeft,
  IconCheck,
  IconLink,
  IconMaximize,
  IconX,
} from "@tabler/icons-react";

import type { AppManifest } from "../api";
import { appTargetUrl, fetchApplicationManifest, primeAppCookie } from "../api/applications";
import { MSG, readAppMessage } from "../lib/appLink";
import { openSessionFromApp } from "../lib/selectSession";
import { cn } from "../lib/utils";
import { PANEL_MIN_PX, usePanelStore, type PanelEntry } from "../stores/panelStore";
import { useSessionStore, type Application } from "../stores/sessionStore";
import { useViewStore } from "../stores/viewStore";
import { AppIcon } from "./AppIcon";
import { PluginView } from "./PluginView";

// The chat keeps at least this much of the row, as the panel does.
const CHAT_MIN_PX = 360;
const KEY_STEP_PX = 32;

const NO_ENTRIES: PanelEntry[] = [];

export function ConversationSplit({ children }: { children: ReactNode }) {
  const sessionId = useSessionStore((s) => s.activeSessionId);
  const entries = usePanelStore((s) => (sessionId ? s.panels[sessionId] : undefined)) ?? NO_ENTRIES;
  const width = usePanelStore((s) => s.width);
  const setWidth = usePanelStore((s) => s.setWidth);
  const rowRef = useRef<HTMLDivElement>(null);
  const [dragging, setDragging] = useState(false);
  const current = entries[entries.length - 1];

  const clamp = (px: number) => {
    const row = rowRef.current?.clientWidth ?? 0;
    const max = row > 0 ? Math.max(PANEL_MIN_PX, row - CHAT_MIN_PX) : px;
    return Math.min(Math.max(px, PANEL_MIN_PX), max);
  };

  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    setDragging(true);
  };
  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    if (!dragging || !rowRef.current) return;
    setWidth(clamp(rowRef.current.getBoundingClientRect().right - e.clientX));
  };
  const onPointerUp = (e: PointerEvent<HTMLDivElement>) => {
    if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId);
    setDragging(false);
  };
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "ArrowLeft") setWidth(clamp(width + KEY_STEP_PX));
    else if (e.key === "ArrowRight") setWidth(clamp(width - KEY_STEP_PX));
    else return;
    e.preventDefault();
  };

  return (
    <div ref={rowRef} className={cn("conversation-split flex min-h-0 min-w-0 flex-1", dragging && "select-none")}>
      <div className="conversation-chat flex min-h-0 min-w-0 flex-1 flex-col">{children}</div>
      {sessionId && current && (
        <>
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize the app panel"
            aria-valuenow={width}
            aria-valuemin={PANEL_MIN_PX}
            tabIndex={0}
            className="app-panel-handle w-1.5 shrink-0 cursor-col-resize bg-gray-200 transition-colors hover:bg-primary/40 focus-visible:bg-primary/60 focus:outline-none"
            onPointerDown={onPointerDown}
            onPointerMove={onPointerMove}
            onPointerUp={onPointerUp}
            onPointerCancel={onPointerUp}
            onKeyDown={onKeyDown}
          />
          {/* A frame under the pointer swallows its moves, so while the
              handle is dragged a shield sits over the app. */}
          <AppPanel
            sessionId={sessionId}
            entry={current}
            canGoBack={entries.length > 1}
            width={width}
            shielded={dragging}
          />
        </>
      )}
    </div>
  );
}

function AppPanel({
  sessionId,
  entry,
  canGoBack,
  width,
  shielded,
}: {
  sessionId: string;
  entry: PanelEntry;
  canGoBack: boolean;
  width: number;
  shielded: boolean;
}) {
  const app = useSessionStore((s) => s.applications.find((a) => a.id === entry.app)) ?? null;
  const { back, close } = usePanelStore.getState();
  const [copied, setCopied] = useState(false);

  const openFull = () => useSessionStore.getState().openApplication(entry.app, entry.target);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(appTargetUrl(entry.app, entry.target));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1400);
    } catch {
      // No clipboard (an insecure origin): nothing to copy to.
    }
  };

  return (
    <section
      className="app-panel relative flex min-h-0 shrink-0 flex-col border-l border-gray-300 bg-card"
      style={{ width }}
      aria-label={app ? `${app.name} beside the conversation` : "App panel"}
      data-testid="app-panel"
    >
      <header className="app-panel-header flex h-12 shrink-0 items-center gap-1.5 border-b border-gray-300 px-2">
        <PanelButton label="Back" onClick={() => back(sessionId)} disabled={!canGoBack}>
          <IconArrowLeft size={16} />
        </PanelButton>
        {app && <AppIcon app={app} className="shrink-0" />}
        <div className="min-w-0 flex-1 leading-tight">
          <div className="app-panel-title truncate text-[13px] font-semibold text-gray-950">
            {entry.title}
          </div>
          {app && app.name !== entry.title && (
            <div className="truncate text-[11px] text-muted-foreground">{app.name}</div>
          )}
        </div>
        {!entry.view && (
          <PanelButton label={copied ? "Link copied" : "Copy link"} onClick={copy}>
            {copied ? <IconCheck size={16} /> : <IconLink size={16} />}
          </PanelButton>
        )}
        {!entry.view && (
          <PanelButton label="Open full width" onClick={openFull} disabled={!app}>
            <IconMaximize size={16} />
          </PanelButton>
        )}
        <PanelButton label="Close the panel" onClick={() => close(sessionId)}>
          <IconX size={17} />
        </PanelButton>
      </header>
      <div className="relative min-h-0 flex-1 bg-background">
        {entry.view ? (
          <PanelView sessionId={sessionId} viewId={entry.view} />
        ) : !app || app.archived ? (
          <PanelNote>This application is no longer available.</PanelNote>
        ) : app.status === "ready" ? (
          // Keyed by the app: another app is another document, and nothing of
          // this one's state (its src, its manifest) carries over.
          <AppFrame key={app.id} sessionId={sessionId} app={app} entry={entry} />
        ) : app.status === "building" ? (
          <PanelNote spinner>{app.name} is being built — it appears here when it's ready.</PanelNote>
        ) : (
          <PanelNote warn>{app.error || `${app.name} didn't build.`}</PanelNote>
        )}
        {shielded && <div className="absolute inset-0" />}
      </div>
    </section>
  );
}

/** A Connector's page beside the chat: the same page, mounted afresh in full. */
function PanelView({ sessionId, viewId }: { sessionId: string; viewId: string }) {
  const view = useViewStore((s) => s.views[sessionId]?.find((v) => v.id === viewId));
  if (!view) return <PanelNote>This page is no longer in the conversation.</PanelNote>;
  return <PluginView key={view.id} sessionId={sessionId} view={view} mode="fullscreen" />;
}

function PanelButton({
  label,
  onClick,
  disabled,
  children,
}: {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      title={label}
      aria-label={label}
      className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg text-gray-700 transition-colors hover:bg-gray-100 hover:text-gray-950 disabled:pointer-events-none disabled:opacity-35"
    >
      {children}
    </button>
  );
}

function PanelNote({ children, spinner, warn }: { children: ReactNode; spinner?: boolean; warn?: boolean }) {
  return (
    <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 px-6 text-center">
      {spinner && (
        <span className="inline-block size-5 rounded-full border-2 border-primary/30 border-t-primary animate-spin" />
      )}
      {warn && <IconAlertTriangle size={20} className="text-destructive" />}
      <p className="max-w-xs text-sm text-muted-foreground">{children}</p>
    </div>
  );
}

/** The app's own document. Mounted once per app; a new page in the same app
 * is a navigation of this frame, not a new one. */
function AppFrame({ sessionId, app, entry }: { sessionId: string; app: Application; entry: PanelEntry }) {
  const token = useSessionStore((s) => s.token);
  const frameRef = useRef<HTMLIFrameElement>(null);
  const [manifest, setManifest] = useState<AppManifest | null>(null);
  // The frame's first page. Every later move is a navigation of the element
  // itself — the frame is the external system these effects synchronise, so
  // its `src` is set on the DOM, never kept as React state.
  const [initialSrc] = useState(() => appTargetUrl(app.id, entry.target));
  // Makes a reload of the same URL a new URL (the server sends no-store, but
  // assigning an unchanged `src` does not navigate at all).
  const version = useRef(0);
  const shownSeq = useRef(entry.seq);
  const builtAt = useRef(app.last_built_at);

  const reload = (target: string) => {
    if (frameRef.current) frameRef.current.src = appTargetUrl(app.id, target, ++version.current);
  };

  // Before the frame reaches the DOM — its request starts the moment it does
  // (the same reasoning as ApplicationView).
  useMemo(() => {
    if (token) primeAppCookie(token);
  }, [token]);

  useEffect(() => {
    let cancelled = false;
    fetchApplicationManifest(token, app.id)
      .then((m) => !cancelled && setManifest(m))
      .catch(() => !cancelled && setManifest({ links: [], navigate: null }));
    return () => {
      cancelled = true;
    };
  }, [token, app.id, app.last_built_at]);

  // A finished rebuild swaps in where the user is, as the full view does.
  useEffect(() => {
    if (builtAt.current === app.last_built_at) return;
    builtAt.current = app.last_built_at;
    reload(usePanelStore.getState().panels[sessionId]?.at(-1)?.target ?? "");
  });

  // Octopus asked for a page (an open, a Back): move the frame there.
  useEffect(() => {
    if (shownSeq.current === entry.seq) return;
    // How to move depends on how the app navigates, which its manifest says.
    // The frame and the manifest load together, so a link opened before the
    // manifest arrives waits for it (this effect runs again when it lands; a
    // manifest that fails to load is the empty one) — deciding without it
    // would reload a hash app that only needed its fragment changed.
    if (manifest === null) return;
    shownSeq.current = entry.seq;
    const win = frameRef.current?.contentWindow;
    const wanted = new URL(appTargetUrl(app.id, entry.target));
    if (win && manifest?.navigate === "message") {
      win.postMessage({ type: MSG.navigate, target: entry.target }, window.location.origin);
      return;
    }
    if (win && manifest?.navigate === "hash") {
      try {
        const here = new URL(win.location.href);
        here.hash = "";
        here.searchParams.delete("v");
        const there = new URL(wanted.href);
        there.hash = "";
        if (here.href === there.href) {
          // Only the fragment differs: a same-document navigation, which
          // fires the app's `hashchange` and does not reload it.
          const next = new URL(win.location.href);
          next.hash = wanted.hash;
          win.location.assign(next.href);
          return;
        }
      } catch {
        // Not readable (it navigated somewhere we can't see): reload below.
      }
    }
    reload(entry.target);
  });

  // What the app tells us — only from this frame, on this origin.
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) return;
      if (!frameRef.current || event.source !== frameRef.current.contentWindow) return;
      const msg = readAppMessage(event.data);
      if (!msg) return;
      if (msg.type === MSG.location) {
        usePanelStore.getState().located(sessionId, msg.target, msg.title);
        return;
      }
      if (msg.type === MSG.session) {
        void openSessionFromApp(msg.session_id);
        return;
      }
      const target = useSessionStore
        .getState()
        .applications.find((a) => a.id === (msg.app ?? app.id) && !a.archived);
      if (!target) return;
      if (msg.mode === "full") {
        useSessionStore.getState().openApplication(target.id, msg.target);
      } else {
        usePanelStore.getState().open(sessionId, { app: target.id, target: msg.target, title: target.name });
      }
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [sessionId, app.id]);

  return (
    <iframe
      ref={frameRef}
      className="app-panel-frame absolute inset-0 h-full w-full border-0 bg-white"
      src={initialSrc}
      title={app.name}
      // As ApplicationView: same origin so the app's localStorage works; no
      // top navigation, so it can never take the Octopus tab away.
      sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-modals allow-downloads"
    />
  );
}

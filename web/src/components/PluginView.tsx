/**
 * A Connector's page in the conversation (mcp-apps-host.md §7): under the call
 * it came with, or beside the chat in the panel.
 *
 * Its height is known before anything loads — the last the page asked for, or
 * 240 px — and inline it is never taller than 480. A page grows only where the
 * reader can see it: a change asked for while it is above the screen waits
 * until it comes back. It is mounted only near the screen and told to go when
 * it leaves; every mount gives it its input and result again.
 *
 * Who it is from is drawn by Octopus, outside the page. Before a Connector's
 * page first shows, its person is asked; so before it sends a message as them,
 * and before a link opens.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { IconAlertTriangle } from "@tabler/icons-react";

import {
  callViewTool,
  openView,
  readViewResource,
  sendViewMessage,
  setViewTrust,
  tellView,
  ViewRefused,
  type OpenedView,
  type PluginViewInfo,
} from "../api/views";
import { AppBridge, PageRefused, type DisplayMode, type HostContext } from "../lib/mcpAppsHost";
import { act, Declined, type Asking, type By } from "../lib/sessionAction";
import { cn } from "../lib/utils";
import { usePanelStore } from "../stores/panelStore";
import { useSessionStore } from "../stores/sessionStore";
import { useViewStore } from "../stores/viewStore";
import { ErrorBoundary } from "./ErrorBoundary";
import { SessionFrame } from "./SessionFrame";
import { Button } from "./ui/button";

export const FIRST_HEIGHT = 240;
export const INLINE_MAX = 480;
const MIN_HEIGHT = 48;

type Ask = { text: ReactNode; choices: { label: string; value: string; primary?: boolean }[] };

/** The page under its call, or a note that it is beside the chat. */
export function InlinePluginView({ sessionId, view }: { sessionId: string; view: PluginViewInfo }) {
  const inPanel = usePanelStore((s) => s.panels[sessionId]?.at(-1)?.view === view.id);
  if (inPanel) {
    return (
      <SessionFrame className={PAGE_FRAME} from={fromLine(view)} data={{ "data-view": view.id }}>
        <p className="px-3 py-2.5 text-[13px] text-muted-foreground">Shown in the side panel.</p>
      </SessionFrame>
    );
  }
  return <PluginView sessionId={sessionId} view={view} mode="inline" />;
}

/** A Connector's page, kept to its own place: whatever goes wrong drawing it is
 * said where it would have been, and the conversation around it carries on. */
export function PluginView(props: { sessionId: string; view: PluginViewInfo; mode: DisplayMode }) {
  const { view, mode } = props;
  return (
    <ErrorBoundary
      label={`page ${view.id}`}
      resetKey={view.id}
      fallback={(_, retry) => {
        const note = (
          <div className="flex flex-wrap items-center gap-2 px-3 py-2.5">
            <IconAlertTriangle size={15} className="shrink-0 text-warn-foreground" />
            <p className="min-w-0 flex-1 text-[13px] text-gray-900">
              {view.from ?? "This"}'s page could not be shown.
            </p>
            <Button size="sm" variant="secondary" className="btn-page-retry" onClick={retry}>
              Try again
            </Button>
          </div>
        );
        return mode === "fullscreen" ? (
          <div className="plugin-view-panel absolute inset-0">{note}</div>
        ) : (
          <SessionFrame className={PAGE_FRAME} from={fromLine(view)} data={{ "data-view": view.id }}>
            {note}
          </SessionFrame>
        );
      }}
    >
      <PageBody {...props} />
    </ErrorBoundary>
  );
}

function PageBody({
  sessionId,
  view,
  mode,
}: {
  sessionId: string;
  view: PluginViewInfo;
  mode: DisplayMode;
}) {
  const token = useSessionStore((s) => s.token);
  const shownOnce = useViewStore((s) => !!s.shownOnce[view.source]);
  const frame = useRef<HTMLIFrameElement>(null);
  const bridge = useRef<AppBridge | null>(null);
  const usedAt = useRef(0);
  // Mounted only near the screen (a long conversation must not hold forty
  // pages); beside the chat it is always in sight.
  const [near, setNear] = useState(mode === "fullscreen");
  const [opened, setOpened] = useState<OpenedView | null>(null);
  const [failed, setFailed] = useState<{ text: string; gone: boolean } | null>(null);
  const [height, setHeight] = useState(() => clampInline(view.height ?? FIRST_HEIGHT));
  const [ask, setAsk] = useState<(Ask & { done: (value: string) => void }) | null>(null);
  const [trusted, setTrusted] = useState(false);
  // A page that says it is only ever shown whole is a card that opens the panel.
  const [wholeOnly, setWholeOnly] = useState(false);

  useEffect(() => {
    if (!near || opened || failed) return;
    let live = true;
    openView(token, view.id)
      .then((o) => live && (setOpened(o), setTrusted(!!o.trust.pages)))
      .catch((e: unknown) => {
        if (!live) return;
        const status = e instanceof ViewRefused ? e.status : 0;
        // Pages not set up here: the call's text stands, as anywhere without pages.
        if (status === 409) return setFailed({ text: "", gone: false });
        setFailed({ text: e instanceof Error ? e.message : "The page could not be opened.", gone: status === 410 });
      });
    return () => {
      live = false;
    };
  }, [near, opened, failed, token, view.id]);

  const openBeside = () => void act(besideAction(sessionId, view), { by: "person" });

  // What the page may cause goes through the one action function, as a
  // page's: its person is asked here, in the page's own dialog.
  const asPage = useCallback(
    (): By => ({
      by: "page",
      usedAt: usedAt.current,
      sendTrusted: !!opened?.trust.send,
      ask: (q: Asking) => new Promise<string>((done) => setAsk({ ...question(q), done })),
      trustSend: async () => {
        if (opened) opened.trust = await setViewTrust(token, view.id, { pages: true, send: true });
      },
    }),
    [opened, token, view.id]
  );
  const asked = async <T,>(work: Promise<T>): Promise<T> => {
    try {
      return await work;
    } catch (e) {
      if (e instanceof Declined) throw new PageRefused(e.message);
      throw e;
    }
  };
  const answer = (value: string) => {
    ask?.done(value);
    setAsk(null);
  };

  // Shown at once when its provider's pages are the person's own, or they let
  // this provider's pages show, always or for this tab.
  const allowed = trusted || shownOnce || (opened !== null && !opened.asks_first);
  const live = near && opened !== null && allowed && !(wholeOnly && mode === "inline");

  useEffect(() => {
    // Using the page moves focus into its frame: that is the gesture a page
    // needs before it may take itself beside the chat.
    const onBlur = () => {
      if (document.activeElement === frame.current) usedAt.current = Date.now();
    };
    window.addEventListener("blur", onBlur);
    return () => window.removeEventListener("blur", onBlur);
  }, []);

  useEffect(() => {
    if (!live || !frame.current || !opened) return;
    const origin = new URL(opened.frame_url).origin;
    const b = new AppBridge(
      frame.current,
      origin,
      {
        html: opened.html,
        allow: opened.allow,
        sandbox: opened.sandbox,
        toolInput: opened.arguments,
        toolResult: opened.result,
        context: hostContext(opened, mode, frame.current.parentElement?.clientWidth),
      },
      {
        callTool: (name, args) =>
          asked(
            act(
              {
                do: "call",
                run: () =>
                  callViewTool(token, view.id, name, args).catch((e: unknown) => {
                    throw new Declined(e instanceof Error ? e.message : "It could not be done.");
                  }),
              },
              asPage()
            )
          ),
        readResource: (uri) => readViewResource(token, view.id, uri),
        openLink: async (url) => {
          await asked(act({ do: "link", url }, asPage()));
        },
        message: async (content) => {
          const text = content
            .map((b) => (b && typeof b === "object" && "text" in b ? String((b as { text: unknown }).text) : ""))
            .join("\n");
          await asked(act({ do: "send", text, deliver: () => sendViewMessage(token, view.id, content) }, asPage()));
        },
        requestDisplayMode: async (wanted) => {
          if (wanted === mode) return mode;
          if (wanted === "fullscreen") {
            return (await act(besideAction(sessionId, view), asPage())) ? "fullscreen" : mode;
          }
          await act({ do: "close", sessionId }, asPage());
          return "inline";
        },
        updateModelContext: (context) =>
          asked(act({ do: "tell", deliver: () => tellView(token, view.id, { model_context: context }) }, asPage())) as Promise<void>,
        pageModes: (modes) => {
          if (mode === "inline" && modes.length > 0 && !modes.includes("inline")) setWholeOnly(true);
        },
        sizeChanged: (h) => {
          if (mode === "fullscreen") return;
          // The frame applies it, and holds it while the page is above the reader.
          setHeight(clampInline(h));
          void tellView(token, view.id, { height: h }).catch(() => {});
        },
      }
    );
    bridge.current = b;
    b.start();
    return () => {
      bridge.current = null;
      void b.stop();
    };
  }, [live, opened, mode, sessionId, token, view, asPage]);

  if (failed && !failed.text) return null;

  const body = failed ? (
    <p className="flex items-center gap-2 px-3 py-2.5 text-[13px] text-muted-foreground">
      <IconAlertTriangle size={15} className="shrink-0 text-warn-foreground" />
      {failed.gone ? `${failed.text.replace(/\.$/, "")}, so its page cannot be shown.` : failed.text}
    </p>
  ) : wholeOnly && mode === "inline" ? (
    <div className="flex items-center gap-2 px-3 py-2.5">
      <p className="min-w-0 flex-1 text-[13px] text-gray-900">This page is shown in the side panel.</p>
      <Button size="sm" className="btn-page-open" onClick={() => openBeside()}>
        Open
      </Button>
    </div>
  ) : opened && !allowed ? (
    <div className="flex flex-wrap items-center gap-2 px-3 py-2.5">
      <p className="min-w-0 flex-1 text-[13px] text-gray-900">
        Show {view.from ?? "this Connector"}'s page here? It runs apart from Octopus and can use only
        its own tools.
      </p>
      <Button size="sm" variant="secondary" onClick={() => useViewStore.getState().allowOnce(view.source)}>
        Allow once
      </Button>
      <Button
        size="sm"
        className="btn-page-always"
        onClick={() =>
          void setViewTrust(token, view.id, { pages: true, send: !!opened.trust.send }).then(
            () => setTrusted(true)
          )
        }
      >
        Always allow
      </Button>
    </div>
  ) : (
    <div className={mode === "fullscreen" ? "absolute inset-0 bg-white" : "relative h-full bg-white"}>
      {live && opened && (
        <iframe
          ref={frame}
          src={opened.frame_url}
          title={`${view.from ?? "Page"}: ${view.tool}`}
          className="plugin-page absolute inset-0 h-full w-full border-0"
          // The outer frame needs its own origin (allow-same-origin) to hold
          // the page; it can never take the tab, open a window or a form.
          sandbox="allow-scripts allow-same-origin allow-forms"
          allow={opened.allow}
          referrerPolicy="no-referrer"
        />
      )}
      {ask && (
        <div className="absolute inset-0 flex items-center justify-center bg-gray-950/40 p-3">
          <div className="max-w-sm rounded-xl bg-card p-3 shadow-lg" role="dialog" aria-label="The page asks">
            <div className="text-[13px] text-gray-950">{ask.text}</div>
            <div className="mt-2.5 flex justify-end gap-2">
              {ask.choices.map((c) => (
                <Button key={c.value} size="sm" variant={c.primary ? "default" : "secondary"} onClick={() => answer(c.value)}>
                  {c.label}
                </Button>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );

  if (mode === "fullscreen") return <div className="plugin-view-panel absolute inset-0">{body}</div>;
  // A note (failed, open beside, allow) takes its own height; the page, the
  // height it asked for.
  const sized = !failed && !(wholeOnly && mode === "inline") && !(opened && !allowed);
  return (
    <SessionFrame
      onNear={setNear}
      className={cn(PAGE_FRAME, opened?.prefers_border === false && "border-0")}
      height={sized ? height : undefined}
      from={{ ...fromLine(view), onLarger: openBeside }}
      data={{ "data-view": view.id }}
    >
      {body}
    </SessionFrame>
  );
}

const PAGE_FRAME = "plugin-view overflow-hidden rounded-lg border border-gray-300";

function fromLine(view: PluginViewInfo) {
  return { name: view.from ?? "A page", what: view.tool };
}

function besideAction(sessionId: string, view: PluginViewInfo) {
  return {
    do: "open" as const,
    sessionId,
    entry: { app: "", target: "", title: `${view.from ?? "Page"} · ${view.tool}`, view: view.id },
  };
}

/** What the page's dialog says for one thing a page asks. */
function question(q: Asking): Ask {
  if (q.kind === "link") {
    return {
      text: (
        <>
          Open <b>{q.subject}</b> in a new tab?
        </>
      ),
      choices: [
        { label: "Cancel", value: "no" },
        { label: "Open", value: "yes", primary: true },
      ],
    };
  }
  return {
    text: (
      <>
        Send this as you?
        <span className="mt-1 block max-h-20 overflow-y-auto whitespace-pre-wrap rounded-md bg-gray-100 px-2 py-1 text-[12.5px] text-gray-900">
          {q.subject}
        </span>
      </>
    ),
    choices: [
      { label: "Cancel", value: "no" },
      { label: "Always send", value: "always" },
      { label: "Send", value: "yes", primary: true },
    ],
  };
}

function clampInline(h: number): number {
  return Math.min(Math.max(Math.round(h), MIN_HEIGHT), INLINE_MAX);
}

export function hostContext(opened: OpenedView, mode: DisplayMode, width?: number): HostContext {
  const css = getComputedStyle(document.body);
  return {
    theme: "light",
    displayMode: mode,
    availableDisplayModes: ["inline", "fullscreen"],
    containerDimensions: mode === "inline" ? { width, maxHeight: INLINE_MAX } : {},
    locale: navigator.language,
    timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    platform: window.matchMedia("(max-width: 767px)").matches ? "mobile" : "web",
    toolInfo: { id: opened.id, tool: opened.tool_info },
    styles: {
      variables: {
        "--font-sans": css.fontFamily,
        "--color-text-primary": css.color,
        "--color-background-primary": "#ffffff",
        "--border-radius-md": "8px",
      },
    },
  };
}

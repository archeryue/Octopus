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

import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { IconAlertTriangle, IconArrowsDiagonal, IconPlugConnected } from "@tabler/icons-react";

import {
  callViewTool,
  openView,
  readViewResource,
  sendViewMessage,
  setConnectorTrust,
  tellView,
  ViewRefused,
  type OpenedView,
  type PluginViewInfo,
} from "../api/views";
import { AppBridge, PageRefused, linkHost, type DisplayMode, type HostContext } from "../lib/mcpAppsHost";
import { cn } from "../lib/utils";
import { usePanelStore } from "../stores/panelStore";
import { useSessionStore } from "../stores/sessionStore";
import { useViewStore } from "../stores/viewStore";
import { ErrorBoundary } from "./ErrorBoundary";
import { Button } from "./ui/button";

export const FIRST_HEIGHT = 240;
export const INLINE_MAX = 480;
const MIN_HEIGHT = 48;
// A page may take itself beside the chat only just after the person used it.
const GESTURE_MS = 5000;

type Ask = { text: ReactNode; choices: { label: string; value: string; primary?: boolean }[] };

/** The page under its call, or a note that it is beside the chat. */
export function InlinePluginView({ sessionId, view }: { sessionId: string; view: PluginViewInfo }) {
  const inPanel = usePanelStore((s) => s.panels[sessionId]?.at(-1)?.view === view.id);
  if (inPanel) {
    return (
      <Frame view={view}>
        <p className="px-3 py-2.5 text-[13px] text-muted-foreground">Shown beside the chat.</p>
      </Frame>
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
              {view.connector ?? "This Connector"}'s page could not be shown.
            </p>
            <Button size="sm" variant="secondary" className="btn-page-retry" onClick={retry}>
              Try again
            </Button>
          </div>
        );
        return mode === "fullscreen" ? (
          <div className="plugin-view-panel absolute inset-0">{note}</div>
        ) : (
          <Frame view={view}>{note}</Frame>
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
  const shownOnce = useViewStore((s) => !!s.shownOnce[view.installation_id]);
  const box = useRef<HTMLDivElement>(null);
  const frame = useRef<HTMLIFrameElement>(null);
  const bridge = useRef<AppBridge | null>(null);
  const held = useRef<number | null>(null);
  const usedAt = useRef(0);
  const [near, setNear] = useState(mode === "fullscreen");
  const [opened, setOpened] = useState<OpenedView | null>(null);
  const [failed, setFailed] = useState<{ text: string; gone: boolean } | null>(null);
  const [height, setHeight] = useState(() => clampInline(view.height ?? FIRST_HEIGHT));
  const [ask, setAsk] = useState<(Ask & { done: (value: string) => void }) | null>(null);
  const [trusted, setTrusted] = useState(false);
  // A page that says it is only ever shown whole is a card that opens the panel.
  const [wholeOnly, setWholeOnly] = useState(false);

  // Mounted only near the screen (a long conversation must not hold forty pages).
  useEffect(() => {
    if (mode === "fullscreen" || !box.current) return;
    const io = new IntersectionObserver(([e]) => setNear(e.isIntersecting), { rootMargin: "100% 0px" });
    io.observe(box.current);
    return () => io.disconnect();
  }, [mode]);

  // A height the page asked for while above the screen, applied once in sight.
  useEffect(() => {
    if (mode === "fullscreen" || !box.current) return;
    const io = new IntersectionObserver(([e]) => {
      if (e.isIntersecting && held.current !== null) {
        setHeight(held.current);
        held.current = null;
      }
    });
    io.observe(box.current);
    return () => io.disconnect();
  }, [mode]);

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

  const openBeside = () => showBeside(sessionId, view);

  const askPerson = (a: Ask) => new Promise<string>((done) => setAsk({ ...a, done }));
  const answer = (value: string) => {
    ask?.done(value);
    setAsk(null);
  };

  const allowed = trusted || shownOnce;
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
        context: hostContext(opened, mode, box.current?.clientWidth),
      },
      {
        callTool: async (name, args) => {
          try {
            return await callViewTool(token, view.id, name, args);
          } catch (e) {
            throw new PageRefused(e instanceof Error ? e.message : "It could not be done.");
          }
        },
        readResource: (uri) => readViewResource(token, view.id, uri),
        openLink: async (url) => {
          const host = linkHost(url);
          if (!host) throw new PageRefused("That is not a web address.");
          const go = await askPerson({
            text: (
              <>
                Open <b>{host}</b> in a new tab?
              </>
            ),
            choices: [
              { label: "Cancel", value: "no" },
              { label: "Open", value: "yes", primary: true },
            ],
          });
          if (go !== "yes") throw new PageRefused("Its person did not open it.");
          window.open(url, "_blank", "noopener,noreferrer");
        },
        message: async (content) => {
          const text = content
            .map((b) => (b && typeof b === "object" && "text" in b ? String((b as { text: unknown }).text) : ""))
            .join("\n")
            .trim();
          if (!text) throw new PageRefused("The message is empty.");
          if (!opened.trust.send) {
            const go = await askPerson({
              text: (
                <>
                  Send this as you?
                  <span className="mt-1 block max-h-20 overflow-y-auto whitespace-pre-wrap rounded-md bg-gray-100 px-2 py-1 text-[12.5px] text-gray-900">
                    {text}
                  </span>
                </>
              ),
              choices: [
                { label: "Cancel", value: "no" },
                { label: "Always send", value: "always" },
                { label: "Send", value: "yes", primary: true },
              ],
            });
            if (go === "no") throw new PageRefused("Its person did not send it.");
            if (go === "always") {
              opened.trust = await setConnectorTrust(token, view.installation_id, { pages: true, send: true });
            }
          }
          await sendViewMessage(token, view.id, content);
        },
        requestDisplayMode: async (wanted) => {
          if (wanted === mode) return mode;
          if (wanted === "fullscreen") {
            if (Date.now() - usedAt.current > GESTURE_MS) return mode;
            showBeside(sessionId, view);
            return "fullscreen";
          }
          usePanelStore.getState().close(sessionId);
          return "inline";
        },
        updateModelContext: (context) => tellView(token, view.id, { model_context: context }),
        pageModes: (modes) => {
          if (mode === "inline" && modes.length > 0 && !modes.includes("inline")) setWholeOnly(true);
        },
        sizeChanged: (h) => {
          if (mode === "fullscreen") return;
          const next = clampInline(h);
          const above = (box.current?.getBoundingClientRect().bottom ?? 1) < 0;
          if (above) held.current = next;
          else setHeight(next);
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
  }, [live, opened, mode, sessionId, token, view]);

  if (failed && !failed.text) return null;

  const body = failed ? (
    <p className="flex items-center gap-2 px-3 py-2.5 text-[13px] text-muted-foreground">
      <IconAlertTriangle size={15} className="shrink-0 text-warn-foreground" />
      {failed.gone ? "Its Connector is gone, so its page cannot be shown." : failed.text}
    </p>
  ) : wholeOnly && mode === "inline" ? (
    <div className="flex items-center gap-2 px-3 py-2.5">
      <p className="min-w-0 flex-1 text-[13px] text-gray-900">This page is shown beside the chat.</p>
      <Button size="sm" className="btn-page-open" onClick={() => openBeside()}>
        Open
      </Button>
    </div>
  ) : opened && !allowed ? (
    <div className="flex flex-wrap items-center gap-2 px-3 py-2.5">
      <p className="min-w-0 flex-1 text-[13px] text-gray-900">
        Show {view.connector ?? "this Connector"}'s page here? It runs apart from Octopus and can use only
        its own tools.
      </p>
      <Button size="sm" variant="secondary" onClick={() => useViewStore.getState().allowOnce(view.installation_id)}>
        Allow once
      </Button>
      <Button
        size="sm"
        className="btn-page-always"
        onClick={() =>
          void setConnectorTrust(token, view.installation_id, { pages: true, send: !!opened.trust.send }).then(
            () => setTrusted(true)
          )
        }
      >
        Always allow
      </Button>
    </div>
  ) : (
    <div
      className="relative bg-white"
      style={mode === "fullscreen" ? { position: "absolute", inset: 0 } : { height }}
    >
      {live && opened && (
        <iframe
          ref={frame}
          src={opened.frame_url}
          title={`${view.connector ?? "Connector"}: ${view.tool}`}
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
  return (
    <Frame view={view} border={opened?.prefers_border !== false} innerRef={box} onExpand={openBeside}>
      {body}
    </Frame>
  );
}

/** Who a page is from, drawn by Octopus so no page can pass for another. */
function Frame({
  view,
  children,
  border = true,
  innerRef,
  onExpand,
}: {
  view: PluginViewInfo;
  children: ReactNode;
  border?: boolean;
  innerRef?: React.Ref<HTMLDivElement>;
  onExpand?: () => void;
}) {
  return (
    <div
      ref={innerRef}
      className={cn("plugin-view overflow-hidden rounded-lg", border ? "border border-gray-300" : "")}
      data-view={view.id}
    >
      <div className="flex h-8 items-center gap-1.5 border-b border-gray-300 bg-gray-50 px-2.5 text-[12px] text-gray-700">
        <IconPlugConnected size={13} className="shrink-0 text-primary" />
        <span className="min-w-0 truncate">
          <span className="font-medium text-gray-900">{view.connector ?? "A Connector"}</span> · {view.tool}
        </span>
        {onExpand && (
          <button
            type="button"
            className="btn-page-expand ml-auto inline-flex size-6 items-center justify-center rounded-md hover:bg-gray-200"
            title="Show beside the chat"
            aria-label="Show beside the chat"
            onClick={onExpand}
          >
            <IconArrowsDiagonal size={13} />
          </button>
        )}
      </div>
      {children}
    </div>
  );
}

function showBeside(sessionId: string, view: PluginViewInfo): void {
  usePanelStore.getState().open(sessionId, {
    app: "",
    target: "",
    title: `${view.connector ?? "Connector"} · ${view.tool}`,
    view: view.id,
  });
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

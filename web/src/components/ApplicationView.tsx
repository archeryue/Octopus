import { useEffect, useMemo, useRef, useState } from "react";
import {
  IconAlertTriangle,
  IconArchive,
  IconArrowUp,
  IconDots,
  IconExternalLink,
  IconGitFork,
  IconLayoutSidebarRight,
  IconMessage,
  IconMessages,
  IconRefresh,
  IconWand,
} from "@tabler/icons-react";
import {
  appTargetUrl,
  archiveApplication,
  buildApplication,
  forkApplication,
  primeAppCookie,
} from "../api/applications";
import { MSG, readAppMessage } from "../lib/appLink";
import { openSessionFromApp, selectSession } from "../lib/selectSession";
import { useSessionStore } from "../stores/sessionStore";
import { usePanelStore } from "../stores/panelStore";
import { PageHeader } from "./PageHeader";
import { useNarrow } from "../hooks/useNarrow";
import { Button } from "./ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "./ui/dropdown-menu";
import { Popover } from "./ui/popover";
import { AppIcon } from "./AppIcon";
import { AppConnectorsPanel } from "./AppConnectorsPanel";
import { BackendPanel } from "./BackendPanel";

/** The main pane for one application (applications.md §7) — the browser-tab
 * view. Renders the app's own document in an iframe once it's `ready`, and
 * shows the build in progress before that.
 *
 * Everything else lives in the header (app-agent-access.md §7). Asking for a
 * change used to be a composer bar pinned under the page: ~60px of every app,
 * forever, for something you do rarely. It's now the **Iterate** popover,
 * which also carries the link into the build session, and the backend panel
 * and the app's own agent conversations are header menus for the same reason.
 * Below the header there is nothing but the app.
 *
 * An app that ships with Octopus (`app.bundled`, apps-in-the-conversation.md
 * §7) is never built, so in place of Iterate it has **Fork**: copy it into an
 * app of your own, which an agent can then change. */
export function ApplicationView({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const narrow = useNarrow();
  const applications = useSessionStore((s) => s.applications);
  const activeApplicationId = useSessionStore((s) => s.activeApplicationId);
  const target = useSessionStore((s) => s.activeApplicationTarget);
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const agents = useSessionStore((s) => s.agents);
  const upsertApplication = useSessionStore((s) => s.upsertApplication);
  const removeApplication = useSessionStore((s) => s.removeApplication);

  const sessions = useSessionStore((s) => s.sessions);

  const app = applications.find((a) => a.id === activeApplicationId) ?? null;
  const agent = agents.find((a) => a.id === app?.agent_id) ?? null;

  // The threads the running app has opened with an agent (app-agent-access.md
  // §3). They're hidden from the sidebar — an app that talks all day would
  // bury the user's own sessions — so this is where "what is my app saying to
  // my agent?" gets answered.
  const conversations = useMemo(
    () =>
      sessions
        .filter((s) => s.origin === "app" && s.app_id === app?.id)
        .sort((a, b) => b.created_at.localeCompare(a.created_at)),
    [sessions, app?.id]
  );

  const [request, setRequest] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [iterateOpen, setIterateOpen] = useState(false);
  const [forkOpen, setForkOpen] = useState(false);
  const [forkName, setForkName] = useState("");
  const [forkAgentId, setForkAgentId] = useState("");
  // Bumped to force the iframe to re-navigate (a same-src assignment is a
  // no-op). Also bumped on every fresh `last_built_at`, so a finished rebuild
  // swaps in without the user reaching for reload.
  const [nonce, setNonce] = useState(0);
  const lastBuiltRef = useRef<string | null>(null);
  const frameRef = useRef<HTMLIFrameElement | null>(null);

  const status = app?.status;
  const lastBuiltAt = app?.last_built_at ?? null;

  useEffect(() => {
    if (!app) return;
    if (lastBuiltRef.current !== lastBuiltAt) {
      lastBuiltRef.current = lastBuiltAt;
      setNonce((n) => n + 1);
    }
  }, [app, lastBuiltAt]);

  // The iframe and everything it loads authenticate with this cookie — an
  // iframe can't carry an Authorization header (applications.md §3). This has
  // to happen BEFORE the frame element reaches the DOM, because the browser
  // starts its request the moment it does — earlier than any effect would run.
  // A memo is the one hook that runs during render; the write is idempotent,
  // so a render React throws away costs nothing.
  useMemo(() => {
    if (token) primeAppCookie(token);
  }, [token]);

  // What the app asks of Octopus (apps-in-the-conversation.md §4.3) — only
  // from this frame, on this origin. Full width there is no conversation
  // beside it to report a location to, so `location` is not needed here; an
  // `open` goes beside the active conversation (or replaces this view), and a
  // `session` opens that conversation.
  const appId = app?.id;
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) return;
      if (!frameRef.current || event.source !== frameRef.current.contentWindow) return;
      const msg = readAppMessage(event.data);
      if (!msg || msg.type === MSG.location) return;
      if (msg.type === MSG.session) {
        void openSessionFromApp(msg.session_id);
        return;
      }
      const store = useSessionStore.getState();
      const wanted = store.applications.find((a) => a.id === (msg.app ?? appId) && !a.archived);
      if (!wanted) return;
      if (msg.mode === "panel" && store.activeSessionId) {
        usePanelStore
          .getState()
          .open(store.activeSessionId, { app: wanted.id, target: msg.target, title: wanted.name });
        store.showChat();
        return;
      }
      store.openApplication(wanted.id, msg.target);
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [appId]);

  // A pending request is cleared once its turn actually starts.
  useEffect(() => {
    if (status === "building") setBusy(false);
  }, [status]);

  const src = useMemo(
    () => (app ? appTargetUrl(app.id, target, nonce) : ""),
    [app, target, nonce]
  );

  if (!app) {
    return (
      <div className="application-view flex-1 flex items-center justify-center text-muted-foreground">
        <p className="text-sm">This application is no longer available.</p>
      </div>
    );
  }

  const archive = async () => {
    if (
      !window.confirm(
        `Archive "${app.name}"? It leaves the sidebar but keeps its files — ` +
          `restore it any time from All applications.`
      )
    )
      return;
    try {
      await archiveApplication(token, app.id);
      removeApplication(app.id);
    } catch {
      // The WS event would have done this too; leave the view as-is.
    }
  };

  // Back to the conversation, with this app at this page beside it
  // (apps-in-the-conversation.md §5.2).
  const openBeside = () => {
    if (!activeSessionId) return;
    usePanelStore
      .getState()
      .open(activeSessionId, { app: app.id, target, title: app.name });
    useSessionStore.getState().showChat();
  };

  const openBuildSession = () => {
    if (app.session_id) selectSession(app.session_id, app.agent_id);
  };

  const askForChanges = async () => {
    const prompt = request.trim();
    if (!prompt || busy) return;
    setBusy(true);
    setError(null);
    try {
      upsertApplication(await buildApplication(token, app.id, prompt));
      setRequest("");
      // The status badge in this same header takes over from here.
      setIterateOpen(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to start the build");
    } finally {
      setBusy(false);
    }
  };

  // Who changes the copy: the agent picked, else the Default Agent.
  const forkAgent =
    agents.find((a) => a.id === forkAgentId) ??
    agents.find((a) => a.is_system) ??
    agents[0] ??
    null;

  const toggleFork = () => {
    if (!forkOpen) {
      setForkName(`My ${app.name}`);
      setError(null);
    }
    setForkOpen((v) => !v);
  };

  const fork = async () => {
    const name = forkName.trim();
    if (!name || !forkAgent || busy) return;
    setBusy(true);
    setError(null);
    try {
      const copy = await forkApplication(token, app.id, name, forkAgent.id);
      upsertApplication(copy);
      setForkOpen(false);
      useSessionStore.getState().openApplication(copy.id, target);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to fork the application");
    } finally {
      setBusy(false);
    }
  };

  const statusBadge = app.bundled ? (
    <span className="app-status-badge app-status-bundled pill pill-neutral">
      <span className="dot" />
      <span className="app-status-label">Ships with Octopus</span>
      <span className="app-status-label-short">Octopus</span>
    </span>
  ) : (
    <span
      className={`app-status-badge app-status-${app.status} pill ${
        app.status === "building"
          ? "pill-neutral text-primary"
          : app.status === "failed"
          ? "pill-warn"
          : "pill-success"
      }`}
    >
      <span
        className={`dot ${app.status === "building" ? "animate-pulse" : ""}`}
      />
      {/* Two labels, one shown at a time (mobile.md §4). A phone header has
        * room for the app's name OR "Built by Octo", and the name is what
        * you came for — but "Building" still has to be legible, so the short
        * form says the state rather than dropping it. */}
      <span className="app-status-label">
        {app.status === "building"
          ? "Building"
          : app.status === "failed"
          ? "Build failed"
          : `Built by ${agent?.name ?? "an agent"}`}
      </span>
      <span className="app-status-label-short">
        {app.status === "building"
          ? "Building"
          : app.status === "failed"
          ? "Failed"
          : "Ready"}
      </span>
    </span>
  );

  return (
    <div className="application-view flex-1 flex flex-col min-h-0">
      <PageHeader
        onToggleSidebar={onToggleSidebar}
        icon={
          <AppIcon app={app} className="shrink-0" />
        }
        crumbs={["Applications", <span key="name" className="application-title">{app.name}</span>]}
        meta={statusBadge}
        actions={
          <>
            {narrow ? (
              /* Icons alone say nothing where nothing hovers: on a phone the
                 four are a menu with their names (interaction-review.md §3). */
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <button
                    className="btn-application-more inline-flex size-9 items-center justify-center rounded-lg text-gray-700 hover:bg-gray-100"
                    aria-label="More actions"
                  >
                    <IconDots size={18} />
                  </button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end" collisionPadding={8}>
                  <DropdownMenuItem className="menu-application-reload" onClick={() => setNonce((n) => n + 1)}>
                    <IconRefresh size={15} />
                    Reload the app
                  </DropdownMenuItem>
                  {activeSessionId && app.status === "ready" && (
                    <DropdownMenuItem className="menu-application-beside" onClick={openBeside}>
                      <IconLayoutSidebarRight size={15} />
                      Open beside the conversation
                    </DropdownMenuItem>
                  )}
                  <DropdownMenuItem asChild>
                    <a href={appTargetUrl(app.id, target)} target="_blank" rel="noreferrer">
                      <IconExternalLink size={15} />
                      Open in a new tab
                    </a>
                  </DropdownMenuItem>
                  <DropdownMenuItem className="menu-application-archive" onClick={archive}>
                    <IconArchive size={15} />
                    Archive this application
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            ) : (
              <>
            <button
              className="btn-application-reload inline-flex size-8 items-center justify-center rounded-lg text-gray-700 transition-colors hover:bg-gray-100 hover:text-gray-950"
              onClick={() => setNonce((n) => n + 1)}
              title="Reload the app"
              aria-label="Reload the app"
            >
              <IconRefresh size={16} />
            </button>
            {activeSessionId && app.status === "ready" && (
              <button
                className="btn-application-beside inline-flex size-8 items-center justify-center rounded-lg text-gray-700 transition-colors hover:bg-gray-100 hover:text-gray-950"
                onClick={openBeside}
                title="Open beside the conversation"
                aria-label="Open beside the conversation"
              >
                <IconLayoutSidebarRight size={16} />
              </button>
            )}
            <a
              className="btn-application-open-tab inline-flex size-8 items-center justify-center rounded-lg text-gray-700 transition-colors hover:bg-gray-100 hover:text-gray-950"
              href={appTargetUrl(app.id, target)}
              target="_blank"
              rel="noreferrer"
              title="Open in a new tab"
              aria-label="Open in a new tab"
            >
              <IconExternalLink size={16} />
            </a>
            <button
              className="btn-application-archive inline-flex size-8 items-center justify-center rounded-lg text-gray-700 transition-colors hover:bg-warn-bg hover:text-warn-foreground"
              onClick={archive}
              title="Archive this application"
              aria-label="Archive this application"
            >
              <IconArchive size={16} />
            </button>
              </>
            )}
            {app.backend && <BackendPanel backend={app.backend} />}
            <AppConnectorsPanel appId={app.id} />

            {conversations.length > 0 && (
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <button
                    className="btn-application-chats inline-flex h-8 items-center gap-1.5 rounded-lg px-2 text-gray-700 transition-colors hover:bg-gray-100 hover:text-gray-950"
                    title="Conversations this app has had with an agent"
                  >
                    <IconMessages size={16} />
                    <span className="font-mono text-[11px]">
                      {conversations.length}
                    </span>
                  </button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end" className="w-64">
                  <DropdownMenuLabel>App ↔ agent conversations</DropdownMenuLabel>
                  {conversations.slice(0, 12).map((c) => (
                    <DropdownMenuItem
                      key={c.id}
                      className="application-chat-item"
                      onClick={() => selectSession(c.id, c.agent_id ?? null)}
                    >
                      <span className="truncate">{c.name}</span>
                    </DropdownMenuItem>
                  ))}
                </DropdownMenuContent>
              </DropdownMenu>
            )}

            {app.bundled ? (
              <Popover
                open={forkOpen}
                onClose={() => setForkOpen(false)}
                label={`Fork ${app.name}`}
                panelClassName="w-[320px]"
                trigger={
                  <Button
                    variant="outline"
                    size="sm"
                    className="btn-application-fork"
                    onClick={toggleFork}
                    aria-expanded={forkOpen}
                    title={`Copy ${app.name} into an app of your own`}
                  >
                    <IconGitFork size={15} />
                    <span className="hidden sm:inline">Fork</span>
                  </Button>
                }
              >
                <p className="mb-2 text-[12.5px] leading-relaxed text-muted-foreground">
                  {app.name} ships with Octopus and changes when Octopus does. A
                  fork is a copy of your own that an agent can change.
                </p>
                {error && (
                  <div className="application-compose-error mb-2 rounded-lg border-[0.7px] border-destructive/40 bg-destructive/10 px-3 py-1.5 text-xs text-destructive">
                    {error}
                  </div>
                )}
                <label className="block text-xs font-medium text-foreground" htmlFor="fork-name">
                  Name
                </label>
                <input
                  id="fork-name"
                  className="application-fork-name mt-1 w-full rounded-lg border-[0.7px] border-gray-400 bg-card px-3 py-1.5 text-sm text-foreground outline-none transition-colors focus:border-primary/70 focus:ring-[3px] focus:ring-primary/10"
                  value={forkName}
                  onChange={(e) => setForkName(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      fork();
                    }
                  }}
                  autoFocus
                />
                <label className="mt-2 block text-xs font-medium text-foreground" htmlFor="fork-agent">
                  Changed by
                </label>
                <select
                  id="fork-agent"
                  className="application-fork-agent mt-1 w-full rounded-lg border-[0.7px] border-gray-400 bg-card px-2 py-1.5 text-sm text-foreground outline-none focus:border-primary/70"
                  value={forkAgent?.id ?? ""}
                  onChange={(e) => setForkAgentId(e.target.value)}
                >
                  {agents.map((a) => (
                    <option key={a.id} value={a.id}>
                      {a.name}
                    </option>
                  ))}
                </select>
                <div className="mt-3 flex justify-end">
                  <Button
                    className="btn-application-fork-submit"
                    size="sm"
                    onClick={fork}
                    disabled={busy || !forkName.trim() || !forkAgent}
                  >
                    <IconGitFork size={15} />
                    Fork
                  </Button>
                </div>
              </Popover>
            ) : (
              <Popover
                open={iterateOpen}
                onClose={() => setIterateOpen(false)}
                label={`Ask ${agent?.name ?? "the agent"} for a change`}
                panelClassName="w-[320px]"
                trigger={
                  <Button
                    variant="outline"
                    size="sm"
                    className="btn-application-iterate"
                    onClick={() => setIterateOpen((v) => !v)}
                    aria-expanded={iterateOpen}
                    title={`Ask ${agent?.name ?? "the agent"} for a change`}
                  >
                    <IconWand size={15} />
                    <span className="hidden sm:inline">Iterate</span>
                  </Button>
                }
              >
                {error && (
                  <div className="application-compose-error mb-2 rounded-lg border-[0.7px] border-destructive/40 bg-destructive/10 px-3 py-1.5 text-xs text-destructive">
                    {error}
                  </div>
                )}
                <textarea
                  className="application-request-input w-full min-h-[72px] max-h-40 resize-none rounded-xl border-[0.7px] border-gray-400 bg-card px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground outline-none transition-colors focus:border-primary/70 focus:ring-[3px] focus:ring-primary/10"
                  value={request}
                  onChange={(e) => setRequest(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey) {
                      e.preventDefault();
                      askForChanges();
                    }
                  }}
                  autoFocus
                  rows={3}
                  placeholder={`Ask ${agent?.name || "the agent"} for a change — "add a dark mode toggle"`}
                />
                <div className="mt-2 flex items-center justify-between gap-2">
                  {app.session_id ? (
                    <button
                      className="btn-application-open-session inline-flex items-center gap-1.5 rounded-lg px-1.5 py-1 text-[12.5px] text-gray-700 transition-colors hover:text-primary"
                      onClick={openBuildSession}
                      title={`Open the build session${agent ? ` with ${agent.name}` : ""}`}
                    >
                      <IconMessage size={14} />
                      Build session
                    </button>
                  ) : (
                    <span />
                  )}
                  <Button
                    className="btn-application-request"
                    size="sm"
                    onClick={askForChanges}
                    disabled={busy || !request.trim()}
                    title="Send the change request"
                    aria-label="Send the change request"
                  >
                    <IconArrowUp size={15} />
                    Send
                  </Button>
                </div>
              </Popover>
            )}
          </>
        }
      />

      <div className="application-frame-wrap flex-1 min-h-0 bg-background relative">
        {app.status === "ready" ? (
          <iframe
            key={src}
            ref={frameRef}
            className="application-frame w-full h-full border-0 bg-white"
            src={src}
            title={app.name}
            // `allow-same-origin` is deliberate: without it the app gets an
            // opaque origin and localStorage throws, which breaks most small
            // web apps. `allow-top-navigation` is withheld, so a buggy app
            // can't navigate the Octopus tab away (applications.md §3).
            sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-modals allow-downloads"
          />
        ) : app.status === "building" ? (
          <div className="application-building absolute inset-0 flex flex-col items-center justify-center gap-3 text-center px-6">
            <span className="inline-block size-6 rounded-full border-2 border-primary/30 border-t-primary animate-spin" />
            <p className="text-sm font-medium text-foreground">
              {agent ? `${agent.name} is building ${app.name}…` : "Building…"}
            </p>
            <p className="text-xs text-muted-foreground max-w-sm leading-relaxed">
              It'll appear here the moment the entry page lands. You can watch
              the work in the build session.
            </p>
            {app.session_id && (
              <Button
                variant="outline"
                size="sm"
                className="btn-application-watch"
                onClick={openBuildSession}
              >
                <IconMessage size={15} />
                Watch the build
              </Button>
            )}
          </div>
        ) : (
          <div className="application-failed absolute inset-0 flex flex-col items-center justify-center gap-3 text-center px-6">
            <IconAlertTriangle size={22} className="text-destructive" />
            <p className="text-sm font-medium text-foreground">
              {app.bundled
                ? `${app.name} is missing from this install`
                : "This build didn't produce a page yet"}
            </p>
            <p className="application-error text-xs text-muted-foreground max-w-md leading-relaxed">
              {app.error || `${app.entrypoint} is missing.`}
            </p>
            {app.bundled ? (
              <p className="text-xs text-muted-foreground">
                It ships with Octopus, so reinstalling or upgrading Octopus is
                what puts it back.
              </p>
            ) : (
              <p className="text-xs text-muted-foreground">
                Ask for a fix from <strong className="font-semibold">Iterate</strong>{" "}
                up top — it runs in the same session.
              </p>
            )}
          </div>
        )}
      </div>

    </div>
  );
}

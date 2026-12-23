import { useEffect } from "react";
import { IconMenu2 } from "@tabler/icons-react";
import { NotificationsPage } from "./components/NotificationsPage";
import { AccountPage } from "./components/AccountPage";
import { AllowPage } from "./components/AllowPage";
import { StandaloneFrame } from "./components/StandalonePage";
import { AgentFormPage } from "./components/AgentFormPage";
import { ApplicationFormPage } from "./components/ApplicationFormPage";
import { ApplicationView } from "./components/ApplicationView";
import { ConversationSplit } from "./components/AppPanel";
import { ArchivedSessionsDialog } from "./components/ArchivedSessionsDialog";
import { NoticeBar } from "./components/NoticeBar";
import { ChatView } from "./components/ChatView";
import { ChannelsPage } from "./components/ChannelsPage";
import { ConnectorsPage } from "./components/ConnectorsPage";
import { FileViewerDialog } from "./components/FileViewerDialog";
import { HarnessPage } from "./components/HarnessPage";
import { OctopusLogo } from "./components/OctopusLogo";
import { SchedulesPage } from "./components/SchedulesPage";
import { ServerBanner } from "./components/ServerBanner";
import { SidebarAccount } from "./components/SidebarAccount";
import { SidebarAgents } from "./components/SidebarAgents";
import { SidebarApplications } from "./components/SidebarApplications";
import { SidebarEdgeToggle } from "./components/SidebarEdgeToggle";
import { SidebarManage } from "./components/SidebarManage";
import { SignIn } from "./components/SignIn";
import { useViewportHeight } from "./hooks/useViewportHeight";
import { loadIdentity } from "./lib/loadIdentity";
import { appOfUrl, clearPageLink, pageLink, viewOf, viewOfUrl } from "./lib/pageLink";
import { registerServiceWorker, tidyNotifications } from "./lib/browserNotifications";
import { reportTimezone } from "./lib/reportTimezone";
import { openSessionFromApp } from "./lib/selectSession";
import { useWebSocket } from "./hooks/useWebSocket";
import { useSessionStore } from "./stores/sessionStore";

function App() {
  useViewportHeight();
  const token = useSessionStore((s) => s.token);
  const setToken = useSessionStore((s) => s.setToken);

  if (!token)
    return (
      <StandaloneFrame>
        <SignIn onSignedIn={setToken} />
      </StandaloneFrame>
    );

  // An outside app asking to be let in is a page of its own, behind the same
  // sign-in (channels.md §5).
  const asking = pageLink("allow");
  if (asking)
    return (
      <StandaloneFrame>
        <AllowPage requestId={asking} />
      </StandaloneFrame>
    );

  return <AuthenticatedApp />;
}

function AuthenticatedApp() {
  const { sendMessage, interrupt, approveTool, denyTool, answerQuestion } =
    useWebSocket();
  // Re-asked when the bearer changes, which includes claiming the install.
  const token = useSessionStore((s) => s.token);
  useEffect(() => {
    void loadIdentity();
    void reportTimezone();
  }, [token]);
  // A link an answer carried: the conversation it came from.
  useEffect(() => {
    const linked = pageLink("session");
    if (!linked) return;
    clearPageLink("session");
    void openSessionFromApp(linked);
  }, []);
  // A page a notification asked for: where a sign-in is renewed.
  useEffect(() => {
    const asked = pageLink("view");
    if (!asked) return;
    clearPageLink("view");
    const view = viewOf(asked);
    if (view) useSessionStore.getState().openManage(view);
  }, []);
  // An app whose notification was tapped (agent-notify.md §8).
  useEffect(() => {
    const app = pageLink("app");
    if (!app) return;
    clearPageLink("app");
    useSessionStore.getState().openApplication(app);
  }, []);
  // The service worker, which shows a notification when an Agent asks
  // (browser-notifications.md), and the conversation its notification opens
  // when this page is already running.
  useEffect(() => {
    if (!("serviceWorker" in navigator)) return;
    void registerServiceWorker();
    const opened = (e: MessageEvent) => {
      const data = e.data as { type?: string; session_id?: string } | null;
      if (data?.type === "octopus:open-session" && data.session_id) void openSessionFromApp(data.session_id);
      if (data?.type === "octopus:open-page") {
        const url = String((data as { url?: unknown }).url ?? "");
        const view = viewOfUrl(url);
        if (view) useSessionStore.getState().openManage(view);
        const app = appOfUrl(url);
        if (app) useSessionStore.getState().openApplication(app);
      }
    };
    navigator.serviceWorker.addEventListener("message", opened);
    return () => navigator.serviceWorker.removeEventListener("message", opened);
  }, []);
  // And whenever the tab comes back to the foreground. A phone that was asleep
  // during a server restart returns to a page whose token may have lapsed;
  // re-checking here turns that into a clean trip to sign-in (loadIdentity
  // drops a 401'd token) instead of a stuck, dataless main view.
  useEffect(() => {
    const recheck = () => {
      if (document.visibilityState !== "visible") return;
      void loadIdentity();
      void reportTimezone();
      const s = useSessionStore.getState();
      void tidyNotifications(s.pendingQuestions, s.activeSessionId);
    };
    document.addEventListener("visibilitychange", recheck);
    window.addEventListener("focus", recheck);
    return () => {
      document.removeEventListener("visibilitychange", recheck);
      window.removeEventListener("focus", recheck);
    };
  }, []);
  // And when a conversation is opened here: what was waiting about it on
  // this device's screen has been seen (agent-notify.md §5). A subscription,
  // not a selector: this component holds the WebSocket and the whole page, and
  // must not render again for every conversation opened.
  useEffect(
    () =>
      useSessionStore.subscribe((s, prev) => {
        if (!s.activeSessionId || s.activeSessionId === prev.activeSessionId) return;
        if (document.visibilityState !== "visible") return;
        void tidyNotifications(s.pendingQuestions, s.activeSessionId);
      }),
    []
  );
  const sidebarOpen = useSessionStore((s) => s.sidebarOpen);
  const setSidebarOpen = useSessionStore((s) => s.setSidebarOpen);
  const connected = useSessionStore((s) => s.connected);
  const setToken = useSessionStore((s) => s.setToken);
  const mainView = useSessionStore((s) => s.mainView);
  const sidebarCollapsed = useSessionStore((s) => s.sidebarCollapsed);
  const dialog = useSessionStore((s) => s.dialog);
  const openDialog = useSessionStore((s) => s.openDialog);

  const signOut = async () => {
    // Hand the bearer back before forgetting it — a token the server still
    // honours is one whoever finds it can use (multi-tenancy.md §3).
    //
    // Awaited, not fired and forgotten: `location.reload()` tears the document
    // down, and an in-flight request goes with it. Sign-out would then revoke
    // the token or not depending on which won, which is not a property a
    // credential may have. `keepalive` covers the case where the browser
    // unloads us anyway. Failure is survivable — the install's own token has
    // nothing to revoke, and an unreachable server must not trap anybody on a
    // signed-in screen — so we sign out locally either way.
    const bearer = useSessionStore.getState().token;
    if (bearer) {
      try {
        await fetch(`${window.location.origin}/api/auth/logout`, {
          method: "POST",
          headers: { Authorization: `Bearer ${bearer}` },
          keepalive: true,
        });
      } catch {
        // Signed out here regardless; see above.
      }
    }
    setToken("");
    window.location.reload();
  };
  const toggleSidebar = () => setSidebarOpen(!sidebarOpen);

  return (
    <div className={`app-layout ${sidebarCollapsed ? "sidebar-collapsed" : ""}`}>
      <aside
        className={`sidebar ${sidebarOpen ? "open" : ""} ${
          sidebarCollapsed ? "collapsed" : ""
        }`}
        aria-label="Sidebar"
      >
        {/* Brand lockup. The mark is untouched — same artwork, same 22px, same
         * brand navy it has always been; only the wordmark beside it follows
         * the console design. */}
        <div className="sidebar-brand flex h-12 shrink-0 items-center gap-2.5 px-[18px]">
          <OctopusLogo size={22} className="shrink-0" />
          <span className="brand-name truncate text-[17px] font-bold text-gray-950">
            Octopus
          </span>
          <button
            type="button"
            className="ml-auto inline-flex size-8 items-center justify-center rounded-lg text-gray-700 transition-colors hover:bg-gray-100 md:hidden"
            onClick={() => setSidebarOpen(false)}
            aria-label="Close sidebar"
          >
            <IconMenu2 size={18} />
          </button>
        </div>

        {/* Workspace (what you made) above, system (what runs it) below. */}
        <nav className="sidebar-nav flex min-h-0 flex-1 flex-col overflow-y-auto px-3 pb-3">
          <SidebarAgents />
          <SidebarApplications />
          <SidebarManage />
        </nav>

        <div className="sidebar-account-bar shrink-0 border-t border-gray-300 px-3 py-2.5">
          <SidebarAccount
            onSignOut={signOut}
            onOpenArchivedSessions={() => openDialog("archived")}
          />
        </div>
      </aside>

      <SidebarEdgeToggle />

      {/* ChatView stays mounted behind every other view — it owns the composer
       * draft, the scroll position and pending attachments, and unmounting it
       * on a trip to Schedules would throw all of that away. */}
      <div className="main-area">
        <ServerBanner />
        <div
          className={`main-pane flex min-h-0 flex-1 flex-col ${
            mainView === "chat" ? "" : "hidden"
          }`}
        >
          {/* The conversation, and the app this session has open beside it
           * (apps-in-the-conversation.md §5). */}
          <ConversationSplit>
            <ChatView
              sendMessage={sendMessage}
              interrupt={interrupt}
              approveTool={approveTool}
              denyTool={denyTool}
              answerQuestion={answerQuestion}
              connected={connected}
              onToggleSidebar={toggleSidebar}
              onOpenSchedules={() =>
                useSessionStore.getState().openManage("schedules")
              }
            />
          </ConversationSplit>
        </div>
        {mainView === "application" && (
          <ApplicationView onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "application-create" && (
          <ApplicationFormPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "agent-form" && (
          <AgentFormPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "schedules" && (
          <SchedulesPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "connectors" && (
          <ConnectorsPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "channels" && (
          <ChannelsPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "harness" && (
          <HarnessPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "account" && (
          <AccountPage onToggleSidebar={toggleSidebar} />
        )}
        {mainView === "notifications" && (
          <NotificationsPage onToggleSidebar={toggleSidebar} />
        )}
      </div>

      {sidebarOpen && (
        <div className="sidebar-overlay" onClick={() => setSidebarOpen(false)} />
      )}

      <NoticeBar />
      <ArchivedSessionsDialog
        open={dialog === "archived"}
        onOpenChange={(open) => openDialog(open ? "archived" : null)}
      />
      <FileViewerDialog />
    </div>
  );
}

export default App;

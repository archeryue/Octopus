import { useCallback, useEffect } from "react";
import { IconDots, IconPlus } from "@tabler/icons-react";
import {
  fetchApplications,
  reorderApplicationPins,
  setApplicationPinned,
} from "../api/applications";
import { sidebarApplications, withPinOrder } from "../lib/sidebarPins";
import { useSessionStore, type Application } from "../stores/sessionStore";
import { usePanelStore } from "../stores/panelStore";
import { SidebarSectionHeader } from "./SidebarSectionHeader";
import { SortablePin, SortablePins, type DragHandle } from "./SortablePins";
import { AppIcon } from "./AppIcon";
import { appTargetUrl } from "../api/applications";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "./ui/dropdown-menu";

/** The APPLICATIONS section — agent-built web apps, one row each.
 *
 * Rows are quieter than agent rows (no fold, no badge): an icon tile and a
 * name. Selecting one takes over the main pane with the app itself, so the
 * selected state matches the session rows above — tinted pill, accent border.
 * The list is seeded once here and kept live by the `application_*` WS events.
 *
 * Only *pinned* applications are listed, in the user's order (sidebar-pins.md);
 * the Applications page's All tab (the "+", then All) has the rest. An
 * unpinned app joins the list, dimmed, while it's open, building, or has
 * failed a build nobody has looked at yet. A sidebar row is a shortcut, so
 * what you remove from here is the shortcut; archiving is on that page.
 */
export function SidebarApplications() {
  const token = useSessionStore((s) => s.token);
  const applications = useSessionStore((s) => s.applications);
  const setApplications = useSessionStore((s) => s.setApplications);
  const activeApplicationId = useSessionStore((s) => s.activeApplicationId);
  const mainView = useSessionStore((s) => s.mainView);
  const openApplication = useSessionStore((s) => s.openApplication);
  const openApplicationCreate = useSessionStore((s) => s.openApplicationCreate);
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const unseenFailedApplications = useSessionStore(
    (s) => s.unseenFailedApplications
  );

  const load = useCallback(async () => {
    try {
      setApplications(await fetchApplications(token));
    } catch {
      // The sidebar isn't the place to shout about a failed poll.
    }
  }, [token, setApplications]);

  useEffect(() => {
    if (token) load();
  }, [token, load]);

  // Optimistic, then the server's list (the reply is every live app); a
  // failure reloads rather than leaving an order nobody saved.
  const reorder = async (orderedIds: string[]) => {
    setApplications(
      withPinOrder(useSessionStore.getState().applications, orderedIds)
    );
    try {
      setApplications(await reorderApplicationPins(token, orderedIds));
    } catch {
      load();
    }
  };

  const setPinned = async (app: Application, pinned: boolean) => {
    try {
      useSessionStore
        .getState()
        .upsertApplication(await setApplicationPinned(token, app.id, pinned));
    } catch {
      load();
    }
  };

  // Beside the conversation you are in (apps-in-the-conversation.md §5.2),
  // which is where the click takes you.
  const openBeside = (app: Application) => {
    if (!activeSessionId) return;
    usePanelStore.getState().open(activeSessionId, { app: app.id, target: "", title: app.name });
    useSessionStore.getState().showChat();
  };

  const { pinned, present } = sidebarApplications(applications, {
    mainView,
    activeApplicationId,
    unseenFailedApplications,
  });

  const renderApp = (app: Application, handle: DragHandle) => {
    const isActive =
      mainView === "application" && app.id === activeApplicationId;
    const isPinned = app.pinned !== false;
    // Right padding 7px: with the row's 1px border (there whether or not it
    // shows, so selecting a row moves nothing) that puts its dots under the
    // section's +, where an Agent row's sit.
    return (
      <div
        {...handle}
        className={`application-item group/app flex cursor-pointer items-center gap-2.5 rounded-lg py-[7px] pl-2.5 pr-[7px] transition-colors ${
          isActive
            ? "active bg-primary-50 border border-primary-100 shadow-[0_1px_2px_rgba(37,99,184,0.06)]"
            : "border border-transparent hover:bg-gray-100"
        }${isPinned ? "" : " unpinned"}`}
        onClick={() => openApplication(app.id)}
        title={app.description ? `${app.name} — ${app.description}` : app.name}
      >
        <AppIcon app={app} className="application-icon shrink-0" />
        <span
          className={`application-name truncate text-[13.5px] ${
            isActive ? "font-semibold text-gray-950" : "font-medium text-gray-800"
          }`}
        >
          {app.name}
        </span>
        {app.status !== "ready" && (
          <span
            className={`app-status-dot app-status-${app.status} ml-auto inline-block size-[7px] shrink-0 rounded-full ${
              app.status === "building" ? "bg-primary animate-pulse" : "bg-warn"
            }`}
            aria-label={app.status}
          />
        )}
        {/* One menu for what is usually done with an app, as each Agent row
            has (skills.md §7): where the hover "beside" and pin icons were,
            unseen on a phone and easy to hit by accident. */}
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button
              type="button"
              className={`btn-application-menu inline-flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-md text-gray-700 opacity-0 transition hover:bg-gray-200 hover:text-gray-900 group-hover/app:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100 ${
                app.status === "ready" ? "ml-auto" : ""
              }`}
              onClick={(e) => e.stopPropagation()}
              title={`${app.name}: side panel, new tab, pin`}
              aria-label={`${app.name} menu`}
            >
              <IconDots size={14} />
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="application-menu" onClick={(e) => e.stopPropagation()}>
            {activeSessionId && app.status === "ready" && (
              <DropdownMenuItem className="menu-application-beside" onSelect={() => openBeside(app)}>
                Open in side panel
              </DropdownMenuItem>
            )}
            {app.status === "ready" && (
              <DropdownMenuItem asChild className="menu-application-tab">
                <a href={appTargetUrl(app.id, "")} target="_blank" rel="noreferrer">
                  Open in a new tab
                </a>
              </DropdownMenuItem>
            )}
            <DropdownMenuItem
              className={isPinned ? "menu-application-unpin" : "menu-application-pin"}
              onSelect={() => setPinned(app, !isPinned)}
            >
              {isPinned ? "Unpin" : "Pin"}
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    );
  };

  return (
    <div className="application-section shrink-0">
      <SidebarSectionHeader
        label="Applications"
        className="application-header"
        action={{
          icon: <IconPlus size={14} />,
          onClick: openApplicationCreate,
          title: "New application",
          label: "New application",
          className: "btn-application-add",
        }}
      />

      <div className="application-items flex flex-col gap-0.5">
        <SortablePins
          ids={pinned.map((a) => a.id)}
          nameOf={(id) => applications.find((a) => a.id === id)?.name ?? id}
          onReorder={reorder}
        >
          {pinned.map((app) => (
            <SortablePin key={app.id} id={app.id}>
              {(handle) => renderApp(app, handle)}
            </SortablePin>
          ))}
        </SortablePins>
        {present.map((app) => (
          <div key={app.id}>{renderApp(app, {})}</div>
        ))}
        {applications.length === 0 && (
          <button
            type="button"
            className="application-empty px-2.5 py-1.5 text-left text-[12.5px] text-gray-700 transition-colors hover:text-gray-900"
            onClick={openApplicationCreate}
          >
            No applications yet — build one.
          </button>
        )}
      </div>
    </div>
  );
}

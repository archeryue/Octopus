import { IconArchive, IconBell, IconLogout, IconUser } from "@tabler/icons-react";
import { useSessionStore } from "../stores/sessionStore";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "./ui/dropdown-menu";

/** The account block pinned under the sidebar's hairline.
 *
 * The design gives it an identity row — initial tile, display name, handle in
 * mono — rather than a settings gear, and it stays the single home for
 * app-level actions: there are no gear icons anywhere else in the sidebar.
 *
 * The handle is a **label** (from `/api/auth/identity`, via the store), never
 * the token. It
 * used to be the token, on the reasoning that in single-user mode the token is
 * the identity — but the account row is on screen permanently, so that put the
 * credential in every screenshot, screen share and over-the-shoulder glance.
 * It is shown, behind Show, and copied on the Account page. Since accounts (multi-tenancy.md §3) the label is the account's
 * own username, which is the same field doing the same job on a site with
 * several people on it.
 */
export function SidebarAccount({
  onSignOut,
  onOpenArchivedSessions,
}: {
  onSignOut: () => void;
  onOpenArchivedSessions: () => void;
}) {
  const openManage = useSessionStore((s) => s.openManage);

  const token = useSessionStore((s) => s.token);
  // Fetched once by `App` and held in the store: the sidebar's Manage group
  // needs the same answer, and two components asking the same route twice is
  // two answers that can disagree.
  const label = useSessionStore((s) => s.identity?.label) ?? "";

  const handle = token ? label || "signed in" : "not signed in";
  const initial = ((token && label[0]) || "O").toUpperCase();

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          className="btn-account flex w-full items-center gap-2.5 rounded-lg px-1.5 py-1 text-left transition-colors hover:bg-gray-100"
          aria-label="Account menu"
        >
          <span className="inline-flex size-7 shrink-0 items-center justify-center rounded-lg bg-primary-100 text-[12px] font-bold text-primary">
            {initial}
          </span>
          <span className="account-text min-w-0 flex-1">
            <span className="block truncate text-[13px] font-semibold leading-tight text-gray-900">
              Octopus
            </span>
            <span className="account-handle mt-0.5 block truncate font-mono text-[10px] leading-tight text-gray-700">
              {handle}
            </span>
          </span>
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" side="top" className="w-56">
        <DropdownMenuItem
          className="menu-account"
          onClick={() => openManage("account")}
        >
          <IconUser size={15} />
          Account
        </DropdownMenuItem>
        <DropdownMenuItem className="menu-notifications" onClick={() => openManage("notifications")}>
          <IconBell size={15} />
          Notifications
        </DropdownMenuItem>
        <DropdownMenuItem className="menu-archived-sessions" onClick={onOpenArchivedSessions}>
          <IconArchive size={15} />
          Archived sessions
        </DropdownMenuItem>
        <DropdownMenuSeparator />
        <DropdownMenuItem className="menu-sign-out" onClick={onSignOut}>
          <IconLogout size={15} />
          Sign out
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

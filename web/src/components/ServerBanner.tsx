import { useEffect } from "react";
import { IconAlertTriangle, IconRefresh } from "@tabler/icons-react";
import { useSessionStore } from "../stores/sessionStore";

/**
 * A strip across the top that says where the install stands, when that is
 * anything but normal (deploy-pipeline.md §6, §7.2, §7.3):
 *
 * - **passive** — this is a read-only copy (the bak mirror, or the pre-release
 *   check): which release, how old the data is, and that nothing runs here;
 * - **draining** — a release is waiting for the work in flight to finish, so a
 *   new message is refused for a minute;
 * - **updated** — the server is a newer release than the one this page was
 *   loaded from. Every socket connection is told the release, so a tab left
 *   open across a deploy learns it on reconnecting, and is asked to reload
 *   rather than run old code against a server that has moved on.
 *
 * Asks `/health` once on mount, so the sign-in screen (no socket yet) shows it
 * too; the socket's `server_state` frame keeps it current afterwards.
 */
export function ServerBanner() {
  const state = useSessionStore((s) => s.serverState);
  const loadedRelease = useSessionStore((s) => s.loadedRelease);
  const setServerState = useSessionStore((s) => s.setServerState);

  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const res = await fetch(`${window.location.origin}/health`);
        const body = (await res.json()) as Record<string, unknown>;
        if (!alive) return;
        setServerState({
          passive: body.passive === true,
          draining: body.draining === true,
          release: typeof body.release === "string" ? body.release : "",
          data_as_of:
            typeof body.data_as_of === "string" ? body.data_as_of : null,
        });
      } catch {
        // A server that does not answer has nothing to say here; the
        // connection indicator already tells that story.
      }
    })();
    return () => {
      alive = false;
    };
  }, [setServerState]);

  if (!state) return null;

  if (state.passive) {
    const asOf = state.data_as_of
      ? new Date(state.data_as_of).toLocaleString()
      : "an unknown time";
    return (
      <div
        role="status"
        className="flex shrink-0 items-center gap-2 border-b border-sky-200 bg-sky-50 px-4 py-2 text-[13px] text-sky-900"
      >
        <IconAlertTriangle size={16} className="shrink-0" aria-hidden />
        <span>
          Read-only copy of release <strong>{state.release}</strong>, with data
          as of {asOf}. Nothing runs here, and changes are not kept.
        </span>
      </div>
    );
  }

  if (state.draining) {
    return (
      <div
        role="status"
        className="flex shrink-0 items-center gap-2 border-b border-amber-200 bg-amber-50 px-4 py-2 text-[13px] text-amber-900"
      >
        <IconRefresh size={16} className="shrink-0" aria-hidden />
        <span>
          Octopus is updating. Work already running will finish; new messages
          are paused for a minute.
        </span>
      </div>
    );
  }

  if (state.release && loadedRelease && state.release !== loadedRelease) {
    return (
      <div
        role="status"
        className="server-updated flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1.5 border-b border-sky-200 bg-sky-50 px-4 py-2 text-[13px] text-sky-900"
      >
        <IconRefresh size={16} className="shrink-0" aria-hidden />
        <span className="min-w-0 flex-1">
          Octopus has been updated. Reload to use the new version.
        </span>
        <button
          type="button"
          className="btn-reload rounded-md bg-sky-700 px-3 py-1 text-[13px] font-medium text-white hover:bg-sky-800"
          onClick={() => window.location.reload()}
        >
          Reload
        </button>
      </div>
    );
  }

  return null;
}

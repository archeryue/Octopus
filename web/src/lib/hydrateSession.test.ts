import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { handleWsMessage } from "../hooks/useWebSocket";
import { useSessionStore, type SessionInfo } from "../stores/sessionStore";
import { hydrateSession } from "./hydrateSession";

function row(id: string, archived = false): SessionInfo {
  return {
    id,
    name: `session ${id}`,
    working_dir: "/tmp",
    status: "idle",
    created_at: "2026-12-10T00:00:00Z",
    message_count: 1,
    claude_session_id: null,
    credential_id: null,
    agent_id: "vera",
    origin: "delegation",
    parent_session_id: "p",
    delegation_request: "r",
    backend: "claude-code",
    can_fork: true,
    can_steer: false,
    fork_is_full_copy: false,
    archived,
  } as SessionInfo;
}

const archive = (id: string) =>
  handleWsMessage({
    type: "session_archived",
    old_session_id: id,
    new_session_id: null,
    name: "x",
  });

const live = () => useSessionStore.getState().sessions.map((s) => s.id);
const archived = () => useSessionStore.getState().archivedSessions.map((s) => s.id);

let answer: (r: SessionInfo) => void;

beforeEach(() => {
  useSessionStore.setState({
    token: "tok",
    sessions: [],
    archivedSessions: [],
    activeSessionId: null,
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(
      () =>
        new Promise((resolve) => {
          answer = (r) => resolve(new Response(JSON.stringify(r), { status: 200 }));
        })
    )
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("a session put away because it finished", () => {
  it("stays on screen, read-only, for somebody reading it", () => {
    useSessionStore.setState({ sessions: [row("a1")], activeSessionId: "a1" });
    archive("a1");
    expect(useSessionStore.getState().activeSessionId).toBe("a1");
    expect(live()).toEqual([]);
    expect(useSessionStore.getState().archivedSessions[0].archived).toBe(true);
  });

  it("is not brought back by an answer that was already on its way", async () => {
    const asked = hydrateSession("a2");
    archive("a2");
    answer(row("a2"));
    await asked;
    expect(live()).toEqual([]);
    expect(archived()).toEqual(["a2"]);
  });

  it("is listed as archived when that is how it is found", async () => {
    const asked = hydrateSession("a3");
    answer(row("a3", true));
    await asked;
    expect(live()).toEqual([]);
    expect(archived()).toEqual(["a3"]);
    await hydrateSession("a3");
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("comes back to the list when a follow-up reaches it", async () => {
    useSessionStore.setState({ sessions: [row("a4")] });
    archive("a4");
    handleWsMessage({ type: "session_unarchived", session_id: "a4", name: "x" });
    expect(live()).toEqual(["a4"]);
    expect(archived()).toEqual([]);
    expect(useSessionStore.getState().sessions[0].archived).toBe(false);
  });

  it("comes back even to a tab that never had it", async () => {
    handleWsMessage({ type: "session_unarchived", session_id: "a5", name: "x" });
    answer(row("a5"));
    await vi.waitFor(() => expect(live()).toEqual(["a5"]));
  });
});

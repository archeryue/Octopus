import { beforeEach, describe, expect, it, vi } from "vitest";

import { handleWsMessage, shouldApplyWsEvent } from "./useWebSocket";
import { useSessionStore } from "../stores/sessionStore";

/** Snapshot-baseline dedup primitive.
 *
 * The full handler is hard to unit-test cleanly because it touches the
 * zustand store + WebSocket lifecycle, but the guard inside it — "is
 * this event's seq already covered by the snapshot we just loaded?" —
 * is the whole bug-fix and is a tiny pure function. Testing it
 * directly is the strongest signal that the dedup works for the race
 * window the seq mechanism is designed to cover.
 */
describe("shouldApplyWsEvent", () => {
  it("applies events without seq (ephemeral status/queue updates)", () => {
    expect(shouldApplyWsEvent(undefined, 5)).toBe(true);
    expect(shouldApplyWsEvent(null, 5)).toBe(true);
  });

  it("applies events when no baseline is set yet (fresh session)", () => {
    expect(shouldApplyWsEvent(0, undefined)).toBe(true);
    expect(shouldApplyWsEvent(7, undefined)).toBe(true);
  });

  it("applies events with seq strictly greater than baseline", () => {
    expect(shouldApplyWsEvent(6, 5)).toBe(true);
    expect(shouldApplyWsEvent(100, 99)).toBe(true);
  });

  it("drops events with seq <= baseline (already in snapshot)", () => {
    expect(shouldApplyWsEvent(5, 5)).toBe(false);
    expect(shouldApplyWsEvent(0, 5)).toBe(false);
    expect(shouldApplyWsEvent(99, 100)).toBe(false);
  });

  it("treats baseline=0 distinctly from baseline=undefined", () => {
    // baseline=0 means "seq 0 is in the snapshot, but seq 1+ are not"
    expect(shouldApplyWsEvent(0, 0)).toBe(false);
    expect(shouldApplyWsEvent(1, 0)).toBe(true);
  });
});

/** Token rotation over the socket (token-rotation.md §3).
 *
 * The rotation itself is one server-side operation; what the client owes the
 * user is to carry on when it's handed a new token, and to ask for one when
 * it isn't.
 */
describe("auth_token_rotated", () => {
  beforeEach(() => {
    useSessionStore.getState().setToken("old-token-1234");
  });

  it("takes the new token so an open tab keeps working", () => {
    handleWsMessage({ type: "auth_token_rotated", token: "a-stronger-token" });
    expect(useSessionStore.getState().token).toBe("a-stronger-token");
    expect(localStorage.getItem("octopus_token")).toBe("a-stronger-token");
  });

  it("signs this client out when the rotation revoked the others", () => {
    // No token in the event means the old one leaked: everyone else proves
    // they have the new one.
    handleWsMessage({ type: "auth_token_rotated", token: null });
    expect(useSessionStore.getState().token).toBe("");
  });
});

/** An agent setting a schedule for itself (schedule-tool.md §6).
 *
 * The server says only that the list moved; the client refetches. Without
 * this, a schedule an agent creates mid-conversation is invisible until the
 * user reloads — which looks exactly like the tool having failed.
 */
describe("schedules_changed", () => {
  beforeEach(() => {
    useSessionStore.getState().setToken("tok");
    useSessionStore.getState().setSchedules([]);
  });

  it("refetches the schedule list into the store", async () => {
    const row = {
      id: "s1",
      agent_id: "a1",
      name: "Morning build check",
      prompt: "check the build",
      cron: "0 9 * * 1-5",
      interval_seconds: null,
      timezone: "America/Los_Angeles",
      recurrence_label: "Weekdays at 09:00",
      enabled: true,
      created_at: "2026-09-21T00:00:00Z",
    };
    const fetchMock = vi.fn(async (url: string) => {
      expect(url).toContain("/api/schedules");
      return { ok: true, json: async () => [row] };
    });
    vi.stubGlobal("fetch", fetchMock);

    handleWsMessage({ type: "schedules_changed" });
    await vi.waitFor(() =>
      expect(useSessionStore.getState().schedules).toHaveLength(1)
    );
    expect(useSessionStore.getState().schedules[0].name).toBe(
      "Morning build check"
    );
    expect(fetchMock).toHaveBeenCalledOnce();
    vi.unstubAllGlobals();
  });

  it("leaves the list alone when signed out", async () => {
    useSessionStore.getState().setToken("");
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    handleWsMessage({ type: "schedules_changed" });
    await Promise.resolve();
    expect(fetchMock).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });
});

/** Agent and application rows over the socket (sidebar-pins.md §5, §7).
 *
 * A pin made in one tab has to show in every other; an unpinned app whose
 * build fails where nobody can see it has to earn a place in the sidebar.
 */
describe("agent and application events", () => {
  const agentRow = (o: Record<string, unknown> = {}) => ({
    id: "ag2",
    name: "Vera",
    pinned: true,
    pin_order: 2,
    ...o,
  });
  const appRow = (o: Record<string, unknown> = {}) => ({
    id: "a1",
    name: "Tracker",
    status: "building",
    pinned: false,
    ...o,
  });

  beforeEach(() => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 404 }))
    );
    useSessionStore.setState({
      agents: [],
      applications: [],
      unseenFailedApplications: [],
      mainView: "chat",
      activeApplicationId: null,
    });
  });

  it("agent_created / agent_updated upsert the row", () => {
    handleWsMessage({ type: "agent_created", agent_id: "ag2", agent: agentRow() });
    handleWsMessage({
      type: "agent_updated",
      agent_id: "ag2",
      agent: agentRow({ pinned: false }),
    });
    const agents = useSessionStore.getState().agents;
    expect(agents).toHaveLength(1);
    expect(agents[0].pinned).toBe(false);
  });

  it("agent_archived / agent_deleted remove it", () => {
    handleWsMessage({ type: "agent_created", agent_id: "ag2", agent: agentRow() });
    handleWsMessage({ type: "agent_archived", agent_id: "ag2", agent: agentRow() });
    expect(useSessionStore.getState().agents).toEqual([]);
    handleWsMessage({ type: "agent_created", agent_id: "ag2", agent: agentRow() });
    handleWsMessage({ type: "agent_deleted", agent_id: "ag2", agent: agentRow() });
    expect(useSessionStore.getState().agents).toEqual([]);
  });

  it("application_archived removes the row", () => {
    handleWsMessage({ type: "application_created", application: appRow() });
    handleWsMessage({
      type: "application_archived",
      application_id: "a1",
      application: appRow({ archived: true }),
    });
    expect(useSessionStore.getState().applications).toEqual([]);
  });

  it("a build failing out of sight is remembered until opened", () => {
    handleWsMessage({ type: "application_created", application: appRow() });
    handleWsMessage({
      type: "application_updated",
      application: appRow({ status: "failed" }),
    });
    expect(useSessionStore.getState().unseenFailedApplications).toEqual(["a1"]);
    // Still failed on the next event: noted once, not twice.
    handleWsMessage({
      type: "application_updated",
      application: appRow({ status: "failed", name: "Renamed" }),
    });
    expect(useSessionStore.getState().unseenFailedApplications).toEqual(["a1"]);

    useSessionStore.getState().openApplication("a1");
    expect(useSessionStore.getState().unseenFailedApplications).toEqual([]);
  });

  it("a failure you're watching isn't 'unseen'", () => {
    handleWsMessage({ type: "application_created", application: appRow() });
    useSessionStore.setState({ mainView: "application", activeApplicationId: "a1" });
    handleWsMessage({
      type: "application_updated",
      application: appRow({ status: "failed" }),
    });
    expect(useSessionStore.getState().unseenFailedApplications).toEqual([]);
  });
});

describe("server_state", () => {
  it("records where the install stands, defaulting anything malformed", () => {
    handleWsMessage({
      type: "server_state",
      passive: true,
      draining: "yes",
      release: 7,
      data_as_of: "2026-11-27T10:00:00+00:00",
    });
    expect(useSessionStore.getState().serverState).toEqual({
      passive: true,
      draining: false,
      release: "",
      data_as_of: "2026-11-27T10:00:00+00:00",
    });
  });
});

/** A credential's state changed on the server — flagged by a rejected turn,
 * or unflagged by one that worked (harness-errors.md §4). Either way the
 * Harness page's copy is stale, so the list is fetched again. */
describe("credential state", () => {
  const fresh = [{ id: "c1", label: "Codex", backend: "codex", needs_reconnect: false }];

  function stubCredentials() {
    const fetchMock = vi.fn(async (url: string) => {
      expect(String(url)).toBe(`${window.location.origin}/api/credentials`);
      return { ok: true, json: async () => fresh };
    });
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  }

  beforeEach(() => {
    useSessionStore.setState({
      token: "t",
      credentials: [{ ...fresh[0], needs_reconnect: true }] as never,
    });
  });

  it("refetches when a credential starts working again", async () => {
    const fetchMock = stubCredentials();
    handleWsMessage({ type: "credential_updated", credential_id: "c1" });
    await vi.waitFor(() =>
      expect(useSessionStore.getState().credentials[0].needs_reconnect).toBe(false)
    );
    expect(fetchMock).toHaveBeenCalledOnce();
    vi.unstubAllGlobals();
  });

  it("refetches when a turn finds a credential expired", async () => {
    const fetchMock = stubCredentials();
    handleWsMessage({
      type: "error",
      session_id: "s-none",
      code: "auth_expired",
      message: "Codex sign-in expired",
    });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    vi.unstubAllGlobals();
  });
});

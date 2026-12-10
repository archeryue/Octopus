import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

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

describe("live cards (app-tools-and-cards.md §7)", () => {
  const card = (version: number, title: string) => ({
    id: "c_1",
    app: "a1",
    session_id: "s1",
    tool: "pull",
    state: "ready",
    version,
    card: { layout: "progress", title },
    shape: { layout: "progress", rows: 1, fields: 0, actions: false },
    updated_at: "2026-12-05T00:00:00Z",
  });

  beforeEach(() => useSessionStore.setState({ cards: {}, artifacts: {} }));

  it("app_card_updated keeps the newest version of each card", () => {
    handleWsMessage({ type: "app_card_updated", session_id: "s1", card: card(2, "Pulling") });
    handleWsMessage({ type: "app_card_updated", session_id: "s1", card: card(1, "Starting") });
    expect(useSessionStore.getState().cards.c_1).toMatchObject({ version: 2, card: { title: "Pulling" } });
    handleWsMessage({ type: "app_card_updated", session_id: "s1", card: card(3, "Done") });
    expect(useSessionStore.getState().cards.c_1.version).toBe(3);
    // A frame without a card is ignored, not stored as one.
    handleWsMessage({ type: "app_card_updated", session_id: "s1" });
    expect(Object.keys(useSessionStore.getState().cards)).toEqual(["c_1"]);
  });

  it("a snapshot never takes a card back to an older version", () => {
    handleWsMessage({ type: "app_card_updated", session_id: "s1", card: card(3, "Done") });
    useSessionStore.getState().setCards([card(2, "Pulling") as never]);
    expect(useSessionStore.getState().cards.c_1.version).toBe(3);
  });

  it("artifact_saved is what the artifact's file says now", () => {
    const a = { id: "x1", exists: true, modified_at: "2026-12-05T11:00:00Z", updated_at: "2026-12-05T10:00:00Z" };
    handleWsMessage({ type: "artifact_saved", session_id: "s1", artifact: a });
    expect(useSessionStore.getState().artifacts.x1).toEqual(a);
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

describe("session_renamed (ledger-and-agentboard.md §3.1)", () => {
  const row = (id: string, name: string) =>
    ({ id, name, agent_id: "ag1", status: "idle" }) as never;

  it("renames the session in every open tab", () => {
    useSessionStore.setState({ sessions: [row("s1", "Old"), row("s2", "Other")] });
    handleWsMessage({ type: "session_renamed", session_id: "s1", name: "Release notes" });
    expect(useSessionStore.getState().sessions.map((s) => s.name)).toEqual([
      "Release notes",
      "Other",
    ]);
  });

  it("leaves the list as it is for a session this tab does not have", () => {
    const before = [row("s1", "Old")];
    useSessionStore.setState({ sessions: before });
    handleWsMessage({ type: "session_renamed", session_id: "nope", name: "X" });
    expect(useSessionStore.getState().sessions).toBe(before);
  });
});

describe("session_credential_changed (harness-errors.md §4.1)", () => {
  const row = (id: string, credential_id: string | null) =>
    ({ id, name: id, agent_id: "ag1", status: "idle", credential_id }) as never;

  it("names the credential the session kept when its agent changed backend", () => {
    useSessionStore.setState({ sessions: [row("s1", null), row("s2", null)] });
    handleWsMessage({ type: "session_credential_changed", session_id: "s1", credential_id: "cx" });
    expect(useSessionStore.getState().sessions.map((s) => s.credential_id)).toEqual([
      "cx",
      null,
    ]);
  });

  it("leaves the list as it is when nothing changes", () => {
    const before = [row("s1", "cx")];
    useSessionStore.setState({ sessions: before });
    handleWsMessage({ type: "session_credential_changed", session_id: "s1", credential_id: "cx" });
    handleWsMessage({ type: "session_credential_changed", session_id: "nope", credential_id: "cx" });
    expect(useSessionStore.getState().sessions).toBe(before);
  });
});

describe("question_withdrawn", () => {
  beforeEach(() => {
    useSessionStore.setState({ messages: {}, pendingQuestions: {} });
  });

  it("takes the form away and says why, next to the question", () => {
    handleWsMessage({
      type: "question_request",
      session_id: "s1",
      question_id: "q1",
      questions: [{ question: "Switch octopus?", options: [{ label: "Confirm" }] }],
    });
    expect(useSessionStore.getState().pendingQuestions.s1).toHaveLength(1);

    handleWsMessage({
      type: "question_withdrawn",
      session_id: "s1",
      question_id: "q1",
      reason: "the turn that asked for it ended before it was answered",
    });

    const state = useSessionStore.getState();
    // No Confirm left to press: a stale one would have run the action.
    expect(state.pendingQuestions.s1 ?? []).toEqual([]);
    const last = state.messages.s1.at(-1);
    expect(last).toMatchObject({
      role: "system",
      type: "question_withdrawn",
      tool_use_id: "q1",
      content: "the turn that asked for it ended before it was answered",
    });
  });

  it("leaves another question's form alone", () => {
    for (const qid of ["q1", "q2"]) {
      handleWsMessage({
        type: "question_request",
        session_id: "s1",
        question_id: qid,
        questions: [{ question: qid, options: [] }],
      });
    }
    handleWsMessage({ type: "question_withdrawn", session_id: "s1", question_id: "q1", reason: "x" });
    expect(useSessionStore.getState().pendingQuestions.s1.map((q) => q.question_id)).toEqual(["q2"]);
  });
});

describe("channels_changed and session_created", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("reads the Channels again", async () => {
    useSessionStore.setState({ token: "tok", channels: [], channelKinds: [] });
    const row = { id: "c1", name: "Personal", agents: [], connections: [], created_at: "" };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ channels: [row], kinds: [] })))
    );
    handleWsMessage({ type: "channels_changed" });
    await vi.waitFor(() => expect(useSessionStore.getState().channels).toEqual([row]));
  });

  it("lists a session somebody else started, once", async () => {
    useSessionStore.setState({ token: "tok", sessions: [], archivedSessions: [] });
    const fetched = vi.fn(
      async () => new Response(JSON.stringify({ id: "new1", name: "From a Channel", messages: [] }))
    );
    vi.stubGlobal("fetch", fetched);
    handleWsMessage({ type: "session_created", session_id: "new1" });
    handleWsMessage({ type: "session_created", session_id: "new1" });
    await vi.waitFor(() => expect(useSessionStore.getState().sessions).toHaveLength(1));
    await Promise.all(fetched.mock.results.map((r) => r.value));
    expect(useSessionStore.getState().sessions.map((s) => s.name)).toEqual(["From a Channel"]);
  });
});

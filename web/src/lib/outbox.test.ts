import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  ACK_TIMEOUT_MS,
  OUTBOX_KEY,
  newClientId,
  restore,
  useOutboxStore,
} from "../stores/outboxStore";
import {
  bindTransport,
  connectionLost,
  connectionOpened,
  heard,
  retry,
  sendFromOutbox,
  takeBack,
} from "./outbox";
import { readDraft, writeDraft } from "./drafts";

const entries = () => useOutboxStore.getState().entries;
const one = () => {
  const [e] = entries();
  return e;
};

let wire: Record<string, unknown>[] = [];
let open = true;

beforeEach(() => {
  vi.useFakeTimers();
  window.localStorage.clear();
  useOutboxStore.setState({ entries: [] });
  wire = [];
  open = true;
  bindTransport((frame) => {
    if (!open) return false;
    wire.push(frame);
    return true;
  });
});

afterEach(() => {
  bindTransport(null);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("a message sent", () => {
  it("is drawn at once and sent under its own id", () => {
    const id = sendFromOutbox("s1", "a long message", ["att1"], [
      { id: "att1", filename: "a.png", size: 3, mime_type: "image/png" },
    ]);
    expect(id).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
    expect(one()).toMatchObject({ clientId: id, state: "sending", content: "a long message" });
    expect(wire).toEqual([
      { type: "send_message", session_id: "s1", content: "a long message", client_id: id, attachment_ids: ["att1"] },
    ]);
  });

  it("acknowledged, looks sent; shown back under its id, is the transcript's", () => {
    const id = sendFromOutbox("s1", "hello");
    expect(heard({ type: "message_received", session_id: "s1", client_id: id })).toBe(true);
    expect(one()).toMatchObject({ acked: true });
    // Nothing fails after the ack, however long the turn takes to show it.
    vi.advanceTimersByTime(ACK_TIMEOUT_MS * 2);
    expect(one().state).not.toBe("failed");
    // The event is still handled by the rest of the hook.
    expect(heard({ type: "user_message", session_id: "s1", client_id: id, content: "hello" })).toBe(false);
    expect(entries()).toEqual([]);
  });

  it("queued or steered behind a turn ends its entry too", () => {
    const a = sendFromOutbox("s1", "a");
    const b = sendFromOutbox("s1", "b");
    heard({ type: "queued", session_id: "s1", client_id: a });
    heard({ type: "steered", session_id: "s1", client_id: b });
    expect(entries()).toEqual([]);
  });

  it("with no answer in time, fails, keeping every word, and Retry sends it again under the same id", () => {
    const id = sendFromOutbox("s1", "every word");
    vi.advanceTimersByTime(ACK_TIMEOUT_MS);
    expect(one()).toMatchObject({ state: "failed", error: "Octopus didn't answer.", content: "every word" });
    retry(id);
    expect(one().state).toBe("sending");
    expect(wire.map((f) => f.client_id)).toEqual([id, id]);
  });

  it("refused by Octopus, fails with its reason, and no error is added to the chat", () => {
    const id = sendFromOutbox("s1", "x");
    expect(heard({ type: "error", session_id: "s1", client_id: id, message: "Session is busy (forking)" })).toBe(true);
    expect(one()).toMatchObject({ state: "failed", error: "Session is busy (forking)" });
  });

  it("an answer for an id this browser doesn't have is someone else's business", () => {
    expect(heard({ type: "error", session_id: "s1", client_id: "c-not-mine-at-all", message: "x" })).toBe(false);
    expect(heard({ type: "error", session_id: "s1", message: "x" })).toBe(false);
  });

  it("a repeat Octopus already had goes, and the transcript is read again to show the first", () => {
    const reloaded: string[] = [];
    bindTransport((frame) => {
      wire.push(frame);
      return true;
    }, (sid) => reloaded.push(sid));
    const id = sendFromOutbox("s1", "x");
    heard({ type: "message_received", session_id: "s1", client_id: id, duplicate: true });
    expect(entries()).toEqual([]);
    expect(reloaded).toEqual(["s1"]);
  });

  it("taken back for editing is no longer sent", () => {
    const id = sendFromOutbox("s1", "x");
    expect(takeBack(id)?.content).toBe("x");
    vi.advanceTimersByTime(ACK_TIMEOUT_MS);
    expect(entries()).toEqual([]);
  });
});

describe("no connection", () => {
  it("a message waits, and goes when the connection is back", async () => {
    open = false;
    const first = sendFromOutbox("s1", "first");
    const second = sendFromOutbox("s1", "second");
    expect(entries().map((e) => e.state)).toEqual(["waiting", "waiting"]);
    // Waiting is not failing.
    vi.advanceTimersByTime(ACK_TIMEOUT_MS * 3);
    expect(entries().map((e) => e.state)).toEqual(["waiting", "waiting"]);
    open = true;
    await connectionOpened("tok");
    expect(wire.map((f) => f.client_id)).toEqual([first, second]);
    expect(entries().map((e) => e.state)).toEqual(["sending", "sending"]);
  });

  it("one on the wire unanswered when the connection drops is sent again on the next", async () => {
    const id = sendFromOutbox("s1", "x");
    connectionLost();
    expect(one().state).toBe("waiting");
    vi.advanceTimersByTime(ACK_TIMEOUT_MS);
    expect(one().state).toBe("waiting");
    await connectionOpened("tok");
    expect(wire.map((f) => f.client_id)).toEqual([id, id]);
  });

  it("a failed one is never sent again on its own", async () => {
    sendFromOutbox("s1", "x");
    vi.advanceTimersByTime(ACK_TIMEOUT_MS);
    await connectionOpened("tok");
    expect(wire).toHaveLength(1);
    expect(one().state).toBe("failed");
  });
});

describe("a reload", () => {
  it("keeps what Octopus has not acknowledged, and nothing it has", () => {
    const a = sendFromOutbox("s1", "kept");
    const b = sendFromOutbox("s1", "acknowledged");
    heard({ type: "message_received", session_id: "s1", client_id: b });
    const stored = JSON.parse(window.localStorage.getItem(OUTBOX_KEY) ?? "[]") as { clientId: string }[];
    expect(stored.map((e) => e.clientId)).toEqual([a]);
    heard({ type: "user_message", session_id: "s1", client_id: a });
    expect(window.localStorage.getItem(OUTBOX_KEY)).toBeNull();
  });

  it("restores each as unknown, and asks Octopus which it has", async () => {
    window.localStorage.setItem(
      OUTBOX_KEY,
      JSON.stringify([
        { clientId: "c-arrived-0001", sessionId: "s1", content: "arrived", state: "sending", at: 1 },
        { clientId: "c-lost-000002", sessionId: "s1", content: "lost", state: "waiting", at: 2 },
        { clientId: "c-gone-000003", sessionId: "s-gone", content: "gone", state: "failed", at: 3 },
        { nonsense: true },
      ])
    );
    const restored = restore(window.localStorage.getItem(OUTBOX_KEY));
    expect(restored.map((e) => e.state)).toEqual(["checking", "checking", "checking"]);
    useOutboxStore.setState({ entries: restored });

    const fetchMock = vi.fn(async (url: string) => {
      if (url.includes("/s-gone/")) return new Response("", { status: 404 });
      expect(url).toContain("id=c-arrived-0001");
      expect(url).toContain("id=c-lost-000002");
      return new Response(JSON.stringify({ taken: ["c-arrived-0001"] }), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    await connectionOpened("tok");
    // Asked, not sent: a message from days ago is not fired on its own.
    expect(wire).toEqual([]);
    expect(entries()).toEqual([
      expect.objectContaining({ clientId: "c-lost-000002", state: "failed", error: "Not sent.", content: "lost" }),
    ]);
  });

  it("an unreachable server leaves them unknown, to be asked again", async () => {
    useOutboxStore.setState({
      entries: restore(JSON.stringify([{ clientId: "c-unknown-001", sessionId: "s1", content: "x", at: 1 }])),
    });
    vi.stubGlobal("fetch", vi.fn(async () => Promise.reject(new TypeError("offline"))));
    await connectionOpened("tok");
    expect(one().state).toBe("checking");
  });

  it("restores nothing from storage that isn't a list", () => {
    expect(restore("{")).toEqual([]);
    expect(restore('{"a":1}')).toEqual([]);
    expect(restore(null)).toEqual([]);
  });
});

describe("ids and drafts", () => {
  it("ids are the server's shape and differ", () => {
    const ids = new Set(Array.from({ length: 50 }, newClientId));
    expect(ids.size).toBe(50);
    for (const id of ids) expect(id).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
  });

  it("a draft is per conversation, and an empty one is forgotten", () => {
    writeDraft("s1", "half a thought");
    writeDraft("s2", "another");
    expect(readDraft("s1")).toBe("half a thought");
    expect(readDraft("s2")).toBe("another");
    writeDraft("s1", "");
    expect(readDraft("s1")).toBe("");
    expect(window.localStorage.getItem("octopus.draft.s1")).toBeNull();
    expect(readDraft(null)).toBe("");
  });
});

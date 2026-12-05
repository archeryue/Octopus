import { describe, expect, it } from "vitest";

import type { Message } from "../stores/sessionStore";
import { appToolName, appToolOutcome, cardRows, newest, percent, type AppCardRecord } from "./appCard";

const result = (content: string, is_error = false): Message => ({
  role: "user",
  type: "tool_result",
  tool_use_id: "t1",
  content,
  is_error,
});

const RECORD: AppCardRecord = {
  id: "c_1",
  app: "a1",
  session_id: "s1",
  tool: "search_notes",
  state: "ready",
  version: 1,
  card: { layout: "list", title: "Matches" },
  shape: { layout: "list", rows: 2, fields: 0, actions: false },
  updated_at: "2026-12-05T00:00:00Z",
};

describe("appToolName", () => {
  it("reads the app and the tool out of a full name", () => {
    expect(appToolName("mcp__apps__sapphire__search_notes")).toEqual({ app: "sapphire", tool: "search_notes" });
    expect(appToolName("mcp__apps__notes_2__pull")).toEqual({ app: "notes_2", tool: "pull" });
    // A tool's own name may hold `__`; an app key never does.
    expect(appToolName("mcp__apps__notes__a__b")).toEqual({ app: "notes", tool: "a__b" });
  });

  it("is null for the namespace's own tools and anything else", () => {
    for (const name of ["mcp__apps__list", "mcp__apps__open", "mcp__bg__run", "Read", "", undefined, null]) {
      expect(appToolName(name)).toBeNull();
    }
  });
});

describe("appToolOutcome", () => {
  it("is pending until the call has a result", () => {
    expect(appToolOutcome(undefined)).toEqual({ kind: "pending" });
  });

  it("reads the card, through a CLI's envelope too", () => {
    const body = JSON.stringify({ text: "2 notes", card: RECORD });
    expect(appToolOutcome(result(body))).toEqual({ kind: "card", text: "2 notes", card: RECORD });
    expect(appToolOutcome(result(JSON.stringify({ result: body })))).toEqual({ kind: "card", text: "2 notes", card: RECORD });
    // Claude Code records a plain-content answer as its MCP content list.
    const blocks = JSON.stringify([{ type: "text", text: body }]);
    expect(appToolOutcome(result(blocks))).toEqual({ kind: "card", text: "2 notes", card: RECORD });
  });

  it("is text alone when the app drew nothing, or nothing drawable", () => {
    expect(appToolOutcome(result(JSON.stringify({ text: "none", card: null })))).toEqual({ kind: "text", text: "none" });
    const shapeless = { ...RECORD, shape: null };
    expect(appToolOutcome(result(JSON.stringify({ text: "x", card: shapeless }))).kind).toBe("text");
  });

  it("is a failure in the tool's own words, and never trusts an error", () => {
    expect(appToolOutcome(result("Error (504) trying to run notes__slow: took longer\nmore"))).toEqual({
      kind: "failed",
      reason: "Error (504) trying to run notes__slow: took longer",
    });
    expect(appToolOutcome(result(JSON.stringify({ text: "x", card: RECORD }), true)).kind).toBe("failed");
    expect(appToolOutcome(result(""))).toEqual({ kind: "failed", reason: "the app's tool failed" });
    const blocks = JSON.stringify([{ type: "text", text: "Error (502) trying to run notes__find: refused" }]);
    expect(appToolOutcome(result(blocks))).toEqual({ kind: "failed", reason: "Error (502) trying to run notes__find: refused" });
  });
});

describe("newest", () => {
  it("is the later version of the two", () => {
    const v2 = { ...RECORD, version: 2 };
    expect(newest(RECORD, v2)).toBe(v2);
    expect(newest(v2, RECORD)).toBe(v2);
    expect(newest(undefined, RECORD)).toBe(RECORD);
    expect(newest(RECORD, undefined)).toBe(RECORD);
  });
});

describe("cardRows", () => {
  it("is what the shape reserves, so every version is the same height", () => {
    expect(cardRows({ layout: "list", rows: 3, fields: 0, actions: false })).toBe(3);
    expect(cardRows({ layout: "list", rows: 0, fields: 0, actions: false })).toBe(1);
    expect(cardRows({ layout: "summary", rows: 1, fields: 4, actions: false })).toBe(4);
    expect(cardRows({ layout: "progress", rows: 1, fields: 2, actions: true })).toBe(3);
    expect(cardRows({ layout: "media", rows: 1, fields: 0, actions: true })).toBe(0);
  });
});

describe("percent", () => {
  it("clamps, rounds, and is null for an indeterminate bar", () => {
    expect(percent(0.426)).toBe(43);
    expect(percent(2)).toBe(100);
    expect(percent(-1)).toBe(0);
    expect(percent(null)).toBeNull();
    expect(percent(undefined)).toBeNull();
  });
});

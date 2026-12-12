/**
 * The one way out of what is drawn in a conversation (plugins.md §5, §6): a
 * person's click on what Octopus drew acts at once; a page's request is a
 * program's, and is held to the policy.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { usePanelStore } from "../stores/panelStore";
import { useSessionStore } from "../stores/sessionStore";
import { act, Declined, GESTURE_MS, linkHost, type By } from "./sessionAction";

const entry = { app: "a1", target: "#/n", title: "Notes" };
let asked: string[];
let answer: string;
let trusted: boolean;

function page(over: Partial<Extract<By, { by: "page" }>> = {}): By {
  return {
    by: "page",
    usedAt: Date.now(),
    sendTrusted: trusted,
    ask: async (q) => {
      asked.push(`${q.kind}:${q.subject}`);
      return answer;
    },
    trustSend: async () => {
      trusted = true;
    },
    ...over,
  };
}

beforeEach(() => {
  asked = [];
  answer = "yes";
  trusted = false;
  usePanelStore.setState({ panels: {} });
});

afterEach(() => vi.unstubAllGlobals());

describe("the way out of a conversation", () => {
  it("opens beside the chat at once for its person", async () => {
    expect(await act({ do: "open", sessionId: "s1", entry }, { by: "person" })).toBe(true);
    expect(usePanelStore.getState().panels.s1?.at(-1)?.target).toBe("#/n");
  });

  it("lets a page open itself only just after its person used it", async () => {
    const stale = page({ usedAt: Date.now() - GESTURE_MS - 1 });
    expect(await act({ do: "open", sessionId: "s1", entry }, stale)).toBe(false);
    expect(usePanelStore.getState().panels.s1).toBeUndefined();
    expect(await act({ do: "open", sessionId: "s1", entry }, page())).toBe(true);
  });

  it("sends a card's message at once, and asks before a page's", async () => {
    const delivered: string[] = [];
    const deliver = (t: string) => delivered.push(t);
    await act({ do: "send", text: "Summarize", deliver }, { by: "person" });
    expect(asked).toEqual([]);
    await act({ do: "send", text: " Make it blue ", deliver }, page());
    expect(asked).toEqual(["send:Make it blue"]);
    expect(delivered).toEqual(["Summarize", "Make it blue"]);
  });

  it("keeps 'always' for the provider, and does not send what its person declined", async () => {
    const deliver = vi.fn();
    answer = "no";
    await expect(act({ do: "send", text: "x", deliver }, page())).rejects.toBeInstanceOf(Declined);
    expect(deliver).not.toHaveBeenCalled();
    answer = "always";
    await act({ do: "send", text: "x", deliver }, page());
    expect(trusted).toBe(true);
    asked = [];
    await act({ do: "send", text: "y", deliver }, page());
    expect(asked).toEqual([]);
    await expect(act({ do: "send", text: "  ", deliver }, { by: "person" })).rejects.toThrow("empty");
  });

  it("names the site before a page's link opens, and opens only a web address", async () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    await act({ do: "link", url: "https://higgsfield.ai/job/1" }, page());
    expect(asked).toEqual(["link:higgsfield.ai"]);
    expect(open).toHaveBeenCalledWith("https://higgsfield.ai/job/1", "_blank", "noopener,noreferrer");
    await expect(act({ do: "link", url: "javascript:alert(1)" }, page())).rejects.toThrow("not a web address");
    expect(linkHost("not a url")).toBeNull();
  });

  it("opens an app full width", async () => {
    const openApplication = vi.fn();
    useSessionStore.setState({ openApplication });
    await act({ do: "full", app: "a1", target: "#/x" }, { by: "person" });
    expect(openApplication).toHaveBeenCalledWith("a1", "#/x");
  });
});

/**
 * The host half of MCP Apps, message by message (mcp-apps-host.md §6): the
 * handshake, the input and result after it, a request answered or refused, and
 * nothing heard from any window but the page's own frame.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppBridge, PageRefused, PROTOCOL, type HostHandlers } from "./mcpAppsHost";
import { linkHost } from "./sessionAction";

const ORIGIN = "https://pages.test";
let posted: { message: Record<string, unknown>; origin: string }[];
let frame: HTMLIFrameElement;
let win: { postMessage: (m: unknown, o: string) => void };
let handlers: HostHandlers;
let bridge: AppBridge;

function fromPage(data: Record<string, unknown>, opts: { source?: unknown; origin?: string } = {}) {
  window.dispatchEvent(
    new MessageEvent("message", {
      data: { jsonrpc: "2.0", ...data },
      origin: opts.origin ?? ORIGIN,
      source: (opts.source ?? win) as MessageEventSource,
    })
  );
}

const settle = () => new Promise((r) => setTimeout(r, 0));
const answerTo = (id: string) => posted.find((p) => p.message.id === id)?.message;

beforeEach(() => {
  posted = [];
  win = { postMessage: (m, o) => posted.push({ message: m as Record<string, unknown>, origin: o }) };
  frame = document.createElement("iframe");
  Object.defineProperty(frame, "contentWindow", { value: win });
  handlers = {
    callTool: vi.fn(async (name) => ({ content: [{ type: "text", text: `ran ${name}` }] })),
    readResource: vi.fn(async () => ({ contents: [] })),
    openLink: vi.fn(async () => {}),
    message: vi.fn(async () => {}),
    requestDisplayMode: vi.fn(async (m) => m),
    updateModelContext: vi.fn(async () => {}),
    sizeChanged: vi.fn(),
  };
  bridge = new AppBridge(
    frame,
    ORIGIN,
    {
      html: "<p>page</p>",
      allow: "camera",
      sandbox: { permissions: { camera: {} }, csp: { connectDomains: ["https://api.lamp.test"] } },
      toolInput: { color: "red" },
      toolResult: { content: [{ type: "text", text: "done" }], structuredContent: { c: 1 } },
      context: {
        theme: "light", displayMode: "inline", availableDisplayModes: ["inline", "fullscreen"],
        containerDimensions: { maxHeight: 480 }, locale: "en", timeZone: "UTC", platform: "web",
        toolInfo: { id: "v1", tool: { name: "pick" } },
      },
    },
    handlers
  );
  bridge.start();
});

afterEach(() => void bridge.stop());

describe("the page and Octopus", () => {
  it("hands the outer frame the page once it is ready", () => {
    fromPage({ method: "ui/notifications/sandbox-proxy-ready", params: {} });
    expect(posted).toEqual([
      {
        message: { jsonrpc: "2.0", method: "ui/notifications/sandbox-resource-ready", params: { html: "<p>page</p>", allow: "camera" } },
        origin: ORIGIN,
      },
    ]);
  });

  it("introduces itself, and gives the input and result only after the page says it is ready", async () => {
    fromPage({ id: 1, method: "ui/initialize", params: { protocolVersion: PROTOCOL } });
    await settle();
    const init = answerTo(1 as unknown as string) as { result: Record<string, unknown> };
    expect(init.result.protocolVersion).toBe(PROTOCOL);
    expect((init.result.hostContext as { toolInfo: unknown }).toolInfo).toEqual({ id: "v1", tool: { name: "pick" } });
    expect(posted.some((p) => p.message.method === "ui/notifications/tool-input")).toBe(false);
    fromPage({ method: "ui/notifications/initialized" });
    expect(posted.slice(-2).map((p) => [p.message.method, p.message.params])).toEqual([
      ["ui/notifications/tool-input", { arguments: { color: "red" } }],
      ["ui/notifications/tool-result", { content: [{ type: "text", text: "done" }], structuredContent: { c: 1 } }],
    ]);
  });

  it("answers a tool call, and says why one was refused", async () => {
    fromPage({ id: "a", method: "tools/call", params: { name: "lamp_set", arguments: { c: 1 } } });
    await settle();
    expect(handlers.callTool).toHaveBeenCalledWith("lamp_set", { c: 1 });
    expect(answerTo("a")).toMatchObject({ result: { content: [{ text: "ran lamp_set" }] } });
    handlers.callTool = vi.fn(async () => {
      throw new PageRefused("Not for pages.", -32001);
    });
    fromPage({ id: "b", method: "tools/call", params: { name: "x" } });
    await settle();
    expect(answerTo("b")).toMatchObject({ error: { code: -32001, message: "Not for pages." } });
  });

  it("hears which display modes the page has", async () => {
    handlers.pageModes = vi.fn();
    fromPage({ id: "m", method: "ui/initialize", params: { appCapabilities: { availableDisplayModes: ["fullscreen", "pip"] } } });
    await settle();
    expect(handlers.pageModes).toHaveBeenCalledWith(["fullscreen"]);
  });

  it("refuses what it does not answer", async () => {
    fromPage({ id: "c", method: "sampling/createMessage", params: {} });
    await settle();
    expect(answerTo("c")).toMatchObject({ error: { code: -32601 } });
  });

  it("passes on a size, a display mode, a message and what the Agent is to know", async () => {
    fromPage({ method: "ui/notifications/size-changed", params: { height: 312.4 } });
    expect(handlers.sizeChanged).toHaveBeenCalledWith(313);
    fromPage({ id: "d", method: "ui/request-display-mode", params: { mode: "fullscreen" } });
    fromPage({ id: "e", method: "ui/message", params: { role: "user", content: [{ type: "text", text: "hi" }] } });
    fromPage({ id: "f", method: "ui/update-model-context", params: { content: [{ type: "text", text: "x" }] } });
    await settle();
    expect(answerTo("d")).toMatchObject({ result: { mode: "fullscreen" } });
    expect(handlers.message).toHaveBeenCalledWith([{ type: "text", text: "hi" }]);
    expect(handlers.updateModelContext).toHaveBeenCalledWith({ content: [{ type: "text", text: "x" }] });
  });

  it("hears nothing from another window or another origin", async () => {
    fromPage({ id: "g", method: "tools/call", params: { name: "x" } }, { source: window });
    fromPage({ id: "h", method: "tools/call", params: { name: "x" } }, { origin: "https://evil.test" });
    await settle();
    expect(handlers.callTool).not.toHaveBeenCalled();
    expect(posted).toEqual([]);
  });

  it("tells the page it is going, and stops", async () => {
    fromPage({ method: "ui/notifications/initialized" });
    const stopping = bridge.stop();
    const teardown = posted.find((p) => p.message.method === "ui/resource-teardown")!;
    fromPage({ id: teardown.message.id as string, result: {} });
    await stopping;
    fromPage({ id: "i", method: "tools/call", params: { name: "x" } });
    await settle();
    expect(handlers.callTool).not.toHaveBeenCalled();
  });
});

describe("links", () => {
  it("are http and https only", () => {
    expect(linkHost("https://higgsfield.ai/x")).toBe("higgsfield.ai");
    expect(linkHost("javascript:alert(1)")).toBeNull();
    expect(linkHost("not a url")).toBeNull();
  });
});

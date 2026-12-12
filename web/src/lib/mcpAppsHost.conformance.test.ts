/**
 * Octopus's host against the MCP Apps library pages are built with
 * (`@modelcontextprotocol/ext-apps`, its `App`), not against our reading of
 * the standard: every answer and notification of ours goes through that
 * library's own validation, as it does in a real page. A page from Higgsfield
 * refused `ui/initialize` because `hostCapabilities.sandbox.permissions` was a
 * list; a test that wrote both halves itself could not have seen it.
 */

import { App, McpUiHostContextSchema, type McpUiHostContext } from "@modelcontextprotocol/ext-apps/app-with-deps";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { OpenedView } from "../api/views";
import { hostContext } from "../components/PluginView";
import { AppBridge, type HostContext, type HostHandlers, type PageLoad } from "./mcpAppsHost";

const ORIGIN = "https://pages.test";

type Message = Record<string, unknown>;

/** The page's end of the wire: what the outer frame relays, as an MCP transport. */
class FrameTransport {
  onmessage?: (message: Message) => void;
  onclose?: () => void;
  onerror?: (error: Error) => void;
  private readonly win: unknown;
  constructor(win: unknown) {
    this.win = win;
  }
  async start(): Promise<void> {}
  async send(message: Message): Promise<void> {
    window.dispatchEvent(new MessageEvent("message", { data: message, origin: ORIGIN, source: this.win as MessageEventSource }));
  }
  async close(): Promise<void> {
    this.onclose?.();
  }
}

const context: HostContext = {
  theme: "light",
  displayMode: "inline",
  availableDisplayModes: ["inline", "fullscreen"],
  containerDimensions: { width: 640, maxHeight: 480 },
  locale: "en-US",
  timeZone: "America/Los_Angeles",
  platform: "web",
  toolInfo: {
    id: "v1",
    tool: { name: "show_generations", description: "Browse.", inputSchema: { type: "object" } },
  },
  styles: { variables: { "--font-sans": "Hanken Grotesk", "--border-radius-md": "8px" } },
};

const load = (): PageLoad => ({
  html: "<p>page</p>",
  allow: "camera; clipboard-write",
  sandbox: {
    permissions: { camera: {}, clipboardWrite: {} },
    csp: { connectDomains: ["https://api.higgsfield.test"], resourceDomains: ["https://cdn.higgsfield.test"] },
  },
  toolInput: { size: 12 },
  toolResult: { content: [{ type: "text", text: "12 items" }], structuredContent: { items: [] } },
  context: structuredClone(context),
});

let handlers: HostHandlers;
let bridge: AppBridge;
let app: App;
let transport: FrameTransport;

beforeEach(() => {
  const win = { postMessage: (m: unknown) => queueMicrotask(() => transport.onmessage?.(m as Message)) };
  transport = new FrameTransport(win);
  const frame = document.createElement("iframe");
  Object.defineProperty(frame, "contentWindow", { value: win });
  handlers = {
    callTool: vi.fn(async (name: string) => ({ content: [{ type: "text", text: `ran ${name}` }] })),
    readResource: vi.fn(async (uri: string) => ({ contents: [{ uri, mimeType: "text/plain", text: "hi" }] })),
    openLink: vi.fn(async () => {}),
    message: vi.fn(async () => {}),
    requestDisplayMode: vi.fn(async (m) => m),
    updateModelContext: vi.fn(async () => {}),
    sizeChanged: vi.fn(),
  };
  bridge = new AppBridge(frame, ORIGIN, load(), handlers);
  bridge.start();
  app = new App({ name: "gallery", version: "1" }, { availableDisplayModes: ["inline", "fullscreen"] }, { autoResize: false });
});

afterEach(async () => {
  await bridge.stop();
});

describe("a page built on the MCP Apps library", () => {
  it("connects: our introduction passes the library's own validation", async () => {
    await app.connect(transport as never);
    expect(app.getHostVersion()).toMatchObject({ name: "Octopus" });
    expect(app.getHostCapabilities()?.sandbox).toEqual({
      permissions: { camera: {}, clipboardWrite: {} },
      csp: { connectDomains: ["https://api.higgsfield.test"], resourceDomains: ["https://cdn.higgsfield.test"] },
    });
    expect(app.getHostContext()?.toolInfo?.tool.name).toBe("show_generations");
  });

  it("is given its input and result, in shapes it accepts", async () => {
    const input = new Promise((r) => (app.ontoolinput = r));
    const result = new Promise((r) => (app.ontoolresult = r));
    await app.connect(transport as never);
    expect(await input).toEqual({ arguments: { size: 12 } });
    expect(await result).toMatchObject({ structuredContent: { items: [] } });
  });

  it("hears a change of context", async () => {
    const changed = new Promise<McpUiHostContext>((r) => (app.onhostcontextchanged = r));
    await app.connect(transport as never);
    bridge.setContext({ displayMode: "fullscreen", containerDimensions: { height: 700, width: 900 } });
    expect(await changed).toMatchObject({ displayMode: "fullscreen" });
  });

  it("calls its server's tool, reads a resource, and asks for each thing a page may ask", async () => {
    await app.connect(transport as never);
    expect(await app.callServerTool({ name: "show_generations", arguments: { size: 24 } })).toMatchObject({
      content: [{ text: "ran show_generations" }],
    });
    expect(handlers.callTool).toHaveBeenCalledWith("show_generations", { size: 24 });
    expect(await app.readServerResource({ uri: "ui://x/data" })).toMatchObject({ contents: [{ text: "hi" }] });
    await app.openLink({ url: "https://higgsfield.ai/job/1" });
    expect(handlers.openLink).toHaveBeenCalledWith("https://higgsfield.ai/job/1");
    await app.sendMessage({ role: "user", content: [{ type: "text", text: "Make it blue" }] });
    expect(handlers.message).toHaveBeenCalledWith([{ type: "text", text: "Make it blue" }]);
    expect(await app.requestDisplayMode({ mode: "fullscreen" })).toEqual({ mode: "fullscreen" });
    await app.updateModelContext({ content: [{ type: "text", text: "picked 3" }] });
    expect(handlers.updateModelContext).toHaveBeenCalledWith(expect.objectContaining({ content: [{ type: "text", text: "picked 3" }] }));
    await app.sendSizeChanged({ width: 600, height: 412 });
    await vi.waitFor(() => expect(handlers.sizeChanged).toHaveBeenCalledWith(412));
  });

  it("is told it is going, and answers", async () => {
    const going = vi.fn(async () => ({}));
    app.onteardown = going;
    await app.connect(transport as never);
    await bridge.stop();
    expect(going).toHaveBeenCalled();
  });
});

describe("the context Octopus gives a page", () => {
  const opened = {
    id: "v1",
    // As the server sends a tool it was told without a title: no key, not null.
    tool_info: { name: "show_generations", inputSchema: { type: "object" } },
  } as unknown as OpenedView;

  it.each([
    ["at a desk, inline", false, "inline", 640],
    ["at a desk, full screen", false, "fullscreen", undefined],
    ["on a phone, inline", true, "inline", 358],
  ] as const)("is one the standard accepts %s", (_, phone, mode, width) => {
    vi.stubGlobal("matchMedia", (q: string) => ({ matches: phone, media: q }));
    const built = hostContext(opened, mode, width);
    const parsed = McpUiHostContextSchema.safeParse(built);
    expect(parsed.error?.issues ?? []).toEqual([]);
    expect(built.platform).toBe(phone ? "mobile" : "web");
    vi.unstubAllGlobals();
  });
});

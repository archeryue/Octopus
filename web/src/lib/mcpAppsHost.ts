/**
 * The host half of MCP Apps (mcp-apps-host.md §6): JSON-RPC 2.0 over
 * `postMessage`, with one page through the outer frame on the pages origin.
 *
 * It answers only the frame it was given, and only from that frame's origin,
 * so no other window can speak for the page. What a request may do is not
 * decided here: each goes to a handler, which asks the person when it should
 * and Octopus, which decides whether to do it.
 */

import type { PageSandbox } from "../api/views";

export const PROTOCOL = "2026-01-26";
const SANDBOX = "ui/notifications/sandbox-";

export type DisplayMode = "inline" | "fullscreen";

export interface HostContext {
  theme: "light" | "dark";
  displayMode: DisplayMode;
  availableDisplayModes: DisplayMode[];
  containerDimensions: { width?: number; maxHeight?: number; height?: number };
  locale: string;
  timeZone: string;
  platform: "web" | "mobile";
  toolInfo: { id: string; tool: unknown };
  styles?: { variables: Record<string, string> };
}

export interface HostHandlers {
  callTool(name: string, args: Record<string, unknown>): Promise<unknown>;
  readResource(uri: string): Promise<unknown>;
  openLink(url: string): Promise<void>;
  message(content: unknown[]): Promise<void>;
  requestDisplayMode(mode: DisplayMode): Promise<DisplayMode>;
  updateModelContext(context: Record<string, unknown>): Promise<void>;
  sizeChanged(height: number): void;
  /** The display modes the page says it has, when it says (`ui/initialize`). */
  pageModes?(modes: DisplayMode[]): void;
  log?(params: unknown): void;
}

export interface PageLoad {
  html: string;
  /** The page frame's `allow` attribute: what its person let it use. */
  allow: string;
  /** The same grant, as the page is told it in `ui/initialize`. */
  sandbox: PageSandbox;
  toolInput: Record<string, unknown>;
  toolResult: Record<string, unknown>;
  context: HostContext;
}

/** A refusal the page is told, as a JSON-RPC error. */
export class PageRefused extends Error {
  readonly code: number;
  constructor(message: string, code = -32000) {
    super(message);
    this.code = code;
  }
}

type Rpc = { jsonrpc?: string; id?: string | number; method?: string; params?: unknown; result?: unknown; error?: unknown };

export class AppBridge {
  private nextId = 1;
  private waiting = new Map<string | number, (value: unknown) => void>();
  private initialized = false;
  private stopped = false;
  private readonly onMessage = (e: MessageEvent) => void this.receive(e);

  private readonly frame: HTMLIFrameElement;
  private readonly frameOrigin: string;
  private readonly load: PageLoad;
  private readonly handlers: HostHandlers;
  private readonly hostInfo = { name: "Octopus", version: "1" };

  constructor(frame: HTMLIFrameElement, frameOrigin: string, load: PageLoad, handlers: HostHandlers) {
    this.frame = frame;
    this.frameOrigin = frameOrigin;
    this.load = load;
    this.handlers = handlers;
  }

  start(): void {
    window.addEventListener("message", this.onMessage);
  }

  /** Tell the page it is going, give it a moment, and stop listening. */
  async stop(): Promise<void> {
    if (this.stopped) return;
    if (this.initialized) {
      await Promise.race([
        this.request("ui/resource-teardown", {}),
        new Promise((r) => window.setTimeout(r, 500)),
      ]);
    }
    this.stopped = true;
    window.removeEventListener("message", this.onMessage);
  }

  setContext(changed: Partial<HostContext>): void {
    Object.assign(this.load.context, changed);
    if (this.initialized) this.notify("ui/notifications/host-context-changed", changed);
  }

  private post(message: Rpc): void {
    if (this.stopped) return;
    this.frame.contentWindow?.postMessage({ jsonrpc: "2.0", ...message }, this.frameOrigin);
  }

  private notify(method: string, params: unknown): void {
    this.post({ method, params });
  }

  private request(method: string, params: unknown): Promise<unknown> {
    const id = `octopus-${this.nextId++}`;
    return new Promise((resolve) => {
      this.waiting.set(id, resolve);
      this.post({ id, method, params });
    });
  }

  private async receive(e: MessageEvent): Promise<void> {
    if (this.stopped || e.source !== this.frame.contentWindow || e.origin !== this.frameOrigin) return;
    const msg = e.data as Rpc;
    if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return;
    if (msg.method === undefined) {
      // An answer to one of ours.
      const done = msg.id !== undefined ? this.waiting.get(msg.id) : undefined;
      if (done && msg.id !== undefined) {
        this.waiting.delete(msg.id);
        done(msg.result);
      }
      return;
    }
    if (msg.method === `${SANDBOX}proxy-ready`) {
      this.notify(`${SANDBOX}resource-ready`, { html: this.load.html, allow: this.load.allow });
      return;
    }
    if (msg.method.startsWith(SANDBOX)) return;
    if (msg.id === undefined) {
      this.notified(msg.method, msg.params);
      return;
    }
    try {
      this.post({ id: msg.id, result: await this.answer(msg.method, (msg.params ?? {}) as Record<string, unknown>) });
    } catch (err) {
      const code = err instanceof PageRefused ? err.code : -32603;
      const message = err instanceof Error ? err.message : "It could not be done.";
      this.post({ id: msg.id, error: { code, message } });
    }
  }

  private notified(method: string, params: unknown): void {
    const p = (params ?? {}) as Record<string, unknown>;
    if (method === "ui/notifications/initialized") {
      this.initialized = true;
      this.notify("ui/notifications/tool-input", { arguments: this.load.toolInput });
      this.notify("ui/notifications/tool-result", this.load.toolResult);
    } else if (method === "ui/notifications/size-changed") {
      const h = Number(p.height);
      if (Number.isFinite(h) && h >= 0) this.handlers.sizeChanged(Math.ceil(h));
    } else if (method === "notifications/message") {
      this.handlers.log?.(params);
    }
  }

  private async answer(method: string, p: Record<string, unknown>): Promise<unknown> {
    const h = this.handlers;
    switch (method) {
      case "ui/initialize": {
        const modes = (p.appCapabilities as { availableDisplayModes?: unknown } | undefined)?.availableDisplayModes;
        if (Array.isArray(modes)) {
          h.pageModes?.(modes.filter((m): m is DisplayMode => m === "inline" || m === "fullscreen"));
        }
        return {
          protocolVersion: PROTOCOL,
          hostInfo: this.hostInfo,
          hostCapabilities: {
            openLinks: {},
            serverTools: {},
            serverResources: {},
            logging: {},
            updateModelContext: { text: {}, structuredContent: {} },
            message: { text: {} },
            sandbox: this.load.sandbox,
          },
          hostContext: this.load.context,
        };
      }
      case "ping":
        return {};
      case "tools/call":
        if (typeof p.name !== "string") throw new PageRefused("A tool call names its tool.", -32602);
        return h.callTool(p.name, (p.arguments as Record<string, unknown>) ?? {});
      case "resources/read":
        if (typeof p.uri !== "string") throw new PageRefused("A read names its resource.", -32602);
        return h.readResource(p.uri);
      case "ui/open-link":
        if (typeof p.url !== "string") throw new PageRefused("A link has an address.", -32602);
        await h.openLink(p.url);
        return {};
      case "ui/message":
        await h.message(Array.isArray(p.content) ? p.content : []);
        return {};
      case "ui/request-display-mode": {
        const mode = await h.requestDisplayMode(p.mode === "fullscreen" ? "fullscreen" : "inline");
        return { mode };
      }
      case "ui/update-model-context":
        await h.updateModelContext(p);
        return {};
      default:
        throw new PageRefused(`Octopus does not answer ${method}.`, -32601);
    }
  }
}

/** Only http and https open in a new tab; anything else is not a link. */
export function linkHost(url: string): string | null {
  try {
    const u = new URL(url);
    return u.protocol === "https:" || u.protocol === "http:" ? u.host : null;
  } catch {
    return null;
  }
}

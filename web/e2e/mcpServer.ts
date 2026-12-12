import { createHash, randomBytes } from "node:crypto";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";

/** The MCP Apps library pages are built with (`@modelcontextprotocol/ext-apps`,
 * the bundle that carries its own dependencies), so the page below is checked
 * by the same validation a real one is: Higgsfield's refused Octopus's
 * introduction where a page written by hand had not. It travels inside the
 * page, as base64, and is imported from a blob, because a page reaches nothing
 * its server did not declare and this server's loopback address is not a
 * source a policy may name. */
const LIBRARY = readFileSync(
  createRequire(import.meta.url).resolve("@modelcontextprotocol/ext-apps/app-with-deps")
).toString("base64");

/** An MCP App page built on that library: `body` is its markup, `script` its
 * module code, run with `App` and `PostMessageTransport` in scope. */
export const libraryPage = (body: string, script: string) => `<!doctype html><meta charset=utf-8><body style="font:14px sans-serif;margin:12px">
${body}
<script type=module>
const bytes = Uint8Array.from(atob("${LIBRARY}"), (c) => c.charCodeAt(0));
const { App, PostMessageTransport } = await import(URL.createObjectURL(new Blob([bytes], { type: "text/javascript" })));
${script}
</script>`;

/** The page `pick` comes with: an MCP App built on that library, saying in
 * its own text what it was given and what it could reach of `octopus`. */
export const page = (octopus: string) => `<!doctype html><meta charset=utf-8><body style="font:14px sans-serif;margin:12px">
<p id=input>waiting</p><p id=result></p><p id=reach></p><p id=called></p>
<button id=call>Ask the lamp</button> <button id=send>Send to the Agent</button>
<button id=big>Show bigger</button> <a id=out href="#">More about lamps</a>
<script type=module>
const bytes = Uint8Array.from(atob("${LIBRARY}"), (c) => c.charCodeAt(0));
const { App, PostMessageTransport } = await import(URL.createObjectURL(new Blob([bytes], { type: "text/javascript" })));
const app = new App({ name: "lamp", version: "1" }, {}, { autoResize: false });
app.ontoolinput = (p) => { input.textContent = "colour: " + p.arguments.color; };
app.ontoolresult = (r) => { result.textContent = r.structuredContent.shown; };
app.onteardown = async () => ({});
await app.connect(new PostMessageTransport(window.parent, window.parent));
await app.sendSizeChanged({ width: 300, height: 300 });
let cookies = "none"; try { cookies = document.cookie || "none"; } catch (e) { cookies = "unreadable"; }
let api = "reached"; try { await fetch(${JSON.stringify(octopus)} + "/api/sessions", { mode: "no-cors" }); } catch (e) { api = "blocked"; }
reach.textContent = "cookies " + cookies + ", octopus " + api + ", host " + app.getHostVersion().name;
call.onclick = async () => {
  try { const r = await app.callServerTool({ name: "page_only", arguments: {} }); called.textContent = r.content[0].text; }
  catch (e) { called.textContent = "refused: " + e.message; }
};
send.onclick = () => app.sendMessage({ role: "user", content: [{ type: "text", text: "Make it blue" }] });
big.onclick = () => app.requestDisplayMode({ mode: "fullscreen" });
out.onclick = (e) => { e.preventDefault(); app.openLink({ url: "https://lamps.example/about" }); };
</script>`;

/** An MCP server of somebody else's, with a sign-in page a person clicks
 * through: enough of both protocols for a custom Connector to be added to it
 * in a real browser. (The backend's own tests use a fuller one,
 * tests/remote_mcp.py.) */
export class LampServer {
  /** With no sign-in, its tools open to anyone. */
  open = false;
  /** Where Octopus is, for the page to try to reach. */
  octopus = "";
  calls: string[] = [];
  tools: Record<string, unknown>[] = [
    {
      name: "lamp_get",
      description: "The lamp's colour.",
      inputSchema: { type: "object" },
      annotations: { readOnlyHint: true },
    },
    {
      name: "lamp_set",
      description: "Set the lamp.",
      inputSchema: { type: "object", properties: { color: { type: "string" } } },
    },
    {
      name: "pick",
      description: "Show a colour on the lamp's own page.",
      inputSchema: { type: "object", properties: { color: { type: "string" } }, required: ["color"] },
      _meta: { ui: { resourceUri: "ui://lamp/pick.html" } },
    },
    {
      name: "page_only",
      description: "For the page.",
      inputSchema: { type: "object" },
      _meta: { ui: { resourceUri: "ui://lamp/pick.html", visibility: ["app"] } },
    },
  ];
  revoked = 0;
  private server: Server;
  private base = "";
  private clientName = "";
  private codes = new Map<string, { challenge: string; redirect: string }>();
  private tokens = new Set<string>();

  constructor() {
    this.server = createServer((req, res) => void this.handle(req, res));
  }

  get url(): string {
    return `${this.base}/mcp`;
  }

  async start(): Promise<void> {
    await new Promise<void>((r) => this.server.listen(0, "127.0.0.1", r));
    this.base = `http://127.0.0.1:${(this.server.address() as AddressInfo).port}`;
  }

  async stop(): Promise<void> {
    this.server.closeAllConnections();
    await new Promise((r) => this.server.close(r));
  }

  private async handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    const url = new URL(req.url ?? "/", this.base);
    let text = "";
    for await (const chunk of req) text += chunk;
    const json = (body: unknown, code = 200, headers: Record<string, string> = {}) => {
      res.writeHead(code, { "Content-Type": "application/json", ...headers });
      res.end(JSON.stringify(body));
    };
    if (this.open && url.pathname.startsWith("/.well-known/")) return json({}, 404);
    switch (url.pathname) {
      case "/.well-known/oauth-protected-resource/mcp":
        return json({ resource: this.url, authorization_servers: [this.base] });
      case "/.well-known/oauth-authorization-server":
        return json({
          issuer: this.base,
          authorization_endpoint: `${this.base}/authorize`,
          token_endpoint: `${this.base}/token`,
          registration_endpoint: `${this.base}/register`,
          revocation_endpoint: `${this.base}/revoke`,
          response_types_supported: ["code"],
          code_challenge_methods_supported: ["S256"],
          token_endpoint_auth_methods_supported: ["none"],
        });
      case "/register": {
        const asked = JSON.parse(text);
        this.clientName = asked.client_name;
        return json({ ...asked, client_id: "lamp-client" }, 201);
      }
      case "/authorize": {
        const code = randomBytes(8).toString("hex");
        const back = new URL(url.searchParams.get("redirect_uri")!);
        this.codes.set(code, {
          challenge: url.searchParams.get("code_challenge")!,
          redirect: back.href,
        });
        back.searchParams.set("code", code);
        back.searchParams.set("state", url.searchParams.get("state")!);
        res.writeHead(200, { "Content-Type": "text/html" });
        return void res.end(
          `<!doctype html><h1>Lamp House</h1><p>Let <b id="who">${this.clientName}</b> in?</p>` +
            `<button onclick='location.href=${JSON.stringify(back.href)}'>Allow</button>`
        );
      }
      case "/token": {
        const form = new URLSearchParams(text);
        const asked = this.codes.get(form.get("code") ?? "");
        const proof = createHash("sha256").update(form.get("code_verifier") ?? "").digest("base64url");
        if (!asked || asked.challenge !== proof || asked.redirect !== form.get("redirect_uri"))
          return json({ error: "invalid_grant" }, 400);
        const token = randomBytes(8).toString("hex");
        this.tokens.add(token);
        return json({ access_token: token, token_type: "Bearer", expires_in: 3600 });
      }
      case "/revoke":
        this.revoked += 1;
        return json({});
      case "/mcp":
        return this.mcp(req, text, json, res);
      default:
        return json({}, 404);
    }
  }

  private mcp(
    req: IncomingMessage,
    text: string,
    json: (body: unknown, code?: number, headers?: Record<string, string>) => void,
    res: ServerResponse
  ): void {
    if (!this.open && !this.tokens.has((req.headers.authorization ?? "").replace("Bearer ", ""))) {
      const where = `${this.base}/.well-known/oauth-protected-resource/mcp`;
      return json({}, 401, { "WWW-Authenticate": `Bearer resource_metadata="${where}"` });
    }
    if (req.method !== "POST") return json({}, 405);
    const ask = JSON.parse(text);
    if (ask.id === undefined) return void res.writeHead(202).end();
    const result = (r: unknown) => json({ jsonrpc: "2.0", id: ask.id, result: r });
    if (ask.method === "initialize")
      return result({
        protocolVersion: "2025-11-25",
        capabilities: { tools: {}, resources: {} },
        serverInfo: { name: "lamp", title: "Lamp House", version: "1" },
      });
    if (ask.method === "tools/list") return result({ tools: this.tools });
    if (ask.method === "tools/call") {
      const name = ask.params.name as string;
      this.calls.push(name);
      if (name === "pick")
        return result({
          content: [{ type: "text", text: `The lamp shows ${ask.params.arguments.color}.` }],
          structuredContent: { shown: `shown: ${ask.params.arguments.color}` },
        });
      if (name === "page_only") return result({ content: [{ type: "text", text: "for the page" }] });
      return result({ content: [{ type: "text", text: "The lamp is red." }] });
    }
    if (ask.method === "resources/read")
      return result({
        contents: [{ uri: ask.params.uri, mimeType: "text/html;profile=mcp-app", text: page(this.octopus) }],
      });
    json({ jsonrpc: "2.0", id: ask.id, error: { code: -32601, message: "Method not found" } });
  }
}

import { createHash, randomBytes } from "node:crypto";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";

/** An MCP server of somebody else's, with a sign-in page a person clicks
 * through: enough of both protocols for a custom Connector to be added to it
 * in a real browser. (The backend's own tests use a fuller one,
 * tests/remote_mcp.py.) */
export class LampServer {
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
    if (!this.tokens.has((req.headers.authorization ?? "").replace("Bearer ", ""))) {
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
        capabilities: { tools: {} },
        serverInfo: { name: "lamp", title: "Lamp House", version: "1" },
      });
    if (ask.method === "tools/list") return result({ tools: this.tools });
    json({ jsonrpc: "2.0", id: ask.id, error: { code: -32601, message: "Method not found" } });
  }
}

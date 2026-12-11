import { createHash, randomBytes } from "node:crypto";

import type { Page } from "@playwright/test";

import { E2E_ACCOUNTS_PORT, E2E_ACCOUNTS_WEB_PORT } from "../playwright.config";

/** What Octopus calls itself, and where its person's browser goes. */
const OCTOPUS = `http://localhost:${E2E_ACCOUNTS_WEB_PORT}`;
/** The same server without the dev server in front: the app's own calls come
 * from its servers, not from a browser. They carry what a tunnel adds, and
 * Octopus is told its own address nowhere else. */
const SERVER = `http://127.0.0.1:${E2E_ACCOUNTS_PORT}`;
const TUNNEL = { "X-Forwarded-Host": `localhost:${E2E_ACCOUNTS_WEB_PORT}`, "X-Forwarded-Proto": "http" };
const ADDRESS = `${OCTOPUS}/channels/mcp`;
/** Where this app is told the answer. Nothing listens there: the browser is
 * caught on its way. (Not a port browsers refuse outright, so a redirect that
 * comes too early is caught and read as well.) */
const CALLBACK = "http://localhost:49151/callback";

/** A client such as Claude or Gemini, as Octopus sees one: it registers itself,
 * sends its person to sign in, trades the code for a token and calls the tools
 * over HTTP (channels.md §5, §7). */
export class OutsideApp {
  private clientId = "";
  private verifier = "";
  private token = "";
  private readonly name: string;

  constructor(name: string) {
    this.name = name;
  }

  async register(): Promise<void> {
    const about = await this.json(
      await fetch(`${SERVER}/.well-known/oauth-protected-resource/channels/mcp`, {
        headers: TUNNEL,
      })
    );
    if (about.resource !== ADDRESS) throw new Error(`the address says it is ${about.resource}`);
    const client = await this.json(
      await fetch(`${SERVER}/oauth/register`, {
        method: "POST",
        headers: { ...TUNNEL, "Content-Type": "application/json" },
        body: JSON.stringify({
          client_name: this.name,
          redirect_uris: [CALLBACK],
          token_endpoint_auth_method: "none",
        }),
      })
    );
    this.clientId = client.client_id as string;
  }

  /** Where it sends its person's browser. */
  authorizeUrl(): string {
    this.verifier = randomBytes(36).toString("base64url");
    return `${OCTOPUS}/oauth/authorize?${new URLSearchParams({
      response_type: "code",
      client_id: this.clientId,
      redirect_uri: CALLBACK,
      code_challenge: createHash("sha256").update(this.verifier).digest("base64url"),
      code_challenge_method: "S256",
      state: "the-state",
      resource: ADDRESS,
    })}`;
  }

  /** The address its person is sent back to, once they have decided. */
  catchAnswer(page: Page): Promise<URL> {
    return new Promise((resolve) => {
      void page.route(`${CALLBACK}**`, async (route) => {
        await route.fulfill({ contentType: "text/html", body: "Back in the app." });
        resolve(new URL(route.request().url()));
      });
    });
  }

  async exchange(answer: URL): Promise<void> {
    if (answer.searchParams.get("state") !== "the-state") throw new Error(`wrong state: ${answer}`);
    const tokens = await this.json(
      await fetch(`${SERVER}/oauth/token`, {
        method: "POST",
        headers: TUNNEL,
        body: new URLSearchParams({
          grant_type: "authorization_code",
          code: answer.searchParams.get("code") ?? "",
          redirect_uri: CALLBACK,
          client_id: this.clientId,
          code_verifier: this.verifier,
          resource: ADDRESS,
        }),
      })
    );
    this.token = tokens.access_token as string;
  }

  /** Everything a tool said, as text. */
  async call(tool: string, args: Record<string, unknown> = {}): Promise<string> {
    const answer = await this.json(
      await this.post("tools/call", { name: tool, arguments: args })
    );
    const result = answer.result as
      | { isError?: boolean; content: { type: string; text?: string }[] }
      | undefined;
    if (!result) throw new Error(`${tool}: ${JSON.stringify(answer)}`);
    const text = result.content.map((c) => c.text ?? `[${c.type}]`).join("\n");
    if (result.isError) throw new Error(`${tool}: ${text}`);
    return text;
  }

  /** What the address answers this app's token now. */
  async status(): Promise<number> {
    return (await this.post("tools/list", {})).status;
  }

  private post(method: string, params: object): Promise<Response> {
    return fetch(`${SERVER}/channels/mcp`, {
      method: "POST",
      headers: {
        ...TUNNEL,
        "Content-Type": "application/json",
        Accept: "application/json, text/event-stream",
        Authorization: `Bearer ${this.token}`,
      },
      body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }),
    });
  }

  private async json(res: Response): Promise<Record<string, unknown>> {
    const body = await res.text();
    if (!res.ok) throw new Error(`${res.url}: HTTP ${res.status} ${body}`);
    return JSON.parse(body) as Record<string, unknown>;
  }
}

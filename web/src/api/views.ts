/** A Plugin's page in a conversation (mcp-apps-host.md §6, §7): what the
 * browser asks Octopus for on a page's behalf. */

const API = window.location.origin;

/** Where a page belongs: placed under the call it came with. */
export interface PluginViewInfo {
  id: string;
  /** Whose pages these are, opaque: what a once-only consent is kept against.
   * Nothing here asks which kind of provider it is (plugins.md §6). */
  source: string;
  /** Its provider's name, drawn by Octopus above the page. */
  from: string | null;
  tool: string;
  tool_name: string;
  arguments: Record<string, unknown>;
  tool_use_id: string | null;
  height: number | null;
  created_at: string;
}

/** Everything a page needs to be drawn. */
export interface OpenedView extends PluginViewInfo {
  frame_url: string;
  html: string;
  /** The frame's Permissions Policy (its `allow` attribute). */
  allow: string;
  /** The same grant as the page is told it (`McpUiHostCapabilities.sandbox`). */
  sandbox: PageSandbox;
  prefers_border: boolean;
  result: Record<string, unknown>;
  /** Whether its person is asked before a page of this provider first shows. */
  asks_first: boolean;
  tool_info: { name: string; title?: string | null; description?: string | null; inputSchema: unknown };
  trust: { pages?: boolean; send?: boolean };
}

/** What a page's frame was given, in the standard's shape: permissions keyed
 * by name (`{ camera: {} }`), and the CSP sources it may reach. */
export interface PageSandbox {
  permissions: Partial<Record<"camera" | "microphone" | "geolocation" | "clipboardWrite", Record<string, never>>>;
  csp: Partial<Record<"connectDomains" | "resourceDomains" | "frameDomains" | "baseUriDomains", string[]>>;
}

export class ViewRefused extends Error {
  readonly status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

function headers(token: string): HeadersInit {
  return { "Content-Type": "application/json", Authorization: `Bearer ${token}` };
}

async function answer<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new ViewRefused(
      body && typeof body.detail === "string" ? body.detail : `HTTP ${res.status}`,
      res.status
    );
  }
  return (res.status === 204 || res.status === 202 ? undefined : res.json()) as Promise<T>;
}

export async function fetchViews(token: string, sessionId: string): Promise<PluginViewInfo[]> {
  return answer(await fetch(`${API}/api/sessions/${sessionId}/views`, { headers: headers(token) }));
}

export async function openView(token: string, id: string): Promise<OpenedView> {
  return answer(await fetch(`${API}/api/views/${id}`, { headers: headers(token) }));
}

export async function callViewTool(
  token: string,
  id: string,
  name: string,
  args: Record<string, unknown>
): Promise<unknown> {
  return answer(
    await fetch(`${API}/api/views/${id}/tools`, {
      method: "POST",
      headers: headers(token),
      body: JSON.stringify({ name, arguments: args }),
    })
  );
}

export async function readViewResource(token: string, id: string, uri: string): Promise<unknown> {
  return answer(
    await fetch(`${API}/api/views/${id}/resources`, {
      method: "POST",
      headers: headers(token),
      body: JSON.stringify({ uri }),
    })
  );
}

export async function tellView(
  token: string,
  id: string,
  said: { height?: number; model_context?: Record<string, unknown> }
): Promise<void> {
  return answer(
    await fetch(`${API}/api/views/${id}`, {
      method: "PUT",
      headers: headers(token),
      body: JSON.stringify(said),
    })
  );
}

export async function sendViewMessage(token: string, id: string, content: unknown[]): Promise<void> {
  return answer(
    await fetch(`${API}/api/views/${id}/message`, {
      method: "POST",
      headers: headers(token),
      body: JSON.stringify({ content }),
    })
  );
}

/** What this view's provider's pages may do unasked: set from one of them, and
 * kept by the provider for all of its pages. */
export async function setViewTrust(
  token: string,
  id: string,
  trust: { pages: boolean; send: boolean }
): Promise<{ pages: boolean; send: boolean }> {
  return answer(
    await fetch(`${API}/api/views/${id}/trust`, {
      method: "PUT",
      headers: headers(token),
      body: JSON.stringify(trust),
    })
  );
}

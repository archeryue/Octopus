/** Typed fetch wrappers for the /api/connectors routes (connectors.md §5.5).
 *
 * Installations are global; enablement is agent-scoped. The OAuth install is
 * a popup + status-poll flow (the callback lands on the server, not here). */

import type {
  AppConnectorsResponse,
  ConnectorCatalogEntry,
  ConnectorInstallationInfo,
  ConnectorOAuthClientInfo,
  ConnectorOAuthStartResponse,
  ConnectorOAuthStatusResponse,
  McpConnectorAddRequest,
  McpConnectorAddResponse,
  McpConnectorSignInRequest,
  McpConnectorTools,
  UpdateConnectorRequest,
} from ".";

const API = window.location.origin;

function authHeaders(token: string): HeadersInit {
  return { "Content-Type": "application/json", Authorization: `Bearer ${token}` };
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    const detail =
      body && typeof body.detail === "string" ? body.detail : `HTTP ${res.status}`;
    throw new Error(detail);
  }
  return res.json() as Promise<T>;
}

export async function fetchCatalog(token: string): Promise<ConnectorCatalogEntry[]> {
  return json(
    await fetch(`${API}/api/connectors/catalog`, { headers: authHeaders(token) })
  );
}

export async function fetchInstallations(
  token: string
): Promise<ConnectorInstallationInfo[]> {
  return json(await fetch(`${API}/api/connectors`, { headers: authHeaders(token) }));
}

export async function startConnectorOAuth(
  token: string,
  kind: string,
  label?: string
): Promise<ConnectorOAuthStartResponse> {
  return json(
    await fetch(`${API}/api/connectors/oauth/start`, {
      method: "POST",
      headers: authHeaders(token),
      body: JSON.stringify({ kind, label: label ?? null }),
    })
  );
}

export async function pollConnectorOAuth(
  token: string,
  loginId: string
): Promise<ConnectorOAuthStatusResponse> {
  return json(
    await fetch(`${API}/api/connectors/oauth/status/${loginId}`, {
      headers: authHeaders(token),
    })
  );
}

export async function cancelConnectorOAuth(
  token: string,
  loginId: string
): Promise<void> {
  await fetch(`${API}/api/connectors/oauth/cancel`, {
    method: "POST",
    headers: authHeaders(token),
    body: JSON.stringify({ login_id: loginId }),
  }).catch(() => {});
}

/** Connect a kind that takes typed credentials (`auth: "fields"`). The server
 * checks them against the service before it stores them. */
export async function installFieldsConnector(
  token: string,
  kind: string,
  fields: Record<string, string>,
  label?: string
): Promise<ConnectorInstallationInfo> {
  return json(
    await fetch(`${API}/api/connectors/install`, {
      method: "POST",
      headers: authHeaders(token),
      body: JSON.stringify({ kind, fields, label: label || null }),
    })
  );
}

/** An installation's non-secret values, to prefill the replace form. */
export async function fetchConnectorFields(
  token: string,
  id: string
): Promise<Record<string, string>> {
  const r = await json<{ fields: Record<string, string> }>(
    await fetch(`${API}/api/connectors/${id}/fields`, { headers: authHeaders(token) })
  );
  return r.fields;
}

/** Replace an installation's values. A field left empty keeps what is stored —
 * which is how a secret is kept without ever being sent back to the form. */
export async function updateConnectorFields(
  token: string,
  id: string,
  fields: Record<string, string>
): Promise<ConnectorInstallationInfo> {
  return json(
    await fetch(`${API}/api/connectors/${id}/fields`, {
      method: "PUT",
      headers: authHeaders(token),
      body: JSON.stringify({ fields }),
    })
  );
}

/** The installations an application may run actions of. */
export async function fetchAppConnectors(token: string, appId: string): Promise<string[]> {
  const r = await json<AppConnectorsResponse>(
    await fetch(`${API}/api/applications/${appId}/connectors`, {
      headers: authHeaders(token),
    })
  );
  return r.installation_ids;
}

export async function setAppConnectors(
  token: string,
  appId: string,
  installationIds: string[]
): Promise<string[]> {
  const r = await json<AppConnectorsResponse>(
    await fetch(`${API}/api/applications/${appId}/connectors`, {
      method: "PUT",
      headers: authHeaders(token),
      body: JSON.stringify({ installation_ids: installationIds }),
    })
  );
  return r.installation_ids;
}

export async function updateInstallation(
  token: string,
  id: string,
  body: UpdateConnectorRequest
): Promise<ConnectorInstallationInfo> {
  return json(
    await fetch(`${API}/api/connectors/${id}`, {
      method: "PATCH",
      headers: authHeaders(token),
      body: JSON.stringify(body),
    })
  );
}

/** Disconnect. Resolves to whether the provider withdrew the grant: `false`
 * means the user should also remove the access in their provider account,
 * `null` that this kind has no revocation endpoint (or it was already gone). */
export async function deleteInstallation(token: string, id: string): Promise<boolean | null> {
  const res = await fetch(`${API}/api/connectors/${id}`, {
    method: "DELETE",
    headers: authHeaders(token),
  });
  if (res.status === 404) return null;
  if (!res.ok) {
    const detail = (await res.json().catch(() => null)) as { detail?: unknown } | null;
    throw new Error(typeof detail?.detail === "string" ? detail.detail : `HTTP ${res.status}`);
  }
  const body = (await res.json()) as { revoked: boolean | null };
  return body.revoked;
}

export async function getOAuthClient(
  token: string,
  kind: string
): Promise<ConnectorOAuthClientInfo> {
  return json(
    await fetch(`${API}/api/connectors/${kind}/oauth-client`, {
      headers: authHeaders(token),
    })
  );
}

export async function setOAuthClient(
  token: string,
  kind: string,
  clientId: string,
  clientSecret: string
): Promise<ConnectorOAuthClientInfo> {
  return json(
    await fetch(`${API}/api/connectors/${kind}/oauth-client`, {
      method: "PUT",
      headers: authHeaders(token),
      body: JSON.stringify({ client_id: clientId, client_secret: clientSecret }),
    })
  );
}

/** Wait for the person to come back from a sign-in they were sent to. Resolves
 * to the installation, or to null when `live` says nobody is waiting any more;
 * rejects, in words for them, when it failed or took too long. */
export async function awaitConnectorOAuth(
  token: string,
  loginId: string,
  live: () => boolean
): Promise<string | null> {
  const deadline = Date.now() + 5 * 60 * 1000;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 1500));
    if (!live()) return null;
    const st = await pollConnectorOAuth(token, loginId).catch(() => null);
    if (!live()) return null;
    if (st?.status === "success") return st.installation_id ?? null;
    if (st?.status === "error" || st?.status === "cancelled") {
      throw new Error(st.message || "Sign-in failed.");
    }
  }
  throw new Error("Timed out waiting for sign-in.");
}

/** Add a custom Connector: an MCP server, by its address. The answer says what
 * happens next — connected, a sign-in to go to, or what it needs first. */
export async function addMcpConnector(
  token: string,
  body: McpConnectorAddRequest
): Promise<McpConnectorAddResponse> {
  return json(
    await fetch(`${API}/api/connectors/mcp`, {
      method: "POST",
      headers: authHeaders(token),
      body: JSON.stringify(body),
    })
  );
}

/** Sign an existing custom Connector in again. */
export async function signInMcpConnector(
  token: string,
  id: string,
  body: McpConnectorSignInRequest
): Promise<McpConnectorAddResponse> {
  return json(
    await fetch(`${API}/api/connectors/${id}/mcp/sign-in`, {
      method: "POST",
      headers: authHeaders(token),
      body: JSON.stringify(body),
    })
  );
}

export async function fetchMcpTools(token: string, id: string): Promise<McpConnectorTools> {
  return json(
    await fetch(`${API}/api/connectors/${id}/mcp/tools`, { headers: authHeaders(token) })
  );
}

/** Ask the server for its tools now. */
export async function checkMcpTools(token: string, id: string): Promise<McpConnectorTools> {
  return json(
    await fetch(`${API}/api/connectors/${id}/mcp/check`, {
      method: "POST",
      headers: authHeaders(token),
    })
  );
}

export async function setMcpToolsOff(
  token: string,
  id: string,
  off: string[]
): Promise<ConnectorInstallationInfo> {
  return json(
    await fetch(`${API}/api/connectors/${id}/mcp/tools`, {
      method: "PUT",
      headers: authHeaders(token),
      body: JSON.stringify({ off }),
    })
  );
}

export async function fetchAgentConnectors(
  token: string,
  agentId: string
): Promise<string[]> {
  const r = await json<{ installation_ids: string[] }>(
    await fetch(`${API}/api/agents/${agentId}/connectors`, {
      headers: authHeaders(token),
    })
  );
  return r.installation_ids;
}

export async function toggleAgentConnector(
  token: string,
  agentId: string,
  installationId: string,
  enabled: boolean
): Promise<void> {
  const res = await fetch(
    `${API}/api/agents/${agentId}/connectors/${installationId}`,
    {
      method: "PATCH",
      headers: authHeaders(token),
      body: JSON.stringify({ enabled }),
    }
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
}

/**
 * A Connector's tool call, as a person reads it (interaction-review.md §2.7):
 * the model sees `mcp__lamp_house_61f866__pick` — the installation's key (its
 * kind or server slug, then the first six of its id) and the tool — and the
 * person sees "Lamp House · pick". The key's shape is the server's
 * (`ConnectorBase.mcp_key`, `RemoteConnector.mcp_key`).
 */

import type { ConnectorCatalogEntry, ConnectorInstallationInfo } from "../api";

// The key never holds `__` (kinds and slugs are single-underscore words), which
// keeps `mcp__apps__<app>__<tool>` — an app's tool, not a Connector's — out.
const CONNECTOR_TOOL = /^mcp__([a-z0-9]+(?:_[a-z0-9]+)*?)_([0-9a-f]{6})__(.+)$/;

export interface ConnectorTool {
  /** The first six of the installation's id. */
  idPrefix: string;
  /** The kind, or a custom server's slug. */
  key: string;
  tool: string;
}

export function connectorTool(name: string | undefined | null): ConnectorTool | null {
  const m = name ? CONNECTOR_TOOL.exec(name) : null;
  return m ? { key: m[1], idPrefix: m[2], tool: m[3] } : null;
}

/** "Lamp House · pick": a custom Connector by its own name, a built-in one by
 *  its kind's (a GitHub sign-in's label is the account, not the service). One
 *  disconnected since is named from its key. */
export function connectorToolLabel(
  call: ConnectorTool,
  installations: readonly ConnectorInstallationInfo[],
  catalog: readonly ConnectorCatalogEntry[]
): string {
  const inst = installations.find((i) => i.id.startsWith(call.idPrefix));
  const name = inst
    ? inst.server
      ? inst.label
      : (catalog.find((c) => c.kind === inst.kind)?.display_name ??
        inst.kind.charAt(0).toUpperCase() + inst.kind.slice(1))
    : call.key.replace(/_/g, " ");
  return `${name} · ${call.tool.replace(/_/g, " ")}`;
}

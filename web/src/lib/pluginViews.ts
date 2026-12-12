/**
 * Which call a page belongs to (mcp-apps-host.md §4).
 *
 * First, a call whose own result names the view: an Application's page comes
 * from `octox apps call`, a shell command, whose answer carries the view's id
 * (plugins.md §3). Then Claude Code, which names its MCP call when it makes it,
 * so a view can carry the tool-use id. The other CLIs make one MCP call at a
 * time in the order they report them, so the rest are matched in order: the
 * oldest view not yet placed goes under the oldest call of the same tool and
 * the same arguments. Pure, so the rule is tested on its own.
 */

import type { PluginViewInfo } from "../api/views";
import type { Message } from "../stores/sessionStore";

const cache = new WeakMap<Message[], WeakMap<PluginViewInfo[], Map<string, PluginViewInfo>>>();

function same(a: unknown, b: unknown): boolean {
  return JSON.stringify(sorted(a)) === JSON.stringify(sorted(b));
}

function sorted(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(sorted);
  if (v && typeof v === "object") {
    return Object.fromEntries(
      Object.keys(v as object)
        .sort()
        .map((k) => [k, sorted((v as Record<string, unknown>)[k])])
    );
  }
  return v;
}

/** Which call's result names which view: `"view": "<id>"` in its answer. */
function namedByResults(messages: Message[]): Map<string, string> {
  const out = new Map<string, string>();
  for (const m of messages) {
    if (m.type !== "tool_result" || !m.tool_use_id || typeof m.content !== "string") continue;
    for (const hit of m.content.matchAll(/"view":\s*"([0-9a-f]{16})"/g)) out.set(hit[1], m.tool_use_id);
  }
  return out;
}

export function viewsByCall(messages: Message[], views: PluginViewInfo[]): Map<string, PluginViewInfo> {
  let byViews = cache.get(messages);
  const hit = byViews?.get(views);
  if (hit) return hit;
  const placed = new Map<string, PluginViewInfo>();
  const named = namedByResults(messages);
  const waiting: PluginViewInfo[] = [];
  for (const v of [...views].sort((a, b) => a.created_at.localeCompare(b.created_at))) {
    const call = named.get(v.id);
    if (call) placed.set(call, v);
    else if (v.tool_use_id) placed.set(v.tool_use_id, v);
    else waiting.push(v);
  }
  for (const m of messages) {
    if (m.type !== "tool_use" || !m.tool_use_id || placed.has(m.tool_use_id)) continue;
    const i = waiting.findIndex((v) => v.tool_name === m.tool_name && same(v.arguments, m.tool_input ?? {}));
    if (i >= 0) placed.set(m.tool_use_id, waiting.splice(i, 1)[0]);
  }
  if (!byViews) {
    byViews = new WeakMap();
    cache.set(messages, byViews);
  }
  byViews.set(views, placed);
  return placed;
}

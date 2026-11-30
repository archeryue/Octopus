/**
 * Where a file the viewer shows comes from (apps-in-the-conversation.md §3.2).
 *
 * Every source answers the same two questions — its *meta* (kind, type, size,
 * name) and its *bytes* — so the viewer's renderers never learn which one they
 * are drawing. The token rides in the query string because an `<img src>` or
 * an `<iframe src>` cannot carry an Authorization header; the server admits it
 * there as it does the header.
 */

export type ViewerSource =
  /** A file in the session's working directory (`/showme`). */
  | { kind: "workspace"; sessionId: string; path: string }
  /** A file the user sent with a message. */
  | { kind: "attachment"; sessionId: string; attachmentId: string };

export interface ViewerUrls {
  meta: string;
  /** Shown when the type is safe to show (`FileMeta.inline`), else saved. */
  bytes: string;
  /** Always saved — the download button. */
  download: string;
}

function base(source: ViewerSource): { path: string; query: URLSearchParams } {
  const sid = encodeURIComponent(source.sessionId);
  switch (source.kind) {
    case "workspace":
      return {
        path: `/api/sessions/${sid}/files`,
        query: new URLSearchParams({ path: source.path }),
      };
    case "attachment":
      return {
        path: `/api/sessions/${sid}/attachments/${encodeURIComponent(source.attachmentId)}`,
        query: new URLSearchParams(),
      };
  }
}

export function viewerUrls(source: ViewerSource, token: string, origin = window.location.origin): ViewerUrls {
  const { path, query } = base(source);
  const qs = (extra: Record<string, string>) => {
    const q = new URLSearchParams(query);
    for (const [k, v] of Object.entries(extra)) q.set(k, v);
    q.set("token", token);
    return `?${q.toString()}`;
  };
  return {
    meta: `${origin}${path}/meta${qs({})}`,
    bytes: `${origin}${path}${qs({})}`,
    download: `${origin}${path}${qs({ download: "1" })}`,
  };
}

/** Identity of a source — equal keys are the same file. */
export function sourceKey(source: ViewerSource): string {
  switch (source.kind) {
    case "workspace":
      return `workspace:${source.sessionId}:${source.path}`;
    case "attachment":
      return `attachment:${source.sessionId}:${source.attachmentId}`;
  }
}

/** The name to show before the meta has arrived. */
export function provisionalName(source: ViewerSource): string {
  if (source.kind === "workspace") return source.path.split("/").pop() || source.path;
  return "";
}

/**
 * Where `current` sits in `siblings`, and the source a step of `delta` lands
 * on. Steps stop at the ends rather than wrap: "2 of 5" then "1 of 5" then
 * nothing is what an arrow key in a gallery means, and a wrap from the last
 * file to the first reads as the viewer having lost its place.
 */
export function step(
  siblings: readonly ViewerSource[],
  current: ViewerSource,
  delta: number
): ViewerSource | null {
  const at = siblings.findIndex((s) => sourceKey(s) === sourceKey(current));
  if (at < 0) return null;
  const next = at + delta;
  return next >= 0 && next < siblings.length ? siblings[next] : null;
}

export function position(siblings: readonly ViewerSource[], current: ViewerSource): number {
  return siblings.findIndex((s) => sourceKey(s) === sourceKey(current));
}

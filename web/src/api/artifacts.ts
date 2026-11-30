/** Typed fetch wrappers for `/api/artifacts` (apps-in-the-conversation.md §6).
 * The browsing is the bundled Artifacts app's; the SPA only saves one. */

import type { ArtifactPublished } from ".";

const API = window.location.origin;

/** "Save as artifact" on a working-directory file the viewer opened
 * (`origin=user`). Answers the artifact and its link in the Artifacts app —
 * null when that app is archived. */
export async function saveArtifact(
  token: string,
  sessionId: string,
  path: string
): Promise<ArtifactPublished> {
  const res = await fetch(`${API}/api/artifacts`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify({ session_id: sessionId, path }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new Error(
      body && typeof body.detail === "string" ? body.detail : `HTTP ${res.status}`
    );
  }
  return res.json() as Promise<ArtifactPublished>;
}

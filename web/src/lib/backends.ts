/** What the server says about each harness backend (`GET /api/backends`):
 * its name and how it signs in. Kept here so no component names a backend
 * itself — a backend added to the harness is named, picked and signed in to
 * without a frontend change (antigravity-backend.md §6). */

/** How a backend signs in, when it has an in-app sign-in. */
export interface BackendSignIn {
  /** `oauth_redirect`: open a link, paste back the code (Claude, Antigravity).
   * `device_code`: open a link, enter a one-time code there (Codex). */
  method: "oauth_redirect" | "device_code";
  /** Whose account: "Anthropic", "ChatGPT", "Google". */
  with: string;
  /** What the sign-in leaves: a secret Octopus keeps encrypted, or a
   * directory on the server the CLI keeps its own token in. */
  keeps: "secret" | "directory";
}

/** A backend's display name, or its kind when the server has not said. */
export function backendLabel(display: Record<string, string>, kind: string): string {
  return display[kind] ?? kind;
}

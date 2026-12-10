import { fetchChannels } from "../api/channels";
import { useSessionStore } from "../stores/sessionStore";

/** Read the Channels again: on mount, after an edit here, and when the server
 * says they changed (`channels_changed`), which an app signing in from
 * somewhere else does. The sidebar row and the page both read the store. */
export async function refreshChannels(): Promise<void> {
  const { token, setChannels } = useSessionStore.getState();
  if (!token) return;
  try {
    setChannels(await fetchChannels(token));
  } catch {
    // The list stays as it was; the next change or visit reads it again.
  }
}

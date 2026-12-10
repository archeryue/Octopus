/** What the address asks for when Octopus is opened from outside
 * (channels.md §5, §7): `?allow=<id>` is an app asking to be let in, and
 * `?session=<id>` is the conversation an answer links to. */
export function pageLink(name: "allow" | "session"): string | null {
  return new URLSearchParams(window.location.search).get(name) || null;
}

/** Once it has been acted on, so a reload does not act on it again. */
export function clearPageLink(name: "allow" | "session"): void {
  const url = new URL(window.location.href);
  url.searchParams.delete(name);
  window.history.replaceState(window.history.state, "", url);
}

/** What the address asks for when Octopus is opened from outside
 * (channels.md §5, §7): `?allow=<id>` is an app asking to be let in,
 * `?session=<id>` is the conversation an answer links to, and `?view=<page>`
 * a page a notification opens — the Engines or Connectors page where a sign-in
 * is renewed (durable-sign-ins.md §4). */
export function pageLink(name: "allow" | "session" | "view"): string | null {
  return new URLSearchParams(window.location.search).get(name) || null;
}

/** Once it has been acted on, so a reload does not act on it again. */
export function clearPageLink(name: "allow" | "session" | "view"): void {
  const url = new URL(window.location.href);
  url.searchParams.delete(name);
  window.history.replaceState(window.history.state, "", url);
}

/** The manage page a `?view=` names, or null for one Octopus does not have.
 *  The person's words ("engines") map to the store's views. */
export function viewOf(value: string | null): "harness" | "connectors" | null {
  if (value === "engines") return "harness";
  if (value === "connectors") return "connectors";
  return null;
}

/** The `?view=` of an address inside Octopus, for a notification tapped while
 *  Octopus is already open (`octopus:open-page`). */
export function viewOfUrl(url: string): "harness" | "connectors" | null {
  try {
    return viewOf(new URL(url, window.location.origin).searchParams.get("view"));
  } catch {
    return null;
  }
}

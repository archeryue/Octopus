import { useSyncExternalStore } from "react";

/** The layout breakpoint below which Octopus is laid out for a phone:
 *  Tailwind's `md`, the same one the CSS uses (mobile.md §1). */
const NARROW = "(max-width: 767px)";

function subscribe(onChange: () => void): () => void {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return () => {};
  const mq = window.matchMedia(NARROW);
  mq.addEventListener("change", onChange);
  return () => mq.removeEventListener("change", onChange);
}

function narrowNow(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function" && window.matchMedia(NARROW).matches;
}

/** Whether the screen is phone-narrow, kept current as it changes. For what
 *  must be in one place or another (a control drawn once), not for styling,
 *  which is the CSS's. */
export function useNarrow(): boolean {
  return useSyncExternalStore(subscribe, narrowNow, () => false);
}

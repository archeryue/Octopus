/** iOS zooms the whole page in when a field under 16px takes the focus, and
 *  does not zoom back out when the keyboard goes: the page is left magnified,
 *  cut off on the right with a blank band beneath, until the person pinches
 *  it back (2026-12-14, IMG_2072). Octopus's own fields are 16px on a phone
 *  (mobile.md §2), but an app in the side panel is drawn inside this page and
 *  brings its own — Sapphire's editor is 15px — and any app may.
 *
 *  `maximum-scale=1` stops that automatic zoom. On iOS it no longer stops the
 *  person's own pinch (Safari has ignored scale limits for user gestures
 *  since iOS 10, for accessibility), so nothing is taken away there. Android
 *  does honour it against pinching, and never auto-zoomed for a keyboard, so
 *  it is added on iOS only. */

/** iPhone, iPod, and an iPad — which reports itself as a Mac with touch. */
export function isIOS(nav: Pick<Navigator, "userAgent" | "maxTouchPoints"> = navigator): boolean {
  if (/iPhone|iPad|iPod/.test(nav.userAgent)) return true;
  return /Macintosh/.test(nav.userAgent) && nav.maxTouchPoints > 1;
}

/** The viewport content with `maximum-scale=1` in place of any it had. */
export function withoutAutoZoom(content: string): string {
  const parts = content
    .split(",")
    .map((p) => p.trim())
    .filter((p) => p && !/^maximum-scale\s*=/.test(p));
  return [...parts, "maximum-scale=1"].join(", ");
}

export function preventAutoZoom(
  doc: Document = document,
  nav: Pick<Navigator, "userAgent" | "maxTouchPoints"> = navigator,
): void {
  if (!isIOS(nav)) return;
  const meta = doc.querySelector<HTMLMetaElement>('meta[name="viewport"]');
  if (!meta) return;
  meta.content = withoutAutoZoom(meta.content);
}

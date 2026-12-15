import { useEffect } from "react";

/** Drives `--app-h` and `--app-top` — how tall the app is and where it starts.
 *
 * What this exists for: on iOS the *layout* viewport does not shrink when the
 * software keyboard (or the form-assistant bar an external keyboard brings)
 * covers part of the screen, so an absolutely-positioned root keeps its full
 * height and the composer ends up underneath the keyboard.
 *
 * The rule is deliberately NOT "the app is as tall as the visual viewport".
 * Visual-viewport height is only trustworthy while something is being typed
 * into: once the keyboard animates away iOS can leave a stale, smaller height
 * behind, and an app sized from it stops short of the bottom of the screen —
 * a band of dead page under the composer, which is exactly the bug this
 * replaces. So:
 *
 *   - **not editing** → the app is `innerHeight` tall, starting at 0. No
 *     keyboard can be up, so there is nothing to subtract, whatever the
 *     visual viewport currently claims.
 *   - **editing** → follow the visual viewport exactly (height + offset),
 *     which is what keeps the composer above the keyboard.
 *
 * Syncs are re-run a few times after focus and orientation changes, because
 * the measurement that matters is the one at the END of the keyboard
 * animation and iOS does not reliably send a resize then.
 *
 * The other half of the keyboard: to bring a field above it, iOS scrolls the
 * whole *document*, and on a home-screen install it does not always scroll it
 * back when the keyboard goes. The app is absolutely positioned, so a page
 * left scrolled shows the app shifted up under the status bar and a blank
 * band beneath it, until the app is restarted (2026-12-14, IMG_2071). So once
 * no keyboard can be up, the document is put back at the top. That includes a
 * field inside a frame — an app in the side panel — whose focus and taps the
 * page never sees: there the visual viewport says whether a keyboard is up.
 */

/** Below this much missing height, no keyboard is up (a keyboard is ≥ ~250px;
 *  the form-assistant bar alone is ~45px and moves nothing). */
const KEYBOARD_MIN = 120;
export function useViewportHeight() {
  useEffect(() => {
    const root = document.documentElement;
    const vv = window.visualViewport;
    let timers: number[] = [];

    const isEditing = () => {
      const el = document.activeElement as HTMLElement | null;
      if (!el) return false;
      return (
        el.tagName === "INPUT" ||
        el.tagName === "TEXTAREA" ||
        el.tagName === "SELECT" ||
        el.isContentEditable
      );
    };

    /** Whether a keyboard may be up for a field this page cannot see into.
     *  The visual viewport's height is in zoomed pixels, so it is scaled back
     *  before it is compared with the window's. */
    const keyboardInFrame = () => {
      const el = document.activeElement as HTMLElement | null;
      if (el?.tagName !== "IFRAME" || vv == null) return false;
      return window.innerHeight - vv.height * (vv.scale || 1) > KEYBOARD_MIN;
    };

    /** The person has pinched the page larger: panning it moves the document,
     *  and that is theirs, not a scroll iOS forgot to undo. */
    const zoomedIn = () => vv != null && (vv.scale || 1) > 1.01;

    /** Put the document back at the top, where the app is laid out. */
    function unscroll() {
      const scroller = document.scrollingElement ?? document.documentElement;
      if (window.scrollY !== 0 || scroller.scrollTop !== 0) {
        window.scrollTo(0, 0);
        scroller.scrollTop = 0;
      }
      if (document.body.scrollTop !== 0) document.body.scrollTop = 0;
    }

    function sync() {
      const editing = vv != null && isEditing();
      const height = editing ? vv!.height : window.innerHeight;
      const top = editing ? vv!.offsetTop : 0;
      root.style.setProperty("--app-h", `${height}px`);
      root.style.setProperty("--app-top", `${top}px`);
      if (!editing && !keyboardInFrame() && !zoomedIn()) unscroll();
    }

    /** Sync now, then again as the keyboard finishes moving. */
    function syncSettling() {
      sync();
      timers.forEach((t) => clearTimeout(t));
      timers = [120, 320, 650].map((ms) => window.setTimeout(sync, ms));
    }

    sync();
    vv?.addEventListener("resize", sync);
    vv?.addEventListener("scroll", sync);
    window.addEventListener("resize", sync);
    window.addEventListener("orientationchange", syncSettling);
    window.addEventListener("focusin", syncSettling);
    window.addEventListener("focusout", syncSettling);
    window.addEventListener("pageshow", syncSettling);
    // The page left scrolled, and coming back from a frame's field: neither
    // sends this page a focus or a touch of its own.
    window.addEventListener("scroll", sync, { passive: true });
    window.addEventListener("focus", syncSettling);
    // Last resort for the case no event covers: the keyboard dismissed while
    // the field kept focus, leaving a stale height nothing corrects. The next
    // tap anywhere re-measures, so the page heals itself instead of staying
    // short until reload.
    window.addEventListener("touchend", syncSettling, { passive: true });

    return () => {
      timers.forEach((t) => clearTimeout(t));
      vv?.removeEventListener("resize", sync);
      vv?.removeEventListener("scroll", sync);
      window.removeEventListener("resize", sync);
      window.removeEventListener("orientationchange", syncSettling);
      window.removeEventListener("focusin", syncSettling);
      window.removeEventListener("focusout", syncSettling);
      window.removeEventListener("pageshow", syncSettling);
      window.removeEventListener("scroll", sync);
      window.removeEventListener("focus", syncSettling);
      window.removeEventListener("touchend", syncSettling);
    };
  }, []);
}

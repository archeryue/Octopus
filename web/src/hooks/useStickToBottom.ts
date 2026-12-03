import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import type { VirtuosoHandle } from "react-virtuoso";

import {
  initialStick,
  stickReduce,
  type StickEvent,
  type StickState,
} from "../lib/stickToBottom";

/** How long after a wheel or key event the reader's gesture still counts. */
const WHEEL_KEY_QUIET_MS = 250;
/** How long scroll must be quiet after a touch ends — iOS keeps scrolling with
 * momentum after the finger lifts (chat-scroll.md §3.2). */
const MOMENTUM_QUIET_MS = 150;

const SCROLL_KEYS = new Set([
  "PageUp", "PageDown", "ArrowUp", "ArrowDown", "Home", "End", " ",
]);

export interface StickToBottom {
  /** Pass to Virtuoso's `scrollerRef`. */
  scrollerRef: (el: HTMLElement | Window | null) => void;
  /** Attach to Virtuoso's item list (its `List` component). Its height is
   * the list's total height *as rendered*. Not `totalListHeightChanged`:
   * Virtuoso reports a new total before its spacers are in the DOM, so the
   * gap read there is the old one — 0 — and the view is left a row short
   * until something else moves (chat-scroll.md §3.3). */
  listRef: (el: HTMLElement | null) => void;
  /** Attach to the footer's root element (streamed text grows there). */
  footerRef: (el: HTMLElement | null) => void;
  /** Attach to the header's root element. It sits above the list, so when it
   * changes height ("Loading…" becoming a button) everything below moves. */
  headerRef: (el: HTMLElement | null) => void;
  stuck: boolean;
  /** The view has reached the bottom since the session opened. */
  settled: boolean;
  unseen: number;
  /** The reader sent a message, or pressed "Latest". */
  jumpToLatest: () => void;
}

/**
 * Keep a chat anchored to its newest message while the reader is there
 * (docs/plans/chat-scroll.md §3). The decision is `stickReduce`; this hook
 * feeds it the DOM's events and does what it says.
 */
export function useStickToBottom(
  sessionId: string | null,
  newest: unknown,
  list: RefObject<VirtuosoHandle | null>
): StickToBottom {
  const scroller = useRef<HTMLElement | null>(null);
  const state = useRef<StickState>(initialStick);
  const [view, setView] = useState({ stuck: true, settled: false, unseen: 0 });

  // Intent: is the reader's own input in progress?
  const pointerDown = useRef(false);
  const touching = useRef(false);
  const intentUntil = useRef(0);
  const quietTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  const gap = () => {
    const el = scroller.current;
    return el ? Math.max(0, el.scrollHeight - el.scrollTop - el.clientHeight) : 0;
  };

  // To the bottom *through the list*, never by writing `scrollTop`: Virtuoso
  // keeps its own account of the scroll position, and on iOS WebKit it holds
  // the correction for measured-vs-estimated heights in an offset it applies
  // itself. A `scrollTop` written underneath it disagrees with that account
  // and is put back — on an iPhone a long session opened 15,000px short of
  // its end, the two writers trading the position every frame
  // (chat-scroll.md §3.5).
  //
  // Far from the end, to the last item: that makes Virtuoso render and
  // measure it, and aligned to its end it includes the footer. Within a
  // screen of the end the last item is rendered and the gap is a measured
  // distance, so it is closed by exactly that: aiming at an item lands where
  // Virtuoso's sum of item heights says, a few px off a fractional layout.
  const toBottom = useCallback(() => {
    const el = scroller.current;
    if (!el) return;
    const handle = list.current;
    if (!handle) {
      el.scrollTop = el.scrollHeight;
      return;
    }
    const remaining = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (remaining > el.clientHeight) {
      handle.scrollToIndex({ index: "LAST", align: "end", behavior: "auto" });
    } else {
      handle.scrollBy({ top: remaining, behavior: "auto" });
    }
  }, [list]);

  const dispatch = useCallback(
    (event: StickEvent) => {
      const r = stickReduce(state.current, event);
      state.current = r.state;
      if (r.scroll) toBottom();
      setView((v) =>
        v.stuck === r.state.stuck && v.settled === r.state.settled && v.unseen === r.state.unseen
          ? v
          : { stuck: r.state.stuck, settled: r.state.settled, unseen: r.state.unseen }
      );
    },
    [toBottom]
  );

  const intent = () => pointerDown.current || touching.current || Date.now() < intentUntil.current;

  // The gesture ends once scroll has been quiet for a while after the input.
  const scheduleGestureEnd = useCallback(
    (ms: number) => {
      clearTimeout(quietTimer.current);
      quietTimer.current = setTimeout(() => {
        if (pointerDown.current || touching.current) return;
        dispatch({ type: "gestureEnded", gap: gap() });
      }, ms);
    },
    [dispatch]
  );

  // Listeners live on the scroller element, which Virtuoso hands us.
  const detach = useRef<(() => void) | null>(null);
  const scrollerRef = useCallback(
    (el: HTMLElement | Window | null) => {
      detach.current?.();
      detach.current = null;
      scroller.current = el instanceof HTMLElement ? el : null;
      const node = scroller.current;
      if (!node) return;

      const onScroll = () => {
        dispatch({ type: "scrolled", scrollTop: node.scrollTop, gap: gap(), intent: intent() });
        if (touching.current || pointerDown.current) return;
        if (Date.now() < intentUntil.current + MOMENTUM_QUIET_MS) scheduleGestureEnd(MOMENTUM_QUIET_MS);
      };
      const onWheel = () => {
        intentUntil.current = Date.now() + WHEEL_KEY_QUIET_MS;
        scheduleGestureEnd(WHEEL_KEY_QUIET_MS);
      };
      const onKey = (e: KeyboardEvent) => {
        if (!SCROLL_KEYS.has(e.key)) return;
        intentUntil.current = Date.now() + WHEEL_KEY_QUIET_MS;
        scheduleGestureEnd(WHEEL_KEY_QUIET_MS);
      };
      const onTouchStart = () => {
        touching.current = true;
        clearTimeout(quietTimer.current);
      };
      const onTouchEnd = () => {
        touching.current = false;
        intentUntil.current = Date.now() + MOMENTUM_QUIET_MS;
        scheduleGestureEnd(MOMENTUM_QUIET_MS);
      };
      const onPointerDown = (e: PointerEvent) => {
        if (e.pointerType === "touch") return; // covered by touch events
        pointerDown.current = true;
      };
      const onPointerUp = () => {
        if (!pointerDown.current) return;
        pointerDown.current = false;
        intentUntil.current = Date.now() + MOMENTUM_QUIET_MS;
        scheduleGestureEnd(MOMENTUM_QUIET_MS);
      };

      node.addEventListener("scroll", onScroll, { passive: true });
      node.addEventListener("wheel", onWheel, { passive: true });
      node.addEventListener("keydown", onKey);
      node.addEventListener("touchstart", onTouchStart, { passive: true });
      node.addEventListener("touchend", onTouchEnd, { passive: true });
      node.addEventListener("touchcancel", onTouchEnd, { passive: true });
      node.addEventListener("pointerdown", onPointerDown);
      window.addEventListener("pointerup", onPointerUp);
      detach.current = () => {
        node.removeEventListener("scroll", onScroll);
        node.removeEventListener("wheel", onWheel);
        node.removeEventListener("keydown", onKey);
        node.removeEventListener("touchstart", onTouchStart);
        node.removeEventListener("touchend", onTouchEnd);
        node.removeEventListener("touchcancel", onTouchEnd);
        node.removeEventListener("pointerdown", onPointerDown);
        window.removeEventListener("pointerup", onPointerUp);
      };
    },
    [dispatch, scheduleGestureEnd]
  );

  useEffect(() => () => {
    detach.current?.();
    clearTimeout(quietTimer.current);
  }, []);

  // A text selection inside the list pauses following.
  useEffect(() => {
    const onSelection = () => {
      const sel = document.getSelection();
      const node = scroller.current;
      const active = Boolean(
        sel && !sel.isCollapsed && node && sel.anchorNode && node.contains(sel.anchorNode)
      );
      if (active !== state.current.selecting) dispatch({ type: "selection", active, gap: gap() });
    };
    document.addEventListener("selectionchange", onSelection);
    return () => document.removeEventListener("selectionchange", onSelection);
  }, [dispatch]);

  // What makes up the scrolled height, each watched for size changes once it
  // is rendered — a ResizeObserver reports after layout and before paint, so
  // the view is back at the bottom in the frame the content grew in. The item
  // list; and the header and footer, which sit outside it: streamed text and
  // the running indicator in the footer, the "earlier messages" notice in the
  // header.
  const onResize = useCallback(() => dispatch({ type: "heightChanged", gap: gap() }), [dispatch]);
  const listRef = useObservedRef(onResize);
  const footerRef = useObservedRef(onResize);
  const headerRef = useObservedRef(onResize);

  // A new session starts anchored at its bottom.
  useEffect(() => {
    dispatch({ type: "open" });
  }, [sessionId, dispatch]);

  // A message that arrives while the reader is away from the bottom. Keyed on
  // the newest message, not the count: paging back prepends older ones and
  // grows the count without anything new having arrived.
  const lastNewest = useRef({ sessionId, newest });
  useEffect(() => {
    const prev = lastNewest.current;
    if (prev.sessionId === sessionId && prev.newest !== undefined && newest !== prev.newest) {
      dispatch({ type: "appended" });
    }
    lastNewest.current = { sessionId, newest };
  }, [sessionId, newest, dispatch]);

  const jumpToLatest = useCallback(() => dispatch({ type: "jumpToLatest" }), [dispatch]);

  return { scrollerRef, listRef, footerRef, headerRef, ...view, jumpToLatest };
}

/** A callback ref that calls `onResize` whenever the element changes size. */
function useObservedRef(onResize: () => void): (el: HTMLElement | null) => void {
  const observer = useRef<ResizeObserver | null>(null);
  useEffect(() => () => observer.current?.disconnect(), []);
  return useCallback(
    (el: HTMLElement | null) => {
      observer.current?.disconnect();
      observer.current = null;
      if (!el || typeof ResizeObserver === "undefined") return;
      const ro = new ResizeObserver(onResize);
      ro.observe(el);
      observer.current = ro;
    },
    [onResize]
  );
}

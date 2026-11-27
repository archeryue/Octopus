/**
 * Whether the chat is anchored to its newest message — the decision, without
 * the DOM (docs/plans/chat-scroll.md §3).
 *
 * The rule: while the reader is at the bottom, anything that changes the
 * transcript's height keeps the newest content on screen; once the reader
 * scrolls up, nothing moves the view until they come back. `ChatView` feeds
 * events in and performs what comes out; keeping the decision here means
 * every transition is unit-tested without a browser.
 *
 * Only the reader's own input releases the anchor (`intent`). A virtualized
 * list writes `scrollTop` itself when it corrects an estimated item height,
 * sometimes upward; read as the reader leaving, that would release the view
 * for no reason. That is the one deliberate difference from
 * `use-stick-to-bottom` (§2.1).
 */

/** A downward scroll that ends within this of the bottom re-engages (§3.1). */
export const REENGAGE_PX = 70;
/** At or under this gap the view *is* at the bottom. */
export const AT_BOTTOM_PX = 1;

export interface StickState {
  /** Anchored to the bottom. */
  stuck: boolean;
  /** Reached the bottom at least once since the session opened — what arms
   * paging back (a list mounts at scroll 0, which is not the reader). */
  settled: boolean;
  /** Messages that arrived while not stuck — the "Latest" button's count. */
  unseen: number;
  /** A text selection inside the list is in progress. */
  selecting: boolean;
  /** `scrollTop` at the previous scroll event, for direction. */
  lastScrollTop: number;
}

export type StickEvent =
  | { type: "open" }
  | { type: "heightChanged"; gap: number }
  /** A scroll event. `intent` is true when the reader's own input is in
   * progress (wheel, touch, keys, pointer on the scrollbar). */
  | { type: "scrolled"; scrollTop: number; gap: number; intent: boolean }
  /** The reader's gesture is over — finger lifted and momentum spent, or the
   * wheel/keys quiet. */
  | { type: "gestureEnded"; gap: number }
  | { type: "appended" }
  | { type: "selection"; active: boolean; gap: number }
  /** The reader sent a message, or pressed "Latest". */
  | { type: "jumpToLatest" };

export interface StickResult {
  state: StickState;
  /** Scroll to the bottom now. */
  scroll: boolean;
}

export const initialStick: StickState = {
  stuck: true,
  settled: false,
  unseen: 0,
  selecting: false,
  lastScrollTop: 0,
};

function settle(state: StickState, gap: number): StickState {
  return state.stuck && !state.settled && gap <= AT_BOTTOM_PX
    ? { ...state, settled: true }
    : state;
}

export function stickReduce(state: StickState, event: StickEvent): StickResult {
  switch (event.type) {
    case "open":
      return { state: { ...initialStick }, scroll: true };

    case "heightChanged": {
      const next = settle(state, event.gap);
      return {
        state: next,
        scroll: next.stuck && !next.selecting && event.gap > AT_BOTTOM_PX,
      };
    }

    case "scrolled": {
      let next: StickState = { ...state, lastScrollTop: event.scrollTop };
      if (event.intent && event.scrollTop < state.lastScrollTop) {
        // However small: reading the line just above the bottom is not undone.
        next = { ...next, stuck: false };
        return { state: next, scroll: false };
      }
      // Anchored, and moved off the bottom by something other than the
      // reader — the list correcting an estimate moves scrollTop with no
      // height change to report it: back to the bottom.
      const scroll = !event.intent && next.stuck && !next.selecting && event.gap > AT_BOTTOM_PX;
      return { state: settle(next, event.gap), scroll };
    }

    case "gestureEnded":
      if (!state.stuck && event.gap <= REENGAGE_PX) {
        return {
          state: { ...state, stuck: true, unseen: 0, settled: true },
          scroll: event.gap > AT_BOTTOM_PX,
        };
      }
      return { state, scroll: false };

    case "appended":
      return {
        state: state.stuck ? state : { ...state, unseen: state.unseen + 1 },
        scroll: false,
      };

    case "selection": {
      const next = { ...state, selecting: event.active };
      // Released: catch up with whatever streamed in meanwhile.
      const scroll = !event.active && state.selecting && next.stuck && event.gap > AT_BOTTOM_PX;
      return { state: next, scroll };
    }

    case "jumpToLatest":
      return { state: { ...state, stuck: true, unseen: 0 }, scroll: true };
  }
}

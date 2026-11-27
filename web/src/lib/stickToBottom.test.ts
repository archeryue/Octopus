import { describe, expect, it } from "vitest";

import {
  initialStick,
  REENGAGE_PX,
  stickReduce,
  type StickEvent,
  type StickState,
} from "./stickToBottom";

function run(events: StickEvent[], from: StickState = initialStick) {
  let state = from;
  const scrolls: boolean[] = [];
  for (const e of events) {
    const r = stickReduce(state, e);
    state = r.state;
    scrolls.push(r.scroll);
  }
  return { state, scrolls };
}

const up = (scrollTop: number, gap: number, intent = true): StickEvent => ({
  type: "scrolled", scrollTop, gap, intent,
});

describe("stickToBottom (chat-scroll.md §3.1)", () => {
  it("opening anchors to the bottom and scrolls there", () => {
    const { state, scrolls } = run([{ type: "open" }]);
    expect(state.stuck).toBe(true);
    expect(state.settled).toBe(false);
    expect(scrolls).toEqual([true]);
  });

  it("content growing while stuck scrolls; settling arms paging", () => {
    const { state, scrolls } = run([
      { type: "open" },
      { type: "heightChanged", gap: 900 }, // an image arrived
      { type: "heightChanged", gap: 0 },
    ]);
    expect(scrolls).toEqual([true, true, false]);
    expect(state.settled).toBe(true);
  });

  it("a scroll without the reader's input never releases the anchor", () => {
    // A virtualized list correcting an estimate moves scrollTop up.
    const { state } = run([up(5000, 0, false), up(4200, 800, false)], { ...initialStick, lastScrollTop: 5000 });
    expect(state.stuck).toBe(true);
  });

  it("anchored, a scroll that is not the reader's is put back at the bottom", () => {
    // Virtuoso correcting an estimate moved scrollTop 3px, with no height change.
    const r = stickReduce({ ...initialStick, lastScrollTop: 8184 }, up(8181, 3, false));
    expect(r.state.stuck).toBe(true);
    expect(r.scroll).toBe(true);
    // Released, the same scroll is left alone.
    expect(stickReduce({ ...initialStick, stuck: false }, up(8181, 3, false)).scroll).toBe(false);
  });

  it("the reader scrolling up releases it, however little", () => {
    const { state } = run([up(4990, 10)], { ...initialStick, lastScrollTop: 5000 });
    expect(state.stuck).toBe(false);
  });

  it("content growing while released does not move the view", () => {
    const released = { ...initialStick, stuck: false };
    expect(stickReduce(released, { type: "heightChanged", gap: 900 }).scroll).toBe(false);
  });

  it("re-engages only when a gesture ends within reach of the bottom", () => {
    const released = { ...initialStick, stuck: false, unseen: 3 };
    expect(stickReduce(released, { type: "gestureEnded", gap: REENGAGE_PX + 1 }).state.stuck).toBe(false);
    const back = stickReduce(released, { type: "gestureEnded", gap: 40 });
    expect(back.state.stuck).toBe(true);
    expect(back.state.unseen).toBe(0);
    expect(back.scroll).toBe(true);
  });

  it("scrolling down during a gesture does not re-engage before it ends", () => {
    const released = { ...initialStick, stuck: false, lastScrollTop: 100 };
    expect(stickReduce(released, up(900, 10)).state.stuck).toBe(false);
  });

  it("counts messages that arrive while released, not while stuck", () => {
    const released = run([{ type: "appended" }, { type: "appended" }], { ...initialStick, stuck: false });
    expect(released.state.unseen).toBe(2);
    expect(run([{ type: "appended" }]).state.unseen).toBe(0);
  });

  it("a selection pauses following and catches up when released", () => {
    const { scrolls } = run([
      { type: "selection", active: true, gap: 0 },
      { type: "heightChanged", gap: 300 }, // text streamed under the selection
      { type: "selection", active: false, gap: 300 },
    ]);
    expect(scrolls).toEqual([false, false, true]);
  });

  it("sending or pressing Latest jumps to the bottom and anchors", () => {
    const r = stickReduce({ ...initialStick, stuck: false, unseen: 4 }, { type: "jumpToLatest" });
    expect(r.state).toMatchObject({ stuck: true, unseen: 0 });
    expect(r.scroll).toBe(true);
  });
});

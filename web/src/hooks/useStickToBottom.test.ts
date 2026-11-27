import { act, cleanup, renderHook } from "@testing-library/react";
import type { VirtuosoHandle } from "react-virtuoso";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useStickToBottom } from "./useStickToBottom";

afterEach(cleanup);

/** A scroller whose `scrollTop` records every write made to it. */
function fakeScroller(initialTop = 0) {
  const el = document.createElement("div");
  const writes: number[] = [];
  let top = initialTop;
  Object.defineProperty(el, "scrollTop", {
    get: () => top,
    set: (v: number) => {
      writes.push(v);
      top = v;
    },
  });
  Object.defineProperty(el, "scrollHeight", { get: () => 5000 });
  Object.defineProperty(el, "clientHeight", { get: () => 600 });
  return { el, writes };
}

function fakeList() {
  const scrollToIndex = vi.fn();
  const scrollBy = vi.fn();
  const handle = { scrollToIndex, scrollBy } as unknown as VirtuosoHandle;
  return { ref: { current: handle }, scrollToIndex, scrollBy };
}

describe("useStickToBottom (chat-scroll.md §3.5)", () => {
  it("far from the end, goes to the last item through the list", () => {
    const { el, writes } = fakeScroller(0); // 4,400px from the end of 5,000
    const list = fakeList();
    const { result } = renderHook(() => useStickToBottom("s1", "m1", list.ref));
    act(() => result.current.scrollerRef(el));
    act(() => result.current.jumpToLatest());

    expect(list.scrollToIndex).toHaveBeenCalledWith({ index: "LAST", align: "end", behavior: "auto" });
    expect(list.scrollBy).not.toHaveBeenCalled();
    // On iOS WebKit a write underneath Virtuoso is put back by it: there is
    // exactly one writer of the position, and it is the list.
    expect(writes).toEqual([]);
  });

  it("within a screen of the end, closes the measured gap exactly, through the list", () => {
    // Where aiming at the last item lands: 3px short.
    const { el, writes } = fakeScroller(4397);
    const list = fakeList();
    const { result } = renderHook(() => useStickToBottom("s1", "m1", list.ref));
    act(() => result.current.scrollerRef(el));
    act(() => result.current.onListHeightChanged());

    expect(list.scrollBy).toHaveBeenCalledWith({ top: 3, behavior: "auto" });
    expect(list.scrollToIndex).not.toHaveBeenCalled();
    expect(writes).toEqual([]);
  });

  it("with no list yet, falls back to the scroller itself", () => {
    const { el, writes } = fakeScroller();
    const { result } = renderHook(() => useStickToBottom("s1", "m1", { current: null }));
    act(() => result.current.scrollerRef(el));
    act(() => result.current.jumpToLatest());
    expect(writes).toEqual([5000]);
  });
});

/**
 * The height the app fills (`--app-h`) and where it starts (`--app-top`).
 *
 * The bug being guarded: an app sized straight from the visual viewport stops
 * short of the bottom of the screen after the keyboard animates away, because
 * iOS can leave a stale, smaller height behind. On a phone that shows up as a
 * band of dead page under the composer.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook } from "@testing-library/react";

import { useViewportHeight } from "./useViewportHeight";

const INNER = 844;

type FakeVV = {
  height: number;
  offsetTop: number;
  scale: number;
  addEventListener: (t: string, f: () => void) => void;
  removeEventListener: (t: string, f: () => void) => void;
  fire: () => void;
};

let vv: FakeVV;

function fakeVisualViewport(height: number, offsetTop = 0): FakeVV {
  const listeners: (() => void)[] = [];
  return {
    height,
    offsetTop,
    scale: 1,
    addEventListener: (_t, f) => listeners.push(f),
    removeEventListener: () => {},
    fire: () => listeners.forEach((f) => f()),
  };
}

const appH = () =>
  document.documentElement.style.getPropertyValue("--app-h");
const appTop = () =>
  document.documentElement.style.getPropertyValue("--app-top");

beforeEach(() => {
  vi.useFakeTimers();
  window.innerHeight = INNER;
  vv = fakeVisualViewport(INNER);
  Object.defineProperty(window, "visualViewport", {
    configurable: true,
    value: vv,
  });
  document.body.innerHTML = '<textarea id="composer"></textarea>';
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  document.documentElement.style.removeProperty("--app-h");
  document.documentElement.style.removeProperty("--app-top");
});

describe("useViewportHeight", () => {
  it("fills the window when nothing is being typed into", () => {
    renderHook(() => useViewportHeight());
    expect(appH()).toBe(`${INNER}px`);
    expect(appTop()).toBe("0px");
  });

  it("ignores a stale visual viewport once the keyboard is gone", () => {
    // Exactly the iOS behaviour that left a dead band under the composer:
    // the keyboard has closed, nothing is focused, and the visual viewport
    // still reports the shrunken height.
    renderHook(() => useViewportHeight());
    vv.height = INNER - 90;
    act(() => vv.fire());
    expect(appH()).toBe(`${INNER}px`);
  });

  it("follows the visual viewport while a field is focused", () => {
    renderHook(() => useViewportHeight());
    const box = document.getElementById("composer") as HTMLTextAreaElement;
    box.focus();
    vv.height = INNER - 336; // keyboard up
    vv.offsetTop = 0;
    act(() => vv.fire());
    expect(appH()).toBe(`${INNER - 336}px`);
  });

  it("re-measures after the keyboard finishes animating away", () => {
    // The resize that matters is the one at the end of the animation, and
    // iOS doesn't reliably send it — so a blur schedules its own.
    renderHook(() => useViewportHeight());
    const box = document.getElementById("composer") as HTMLTextAreaElement;
    box.focus();
    vv.height = INNER - 336;
    act(() => vv.fire());
    expect(appH()).toBe(`${INNER - 336}px`);

    box.blur();
    act(() => {
      window.dispatchEvent(new Event("focusout"));
      vi.advanceTimersByTime(700);
    });
    expect(appH()).toBe(`${INNER}px`);
    expect(appTop()).toBe("0px");
  });

  describe("a document iOS left scrolled after the keyboard (IMG_2071)", () => {
    let scrollTo: ReturnType<typeof vi.fn>;

    beforeEach(() => {
      scrollTo = vi.fn(() => {
        Object.defineProperty(window, "scrollY", { configurable: true, value: 0 });
      });
      window.scrollTo = scrollTo as unknown as typeof window.scrollTo;
      // iOS scrolled the page up to bring a field above the keyboard.
      Object.defineProperty(window, "scrollY", { configurable: true, value: 260 });
    });

    it("is put back at the top once the composer's keyboard is gone", () => {
      renderHook(() => useViewportHeight());
      const box = document.getElementById("composer") as HTMLTextAreaElement;
      box.focus();
      scrollTo.mockClear();
      Object.defineProperty(window, "scrollY", { configurable: true, value: 260 });
      vv.height = INNER - 336;
      act(() => vv.fire());
      // While typing, the scroll is iOS's to keep the field in view.
      expect(scrollTo).not.toHaveBeenCalled();

      box.blur();
      act(() => {
        window.dispatchEvent(new Event("focusout"));
        vi.advanceTimersByTime(700);
      });
      expect(scrollTo).toHaveBeenCalledWith(0, 0);
      expect(window.scrollY).toBe(0);
    });

    it("waits out a keyboard in a frame, and unscrolls when it goes", () => {
      // An app in the side panel: its field has the focus, so this page sees
      // only an <iframe> focused — no focusout, no touch of its own.
      document.body.innerHTML = "<iframe id=\"panel\"></iframe>";
      const frame = document.getElementById("panel") as HTMLIFrameElement;
      vv.height = INNER - 336;
      Object.defineProperty(document, "activeElement", { configurable: true, get: () => frame });
      try {
        renderHook(() => useViewportHeight());
        expect(scrollTo).not.toHaveBeenCalled();

        // The keyboard goes: only the visual viewport says so.
        vv.height = INNER;
        act(() => vv.fire());
        expect(scrollTo).toHaveBeenCalledWith(0, 0);
        expect(appH()).toBe(`${INNER}px`);
      } finally {
        delete (document as unknown as { activeElement?: unknown }).activeElement;
      }
    });

    it("leaves a page the person pinched larger where they panned it", () => {
      renderHook(() => useViewportHeight());
      scrollTo.mockClear();
      vv.scale = 2;
      vv.height = INNER / 2;
      Object.defineProperty(window, "scrollY", { configurable: true, value: 300 });
      act(() => {
        vv.fire();
        window.dispatchEvent(new Event("scroll"));
      });
      expect(scrollTo).not.toHaveBeenCalled();
    });

    it("is put back by the page's own scroll when nothing is being typed", () => {
      renderHook(() => useViewportHeight());
      scrollTo.mockClear();
      Object.defineProperty(window, "scrollY", { configurable: true, value: 120 });
      act(() => {
        window.dispatchEvent(new Event("scroll"));
      });
      expect(scrollTo).toHaveBeenCalledWith(0, 0);
    });
  });
});

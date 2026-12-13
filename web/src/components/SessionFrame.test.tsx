/**
 * The one frame of what is drawn in a conversation (plugins.md §5, §6 rules 2
 * and 3): its height is the holder's, kept while it is above the reader, and
 * the four kinds — an app's card, an app link, an artifact, a page — reach the
 * panel and the app only through the one action function.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act as flush, cleanup, render, screen } from "@testing-library/react";

import { SessionFrame } from "./SessionFrame";

let seen: ((e: { isIntersecting: boolean }[]) => void)[];

beforeEach(() => {
  seen = [];
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      constructor(cb: (e: { isIntersecting: boolean }[]) => void) {
        seen.push(cb);
      }
      observe() {}
      disconnect() {}
    }
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("SessionFrame", () => {
  it("is the height its holder gives it, before anything loads", () => {
    render(
      <SessionFrame testId="f" height={120}>
        <p>card</p>
      </SessionFrame>
    );
    expect(screen.getByTestId("f").style.height).toBe("120px");
  });

  it("holds a new height while it is above the reader, and takes it once seen", () => {
    const { rerender } = render(
      <SessionFrame testId="f" height={240} from={{ name: "Notes", what: "pick" }}>
        <p>page</p>
      </SessionFrame>
    );
    const box = screen.getByTestId("f");
    const sized = () => (box.querySelector('[style*="height"]') as HTMLElement).style.height;
    vi.spyOn(box, "getBoundingClientRect").mockReturnValue({ bottom: -10 } as DOMRect);
    rerender(
      <SessionFrame testId="f" height={400} from={{ name: "Notes", what: "pick" }}>
        <p>page</p>
      </SessionFrame>
    );
    expect(sized()).toBe("240px");
    flush(() => seen.forEach((cb) => cb([{ isIntersecting: true }])));
    expect(sized()).toBe("400px");
  });

  it("keeps what it holds mounted when its height comes and goes", () => {
    const { rerender } = render(
      <SessionFrame from={{ name: "Notes", what: "pick" }} height={240}>
        <button>inside</button>
      </SessionFrame>
    );
    const before = screen.getByText("inside");
    rerender(
      <SessionFrame from={{ name: "Notes", what: "pick" }}>
        <button>inside</button>
      </SessionFrame>
    );
    expect(screen.getByText("inside")).toBe(before);
  });

  it("draws who it is from, outside what it holds", () => {
    const larger = vi.fn();
    render(
      <SessionFrame from={{ name: "Higgsfield", what: "show_generations", onLarger: larger }}>
        <p>page</p>
      </SessionFrame>
    );
    expect(screen.getByText("Higgsfield")).toBeTruthy();
    screen.getByLabelText("Show in the side panel").click();
    expect(larger).toHaveBeenCalledOnce();
  });
});

describe("the rules (plugins.md §6)", () => {
  const sources = import.meta.glob(["./DataCard.tsx", "./AppLinkCard.tsx", "./ArtifactCard.tsx", "./PluginView.tsx", "./SkillCard.tsx"], {
    query: "?raw",
    import: "default",
    eager: true,
  }) as Record<string, string>;

  it("covers every kind", () => {
    expect(Object.keys(sources).sort()).toEqual([
      "./AppLinkCard.tsx",
      "./ArtifactCard.tsx",
      "./DataCard.tsx",
      "./PluginView.tsx",
      "./SkillCard.tsx",
    ]);
  });

  it.each(Object.entries(sources))("%s draws in the frame and goes out through act()", (_, src) => {
    expect(src).toContain("<SessionFrame");
    expect(src).not.toMatch(/usePanelStore\.getState\(\)\.open\(/);
    expect(src).not.toMatch(/\.openApplication\(/);
    expect(src).not.toMatch(/style=\{\{\s*height:\s*cardHeight/);
    expect(src).not.toMatch(/window\.open\(/);
  });
});

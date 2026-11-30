import { beforeEach, describe, expect, it } from "vitest";

import { PANEL_MIN_PX, usePanelStore } from "./panelStore";

const A = { app: "a1", target: "#/a", title: "A" };
const B = { app: "a1", target: "#/b", title: "B" };
const C = { app: "a2", target: "", title: "Board" };

const entries = (sid = "s1") => usePanelStore.getState().panels[sid] ?? [];
const current = (sid = "s1") => entries(sid)[entries(sid).length - 1];

beforeEach(() => {
  usePanelStore.setState({ panels: {} });
  window.localStorage.clear();
});

describe("panelStore", () => {
  it("keeps one panel per session", () => {
    const { open } = usePanelStore.getState();
    open("s1", A);
    open("s2", C);
    expect(current("s1")).toMatchObject(A);
    expect(current("s2")).toMatchObject(C);
  });

  it("pushes what is opened, and Back returns to what was shown, as a new request", () => {
    const { open, back } = usePanelStore.getState();
    open("s1", A);
    open("s1", B);
    open("s1", C);
    expect(entries().map((e) => e.title)).toEqual(["A", "B", "Board"]);
    const before = current().seq;
    back("s1");
    expect(current()).toMatchObject(B);
    expect(current().seq).toBeGreaterThan(before);
    back("s1");
    back("s1");
    expect(entries().map((e) => e.title)).toEqual(["A"]);
  });

  it("does not stack the same page twice, but asks for it again", () => {
    const { open } = usePanelStore.getState();
    open("s1", A);
    const first = current().seq;
    open("s1", { ...A, title: "A again" });
    expect(entries()).toHaveLength(1);
    expect(current().title).toBe("A again");
    expect(current().seq).not.toBe(first);
  });

  it("follows the app where it goes, without asking it to go there", () => {
    const { open, located } = usePanelStore.getState();
    open("s1", A);
    const seq = current().seq;
    located("s1", "#/c", "C");
    expect(current()).toMatchObject({ target: "#/c", title: "C", seq });
    located("s1", "#/d", null);
    expect(current()).toMatchObject({ target: "#/d", title: "C", seq });
    expect(entries()).toHaveLength(1);
  });

  it("closes a session's panel and only that one", () => {
    const { open, close } = usePanelStore.getState();
    open("s1", A);
    open("s2", C);
    close("s1");
    expect(usePanelStore.getState().panels).toEqual({ s2: [expect.objectContaining(C)] });
  });

  it("remembers the width on this device, never narrower than a column", () => {
    usePanelStore.getState().setWidth(612.4);
    expect(usePanelStore.getState().width).toBe(612);
    expect(window.localStorage.getItem("octopus.panelWidth")).toBe("612");
    usePanelStore.getState().setWidth(10);
    expect(usePanelStore.getState().width).toBe(PANEL_MIN_PX);
  });
});

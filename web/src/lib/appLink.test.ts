import { describe, expect, it } from "vitest";

import { appTargetUrl } from "../api/applications";
import { MSG, appLinkOutcome, artifactOutcome, linkKey, readAppMessage } from "./appLink";
import type { Message } from "../stores/sessionStore";

const result = (content: string, is_error = false): Message => ({
  role: "tool",
  type: "tool_result",
  tool_use_id: "toolu_1",
  content,
  is_error,
});

const LINK = { app: "a1", target: "#/note/x", title: "X", subtitle: "Sapphire" };

describe("appLinkOutcome", () => {
  it("is pending until the call has a result", () => {
    expect(appLinkOutcome(undefined)).toEqual({ kind: "pending" });
  });

  it("reads the link Octopus answered with", () => {
    expect(appLinkOutcome(result(JSON.stringify({ link: LINK, note: "…" })))).toEqual({
      kind: "opened",
      link: LINK,
    });
  });

  it("reads what `octox apps open` printed, among a shell result's other lines", () => {
    const out = `note: something on stderr\n${JSON.stringify({ link: LINK, note: "…" })}\n`;
    expect(appLinkOutcome(result(out))).toEqual({ kind: "opened", link: LINK });
    const refused = `Exit code 3\n${JSON.stringify({ error: { status: 404, message: "No app 'Nope'" } })}`;
    expect(appLinkOutcome(result(refused, true))).toEqual({ kind: "refused", reason: "No app 'Nope'" });
  });

  it("reads it through the envelope a CLI wraps a tool's text in", () => {
    const wrapped = JSON.stringify({ result: JSON.stringify({ link: LINK }) });
    expect(appLinkOutcome(result(wrapped))).toEqual({ kind: "opened", link: LINK });
  });

  it("reads it through an MCP content list, and a content list inside the envelope", () => {
    const blocks = JSON.stringify([{ type: "text", text: JSON.stringify({ link: LINK }) }]);
    expect(appLinkOutcome(result(blocks))).toEqual({ kind: "opened", link: LINK });
    expect(appLinkOutcome(result(JSON.stringify({ result: blocks })))).toEqual({ kind: "opened", link: LINK });
    // A list that is not text blocks is the tool's own answer, not an envelope.
    expect(appLinkOutcome(result(JSON.stringify([{ type: "image", data: "x" }]))).kind).toBe("refused");
  });

  it("gives a link with no target the front page", () => {
    const { target: _t, ...front } = LINK;
    const out = appLinkOutcome(result(JSON.stringify({ link: front })));
    expect(out).toEqual({ kind: "opened", link: { ...front, target: "" } });
  });

  it("is refused in the tool's own words", () => {
    expect(
      appLinkOutcome(result('{"result":"Error: couldn\'t open \'Notion\': No app \'Notion\'."}'))
    ).toEqual({ kind: "refused", reason: "Error: couldn't open 'Notion': No app 'Notion'." });
  });

  it("does not trust a link in a result that is an error", () => {
    expect(appLinkOutcome(result(JSON.stringify({ link: LINK }), true)).kind).toBe("refused");
  });

  it("does not draw something that is not a link", () => {
    for (const bad of [{ link: { app: "", title: "x" } }, { link: { app: "a" } }, { link: "a1" }]) {
      expect(appLinkOutcome(result(JSON.stringify(bad))).kind).toBe("refused");
    }
    expect(appLinkOutcome(result("")).kind).toBe("refused");
  });
});

describe("artifactOutcome", () => {
  const ARTIFACT = { id: "x1", title: "Q3 memo", path: "out/q3.md", kind: "markdown" };
  const ALINK = { app: "art", target: "#/a/x1", title: "Q3 memo", subtitle: "Artifacts" };

  it("is pending until the call has a result", () => {
    expect(artifactOutcome(undefined)).toEqual({ kind: "pending" });
  });

  it("reads the artifact and its link, through a CLI's envelope too", () => {
    const body = JSON.stringify({ artifact: ARTIFACT, link: ALINK, note: "…" });
    const want = { kind: "published", title: "Q3 memo", path: "out/q3.md", link: ALINK, artifact: ARTIFACT };
    expect(artifactOutcome(result(body))).toEqual(want);
    expect(artifactOutcome(result(JSON.stringify({ result: body })))).toEqual(want);
  });

  it("says octox's refusal for a path it would not publish", () => {
    const refused = `Exit code 3\n${JSON.stringify({ error: { status: 404, message: "No such file: out/q4.md" } })}`;
    expect(artifactOutcome(result(refused, true))).toEqual({ kind: "refused", reason: "No such file: out/q4.md" });
  });

  it("is published without a link when Artifacts is archived", () => {
    expect(artifactOutcome(result(JSON.stringify({ artifact: ARTIFACT, link: null })))).toEqual({
      kind: "published",
      title: "Q3 memo",
      path: "out/q3.md",
      link: null,
      artifact: ARTIFACT,
    });
  });

  it("carries no description when the answer's artifact has no id or kind", () => {
    const body = JSON.stringify({ artifact: { title: "Q3 memo", path: "out/q3.md" }, link: ALINK });
    expect(artifactOutcome(result(body))).toMatchObject({ kind: "published", artifact: null });
  });

  it("is refused in the tool's own words, and never trusts an error", () => {
    expect(
      artifactOutcome(result("Error: couldn't publish '../x': Path escapes working directory"))
    ).toEqual({
      kind: "refused",
      reason: "Error: couldn't publish '../x': Path escapes working directory",
    });
    expect(
      artifactOutcome(result(JSON.stringify({ artifact: ARTIFACT, link: ALINK }), true)).kind
    ).toBe("refused");
    expect(artifactOutcome(result(""))).toEqual({
      kind: "refused",
      reason: "the file could not be published",
    });
  });
});

describe("readAppMessage", () => {
  it("accepts a request to show one of the user's conversations", () => {
    expect(readAppMessage({ type: MSG.session, session_id: "s9" })).toEqual({
      type: MSG.session,
      session_id: "s9",
    });
    expect(readAppMessage({ type: MSG.session, session_id: "" })).toBeNull();
    expect(readAppMessage({ type: MSG.session, session_id: 7 })).toBeNull();
    expect(readAppMessage({ type: MSG.session, session_id: "x".repeat(5000) })).toBeNull();
  });

  it("accepts where an app says it is", () => {
    expect(readAppMessage({ type: MSG.location, target: "#/n/a", title: "A" })).toEqual({
      type: MSG.location,
      target: "#/n/a",
      title: "A",
    });
    expect(readAppMessage({ type: MSG.location, target: "" })).toEqual({
      type: MSG.location,
      target: "",
      title: null,
    });
  });

  it("accepts an open, in the panel unless it asks for full width", () => {
    expect(readAppMessage({ type: MSG.open, target: "#/x" })).toEqual({
      type: MSG.open,
      app: null,
      target: "#/x",
      mode: "panel",
    });
    expect(readAppMessage({ type: MSG.open, app: "a2", target: "", mode: "full" })).toEqual({
      type: MSG.open,
      app: "a2",
      target: "",
      mode: "full",
    });
  });

  it("ignores anything else", () => {
    for (const bad of [
      null,
      "octopus:v1:location",
      { type: "octopus:v2:location", target: "" },
      { type: MSG.navigate, target: "#/x" },
      { type: MSG.location, target: 7 },
      { type: MSG.open, app: 7, target: "" },
      { type: MSG.location, target: "x".repeat(5000) },
    ]) {
      expect(readAppMessage(bad)).toBeNull();
    }
  });
});

describe("appTargetUrl", () => {
  const root = `${window.location.origin}/apps/a1/`;

  it("resolves a page against the app's own root", () => {
    expect(appTargetUrl("a1", "")).toBe(root);
    expect(appTargetUrl("a1", "#/note/x")).toBe(`${root}#/note/x`);
    expect(appTargetUrl("a1", "notes/b.html?q=1")).toBe(`${root}notes/b.html?q=1`);
  });

  it("adds the version before the fragment", () => {
    expect(appTargetUrl("a1", "#/n", 3)).toBe(`${root}?v=3#/n`);
  });

  it("never points the frame anywhere but inside the app", () => {
    for (const escape of ["../a2/", "/api/sessions", "https://evil.example/", "//evil.example/", "%2e%2e/a2/"]) {
      expect(appTargetUrl("a1", escape)).toBe(root);
    }
  });
});

describe("linkKey", () => {
  it("is the app and the page", () => {
    expect(linkKey({ app: "a", target: "#/x" })).toBe(linkKey({ app: "a", target: "#/x" }));
    expect(linkKey({ app: "a", target: "#/x" })).not.toBe(linkKey({ app: "a", target: "#/y" }));
  });
});

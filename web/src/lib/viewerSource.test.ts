import { describe, expect, it } from "vitest";

import { position, provisionalName, sourceKey, step, viewerUrls, type ViewerSource } from "./viewerSource";

const ORIGIN = "https://octo.example";
const att = (id: string): ViewerSource => ({ kind: "attachment", sessionId: "s1", attachmentId: id });

describe("viewerUrls", () => {
  it("names a working-directory file by its path, encoded", () => {
    const urls = viewerUrls({ kind: "workspace", sessionId: "s 1", path: "docs/a b.md" }, "t&k", ORIGIN);
    expect(urls.meta).toBe(`${ORIGIN}/api/sessions/s%201/files/meta?path=docs%2Fa+b.md&token=t%26k`);
    expect(urls.bytes).toBe(`${ORIGIN}/api/sessions/s%201/files?path=docs%2Fa+b.md&token=t%26k`);
    expect(urls.download).toBe(
      `${ORIGIN}/api/sessions/s%201/files?path=docs%2Fa+b.md&download=1&token=t%26k`
    );
  });

  it("names an upload by its id", () => {
    const urls = viewerUrls(att("a/1"), "tok", ORIGIN);
    expect(urls.meta).toBe(`${ORIGIN}/api/sessions/s1/attachments/a%2F1/meta?token=tok`);
    expect(urls.bytes).toBe(`${ORIGIN}/api/sessions/s1/attachments/a%2F1?token=tok`);
    expect(urls.download).toBe(`${ORIGIN}/api/sessions/s1/attachments/a%2F1?download=1&token=tok`);
  });
});

describe("sourceKey", () => {
  it("tells sources apart by kind, session and file", () => {
    const keys = new Set([
      sourceKey(att("x")),
      sourceKey({ ...att("x"), sessionId: "s2" }),
      sourceKey({ kind: "workspace", sessionId: "s1", path: "x" }),
    ]);
    expect(keys.size).toBe(3);
    expect(sourceKey(att("x"))).toBe(sourceKey(att("x")));
  });
});

describe("step and position", () => {
  const files = [att("a"), att("b"), att("c")];

  it("moves forward and back", () => {
    expect(step(files, att("b"), 1)).toEqual(att("c"));
    expect(step(files, att("b"), -1)).toEqual(att("a"));
  });

  it("stops at the ends rather than wrapping", () => {
    expect(step(files, att("c"), 1)).toBeNull();
    expect(step(files, att("a"), -1)).toBeNull();
  });

  it("has nowhere to go for a file that is not among the siblings", () => {
    expect(step(files, att("z"), 1)).toBeNull();
    expect(position(files, att("z"))).toBe(-1);
    expect(position(files, att("c"))).toBe(2);
  });
});

describe("provisionalName", () => {
  it("is a path's basename, and blank for an upload until its meta says", () => {
    expect(provisionalName({ kind: "workspace", sessionId: "s", path: "a/b/c.py" })).toBe("c.py");
    expect(provisionalName(att("a"))).toBe("");
  });
});

import { describe, expect, it } from "vitest";

import { THUMB_MAX_H, THUMB_MAX_W, thumbnailBox } from "./thumbnailBox";

describe("thumbnailBox", () => {
  it("fits a landscape image to the width limit", () => {
    expect(thumbnailBox(1280, 720)).toEqual({ width: 256, height: 144 });
  });
  it("fits a portrait image to the height limit", () => {
    expect(thumbnailBox(3024, 4032)).toEqual({ width: 120, height: 160 });
  });
  it("never enlarges a small image", () => {
    expect(thumbnailBox(40, 30)).toEqual({ width: 40, height: 30 });
  });
  it("falls back to the fixed box without dimensions", () => {
    for (const [w, h] of [[null, null], [undefined, 100], [0, 0]] as const) {
      expect(thumbnailBox(w, h)).toEqual({ width: THUMB_MAX_W, height: THUMB_MAX_H });
    }
  });
});

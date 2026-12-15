import { describe, expect, it } from "vitest";

import { isIOS, preventAutoZoom, withoutAutoZoom } from "./noAutoZoom";

const IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148";
const IPAD = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15";
const ANDROID = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36";
const BASE = "width=device-width, initial-scale=1.0, viewport-fit=cover, interactive-widget=resizes-content";

function page() {
  document.head.innerHTML = `<meta name="viewport" content="${BASE}">`;
  return document.querySelector<HTMLMetaElement>('meta[name="viewport"]')!;
}

describe("no automatic zoom on iOS (IMG_2072)", () => {
  it("knows an iPhone, and an iPad that calls itself a Mac", () => {
    expect(isIOS({ userAgent: IPHONE, maxTouchPoints: 5 })).toBe(true);
    expect(isIOS({ userAgent: IPAD, maxTouchPoints: 5 })).toBe(true);
    // A real Mac has no touch points.
    expect(isIOS({ userAgent: IPAD, maxTouchPoints: 0 })).toBe(false);
    expect(isIOS({ userAgent: ANDROID, maxTouchPoints: 5 })).toBe(false);
  });

  it("adds maximum-scale=1 on iOS and keeps the rest of the viewport", () => {
    const meta = page();
    preventAutoZoom(document, { userAgent: IPHONE, maxTouchPoints: 5 });
    expect(meta.content).toBe(`${BASE}, maximum-scale=1`);
    // Twice is still once.
    preventAutoZoom(document, { userAgent: IPHONE, maxTouchPoints: 5 });
    expect(meta.content).toBe(`${BASE}, maximum-scale=1`);
    expect(withoutAutoZoom("width=device-width, maximum-scale=5")).toBe("width=device-width, maximum-scale=1");
  });

  it("leaves Android's pinch alone", () => {
    const meta = page();
    preventAutoZoom(document, { userAgent: ANDROID, maxTouchPoints: 5 });
    expect(meta.content).toBe(BASE);
  });
});

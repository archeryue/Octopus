/**
 * The palette's text greys are readable (interaction-review.md §2.13): every
 * grey that carries text meets WCAG's 4.5:1 on white and on the sidebar's
 * ground, and the grey for icons and dots meets the 3:1 a non-text mark needs.
 * Read from tokens.css itself, so a later tweak that fades them fails here.
 */

import { describe, expect, it } from "vitest";

import css from "./tokens.css?raw";

function token(name: string): [number, number, number] {
  const m = new RegExp(`--${name}:\\s*([\\d.]+)\\s+([\\d.]+)%\\s+([\\d.]+)%`).exec(css);
  if (!m) throw new Error(`no --${name} in tokens.css`);
  return [Number(m[1]), Number(m[2]), Number(m[3])];
}

function rgb([h, s, l]: [number, number, number]): [number, number, number] {
  const S = s / 100;
  const L = l / 100;
  const k = (n: number) => (n + h / 30) % 12;
  const a = S * Math.min(L, 1 - L);
  const f = (n: number) => L - a * Math.max(-1, Math.min(k(n) - 3, Math.min(9 - k(n), 1)));
  return [f(0), f(8), f(4)];
}

function luminance(c: [number, number, number]): number {
  const [r, g, b] = c.map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a: [number, number, number], b: [number, number, number]): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

const WHITE: [number, number, number] = [1, 1, 1];
const SIDEBAR = rgb(token("gray-50"));

describe("text greys (interaction-review.md §2.13)", () => {
  it.each(["gray-700", "gray-800", "gray-900", "gray-950"])("%s carries text: 4.5:1 or more", (name) => {
    const c = rgb(token(name));
    expect(contrast(c, WHITE)).toBeGreaterThanOrEqual(4.5);
    expect(contrast(c, SIDEBAR)).toBeGreaterThanOrEqual(4.5);
  });

  it("gray-600 marks icons and dots: 3:1 or more", () => {
    const c = rgb(token("gray-600"));
    expect(contrast(c, WHITE)).toBeGreaterThanOrEqual(3);
    expect(contrast(c, SIDEBAR)).toBeGreaterThanOrEqual(3);
  });
});

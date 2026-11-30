/**
 * The bundled Artifacts app's Markdown renderer (apps/artifacts/markdown.js).
 *
 * It lives outside the SPA — the app is plain files served from the install —
 * but its one promise is a security property, so it is pinned here: the app
 * runs on Octopus's origin with the user's token, an artifact is text an
 * agent wrote, and nothing in that text may become markup the page runs.
 */

import { beforeAll, describe, expect, it } from "vitest";

import source from "../../../apps/artifacts/markdown.js?raw";

type Renderer = { render: (md: string) => string };
let md: Renderer;

beforeAll(() => {
  new Function(source)();
  md = (window as unknown as { ArtifactMarkdown: Renderer }).ArtifactMarkdown;
});

/** The rendered HTML, parsed the way the app puts it in the page. */
function dom(markdown: string): HTMLElement {
  const el = document.createElement("article");
  el.innerHTML = md.render(markdown);
  return el;
}

describe("nothing in an artifact runs", () => {
  it("shows raw HTML as the text it is", () => {
    const el = dom('<script>alert(1)</script>\n\n<img src=x onerror="alert(2)">\n\nhi <b>there</b>');
    expect(el.querySelector("script, b")).toBeNull();
    expect(el.querySelector("img")).toBeNull();
    expect(el.textContent).toContain("<script>alert(1)</script>");
    expect(el.textContent).toContain("hi <b>there</b>");
  });

  it("links only to the web, mail and fragments", () => {
    const el = dom(
      "[a](javascript:alert(1)) [b](data:text/html,x) [c](https://example.com/p?q=1) " +
        "[d](mailto:x@example.com) [e](#top) [f](vbscript:x) [g](//evil.example)"
    );
    const hrefs = [...el.querySelectorAll("a")].map((a) => a.getAttribute("href"));
    expect(hrefs).toEqual(["https://example.com/p?q=1", "mailto:x@example.com", "#top"]);
    for (const a of el.querySelectorAll("a")) {
      expect(a.getAttribute("rel")).toBe("noopener noreferrer");
      expect(a.getAttribute("target")).toBe("_blank");
    }
    expect(el.textContent).toContain("a b c d e f g");
  });

  it("loads images only from the web or an inline raster", () => {
    const el = dom(
      "![ok](https://example.com/a.png) ![svg](data:image/svg+xml;base64,PHN2Zz4=) " +
        "![png](data:image/png;base64,iVBORw0K) ![js](javascript:alert(1))"
    );
    const srcs = [...el.querySelectorAll("img")].map((i) => i.getAttribute("src"));
    expect(srcs).toEqual(["https://example.com/a.png", "data:image/png;base64,iVBORw0K"]);
    expect(el.querySelector("img")!.getAttribute("referrerpolicy")).toBe("no-referrer");
  });

  it("cannot break out of an attribute", () => {
    const el = dom('[x](https://e.com/"onmouseover="alert(1)) ![y](https://e.com/a.png"onerror="alert(1))');
    for (const node of el.querySelectorAll("*")) {
      for (const attr of node.getAttributeNames()) expect(attr.startsWith("on")).toBe(false);
    }
  });

  it("keeps code verbatim and inert", () => {
    const el = dom("```html\n<script>x()</script>\n```\n\nuse `<b>` here");
    expect(el.querySelector("pre code")!.textContent).toBe("<script>x()</script>");
    expect(el.querySelector("pre code")!.getAttribute("data-lang")).toBe("html");
    expect(el.querySelector("p code")!.textContent).toBe("<b>");
    expect(el.querySelector("script, b")).toBeNull();
  });
});

describe("what it renders", () => {
  it("headings, emphasis, rules and breaks", () => {
    const el = dom("# One\n\nTwo\n===\n\nSub\n---\n\n**bold** *it* _also_ ~~gone~~ snake_case_name\n\n***\n\nline  \nnext");
    expect([...el.querySelectorAll("h1")].map((h) => h.textContent)).toEqual(["One", "Two"]);
    expect(el.querySelector("h2")!.textContent).toBe("Sub");
    expect(el.querySelector("strong")!.textContent).toBe("bold");
    expect([...el.querySelectorAll("em")].map((e) => e.textContent)).toEqual(["it", "also"]);
    expect(el.querySelector("del")!.textContent).toBe("gone");
    expect(el.textContent).toContain("snake_case_name");
    expect(el.querySelector("hr")).not.toBeNull();
    expect(el.querySelector("br")).not.toBeNull();
  });

  it("lists: nested, ordered from a start, tasks, tight and loose", () => {
    const el = dom("- a\n- b\n  - b1\n  - b2\n- [x] done\n- [ ] todo\n\n3. three\n4. four\n\n- loose\n\n- items");
    const top = el.querySelector("ul")!;
    expect(top.children).toHaveLength(4);
    expect(top.children[1].querySelector("ul")!.children).toHaveLength(2);
    expect(top.querySelector("p")).toBeNull();
    const boxes = top.querySelectorAll("input[type=checkbox]") as NodeListOf<HTMLInputElement>;
    expect([...boxes].map((b) => [b.checked, b.disabled])).toEqual([[true, true], [false, true]]);
    expect(el.querySelector("ol")!.getAttribute("start")).toBe("3");
    expect(el.querySelectorAll("ul")[2].querySelectorAll("p")).toHaveLength(2);
  });

  it("tables, with alignment and escaped pipes", () => {
    const el = dom("| Region | Revenue |\n|:--|--:|\n| north | 10 |\n| a \\| b | **20** |");
    expect([...el.querySelectorAll("th")].map((t) => t.textContent)).toEqual(["Region", "Revenue"]);
    const cells = [...el.querySelectorAll("tbody td")].map((t) => t.textContent);
    expect(cells).toEqual(["north", "10", "a | b", "20"]);
    expect((el.querySelectorAll("th")[1] as HTMLElement).style.textAlign).toBe("right");
  });

  it("quotes, and links bare addresses", () => {
    const el = dom("> quoted **text**\n> more\n\nsee https://example.com/x.");
    expect(el.querySelector("blockquote strong")!.textContent).toBe("text");
    expect(el.querySelector("p a")!.getAttribute("href")).toBe("https://example.com/x");
  });

  it("does not put a link inside a link", () => {
    const el = dom("[https://example.com](https://example.com)");
    expect(el.querySelectorAll("a")).toHaveLength(1);
  });
});

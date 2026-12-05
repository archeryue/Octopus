import { describe, expect, it } from "vitest";

import {
  artifactState,
  codeLanguage,
  firstLines,
  formatSize,
  htmlTitle,
  stripMarkdown,
  tableExcerpt,
  tableSummary,
} from "./artifactPreview";

describe("stripMarkdown", () => {
  it("is the prose a reader sees", () => {
    const md = [
      "---",
      "tags: [x]",
      "---",
      "# Q3 memo",
      "",
      "Revenue **grew** by _12%_, see [the sheet](sheet.csv) and [[Plans|our plans]].",
      "",
      "```python",
      "print('hidden')",
      "```",
      "- [x] ship `octo`",
      "> quoted line",
      "---",
      "| a | b |",
      "|---|---|",
      "![chart](c.png)",
    ].join("\n");
    expect(stripMarkdown(md)).toEqual([
      "Q3 memo",
      "Revenue grew by 12%, see the sheet and our plans.",
      "ship octo",
      "quoted line",
      "| a | b |",
      "chart",
    ]);
  });

  it("leaves an identifier's underscores alone", () => {
    expect(stripMarkdown("call snake_case_name or my__dunder__ here")).toEqual([
      "call snake_case_name or my__dunder__ here",
    ]);
    // Standing alone they are emphasis, as CommonMark reads them.
    expect(stripMarkdown("__strong__ and _soft_")).toEqual(["strong and soft"]);
  });

  it("copes with a cut in the middle of a fence or a line", () => {
    expect(stripMarkdown("Intro\n```js\nconst x =")).toEqual(["Intro"]);
    expect(stripMarkdown("A sentence cut mid-wo")).toEqual(["A sentence cut mid-wo"]);
  });
});

describe("firstLines", () => {
  it("keeps the first lines and drops trailing blanks", () => {
    expect(firstLines("a\r\nb\n\n\nc", 4)).toEqual(["a", "b"]);
    expect(firstLines("one\ntwo\nthree", 2)).toEqual(["one", "two"]);
  });
});

describe("codeLanguage", () => {
  it("names the language from the file name", () => {
    expect(codeLanguage("src/app.tsx")).toBe("TSX");
    expect(codeLanguage("main.py")).toBe("Python");
    expect(codeLanguage("Dockerfile")).toBe("Dockerfile");
    expect(codeLanguage("x.zig")).toBe("ZIG");
    expect(codeLanguage("README")).toBe("Code");
  });
});

describe("tableExcerpt", () => {
  it("reads the corner of a CSV and counts what it read", () => {
    const csv = 'name,city,"note, quoted",a,b\nAda,London,"said ""hi""",1,2\nBo,Paris,,3,4\n';
    const t = tableExcerpt(csv, "people.csv", { cut: false });
    expect(t.rows).toEqual([
      ["name", "city", "note, quoted", "a"],
      ["Ada", "London", 'said "hi"', "1"],
      ["Bo", "Paris", "", "3"],
    ]);
    expect(t.columns).toBe(5);
    expect(tableSummary(t)).toBe("2 rows × 5 columns");
  });

  it("does not count a record a byte cut left partial, and says there is more", () => {
    const t = tableExcerpt("a\tb\n1\t2\n3\t4\n5\t", "x.tsv", { cut: true });
    expect(t.rowCount).toBe(2);
    expect(tableSummary(t)).toBe("2+ rows × 2 columns");
  });

  it("keeps a newline inside a quoted cell in its record", () => {
    const t = tableExcerpt('a,b\n"line one\nline two",2\n', "x.csv", { cut: false });
    expect(t.rowCount).toBe(1);
    expect(t.rows[1][0]).toBe("line one\nline two");
    expect(tableSummary(tableExcerpt("a\n1\n", "x.csv", { cut: false }))).toBe("1 row × 1 column");
  });
});

describe("htmlTitle", () => {
  it("is the page's title, decoded, or null", () => {
    expect(htmlTitle("<html><head><title>\n Q3 &amp; Q4 </title>")).toBe("Q3 & Q4");
    expect(htmlTitle("<html><body>no title")).toBeNull();
    expect(htmlTitle("<title></title>")).toBeNull();
  });
});

describe("formatSize", () => {
  it("is in the units a person reads", () => {
    expect(formatSize(812)).toBe("812 B");
    expect(formatSize(14 * 1024 + 300)).toBe("14 KB");
    expect(formatSize(3.2 * 1024 * 1024)).toBe("3.2 MB");
    expect(formatSize(null)).toBe("");
  });
});

describe("artifactState", () => {
  const base = { exists: true, modified_at: "2026-12-01T10:00:00Z", updated_at: "2026-12-01T10:05:00Z", origin: "agent" };
  it("is missing, edited since publishing, or as it was", () => {
    expect(artifactState(base)).toBe("present");
    expect(artifactState({ ...base, exists: false })).toBe("missing");
    expect(artifactState({ ...base, modified_at: "2026-12-01T11:00:00Z" })).toBe("edited");
    // An upload is the stored copy; it has nothing to drift from.
    expect(artifactState({ ...base, origin: "upload", modified_at: "2026-12-01T11:00:00Z" })).toBe("present");
  });
});

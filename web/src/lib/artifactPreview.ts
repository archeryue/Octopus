/**
 * What an artifact card shows of its file (app-tools-and-cards.md §7.2):
 * an excerpt of prose, the first lines of code, the first cells of a table,
 * a page's title. Pure functions over the first bytes of the file — the
 * card fetches only those (`Range: bytes=0-8191`), so everything here must
 * cope with a cut in the middle of a line, a cell or a tag.
 */

import type { ArtifactRead } from "../api";

/** How much of a file a card reads for its excerpt. */
export const EXCERPT_BYTES = 8192;

/** The kinds whose card shows an excerpt of the file's text. */
export const EXCERPT_KINDS: ReadonlySet<string> = new Set(["markdown", "text", "code", "table", "html"]);

/** Markdown reduced to the prose a reader sees: no front matter, headings'
 *  `#`, emphasis, code fences, list markers or quote marks; links and images
 *  as their text. Blank lines and lines that are only markup are dropped. */
export function stripMarkdown(text: string): string[] {
  let body = text.replace(/\r\n?/g, "\n");
  if (body.startsWith("---\n")) {
    const end = body.indexOf("\n---", 4);
    if (end >= 0) body = body.slice(body.indexOf("\n", end + 1) + 1);
  }
  const out: string[] = [];
  let fenced = false;
  for (const raw of body.split("\n")) {
    if (/^\s*(```|~~~)/.test(raw)) {
      fenced = !fenced;
      continue;
    }
    if (fenced) continue;
    let line = raw
      .replace(/^\s{0,3}#{1,6}\s+/, "")
      .replace(/^\s*>+\s?/, "")
      .replace(/^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?/, "")
      .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
      .replace(/\[\[([^\]|]+)\|([^\]]+)\]\]/g, "$2")
      .replace(/\[\[([^\]]+)\]\]/g, "$1")
      .replace(/\*\*(.+?)\*\*/g, "$1")
      .replace(/(?<!\w)__(\S(?:.*?\S)?)__(?!\w)/g, "$1")
      .replace(/\*(\S(?:.*?\S)?)\*/g, "$1")
      .replace(/(?<!\w)_(\S(?:.*?\S)?)_(?!\w)/g, "$1")
      .replace(/~~(.+?)~~/g, "$1")
      .replace(/`([^`]+)`/g, "$1")
      .replace(/<[^>]+>/g, "")
      .trim();
    if (/^(?:[-*_]\s*){3,}$/.test(line) || /^\|?[\s:|-]+\|?$/.test(line)) line = "";
    if (line) out.push(line);
  }
  return out;
}

/** The first `n` lines of `text`, trailing blank lines dropped; the line a
 *  byte cut ended inside is kept as far as it got. */
export function firstLines(text: string, n: number): string[] {
  const lines = text.replace(/\r\n?/g, "\n").split("\n").slice(0, n);
  while (lines.length && !lines[lines.length - 1].trim()) lines.pop();
  return lines;
}

const LANGUAGES: Record<string, string> = {
  py: "Python", ts: "TypeScript", tsx: "TSX", js: "JavaScript", jsx: "JSX", mjs: "JavaScript",
  cjs: "JavaScript", go: "Go", rs: "Rust", rb: "Ruby", java: "Java", kt: "Kotlin", swift: "Swift",
  c: "C", h: "C", cc: "C++", cpp: "C++", hpp: "C++", cs: "C#", php: "PHP", sh: "Shell",
  bash: "Shell", zsh: "Shell", sql: "SQL", json: "JSON", yaml: "YAML", yml: "YAML", toml: "TOML",
  css: "CSS", scss: "SCSS", xml: "XML", lua: "Lua", r: "R", scala: "Scala", dart: "Dart",
  vue: "Vue", svelte: "Svelte", ini: "INI", dockerfile: "Dockerfile", makefile: "Makefile",
};

/** The language a code file is written in, from its name, for the chip. */
export function codeLanguage(name: string): string {
  const base = name.split("/").pop() ?? name;
  const lower = base.toLowerCase();
  if (lower === "dockerfile" || lower === "makefile") return LANGUAGES[lower];
  const dot = lower.lastIndexOf(".");
  const ext = dot >= 0 ? lower.slice(dot + 1) : "";
  return LANGUAGES[ext] ?? (ext ? ext.toUpperCase() : "Code");
}

export interface TableExcerpt {
  /** The first rows (the header first), each cut to `maxCols` cells. */
  rows: string[][];
  /** Data rows (not counting the header) within the bytes read. */
  rowCount: number;
  columns: number;
  /** Whether the file goes on past what was read, so `rowCount` is a floor. */
  cut: boolean;
}

/** Split one CSV/TSV record, honouring double quotes ("" inside a quoted
 *  cell is a quote). */
function splitRecord(line: string, delim: string): string[] {
  const cells: string[] = [];
  let cell = "";
  let quoted = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (quoted) {
      if (ch === '"' && line[i + 1] === '"') {
        cell += '"';
        i++;
      } else if (ch === '"') quoted = false;
      else cell += ch;
    } else if (ch === '"' && cell === "") quoted = true;
    else if (ch === delim) {
      cells.push(cell.trim());
      cell = "";
    } else cell += ch;
  }
  cells.push(cell.trim());
  return cells;
}

/** Records of a CSV text, keeping a newline inside a quoted cell. */
function records(text: string): string[] {
  const out: string[] = [];
  let current = "";
  let quoted = false;
  for (const ch of text.replace(/\r\n?/g, "\n")) {
    if (ch === '"') quoted = !quoted;
    if (ch === "\n" && !quoted) {
      out.push(current);
      current = "";
    } else current += ch;
  }
  if (current) out.push(current);
  return out;
}

/** The table a CSV (or, for a `.tsv` name, TSV) starts with. `cut` says
 *  the text is a prefix of a longer file: its last record may be partial, so
 *  it is not counted. */
export function tableExcerpt(
  text: string,
  name: string,
  { cut, maxRows = 3, maxCols = 4 }: { cut: boolean; maxRows?: number; maxCols?: number },
): TableExcerpt {
  const delim = name.toLowerCase().endsWith(".tsv") ? "\t" : ",";
  let recs = records(text).filter((r) => r.trim());
  if (cut && recs.length > 1) recs = recs.slice(0, -1);
  const parsed = recs.map((r) => splitRecord(r, delim));
  const columns = parsed.reduce((m, r) => Math.max(m, r.length), 0);
  return {
    rows: parsed.slice(0, maxRows + 1).map((r) => r.slice(0, maxCols)),
    rowCount: Math.max(0, parsed.length - 1),
    columns,
    cut,
  };
}

/** "12 rows × 4 columns", or "120+ rows × 4 columns" when the excerpt is a
 *  prefix of the file. */
export function tableSummary(t: TableExcerpt): string {
  const rows = `${t.rowCount}${t.cut ? "+" : ""} ${t.rowCount === 1 && !t.cut ? "row" : "rows"}`;
  return `${rows} × ${t.columns} ${t.columns === 1 ? "column" : "columns"}`;
}

/** A page's `<title>`, entities for `&amp; &lt; &gt; &quot; &#39;` decoded,
 *  or null when it has none in the bytes read. */
export function htmlTitle(text: string): string | null {
  const m = /<title[^>]*>([\s\S]*?)<\/title>/i.exec(text);
  if (!m) return null;
  const title = m[1]
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/\s+/g, " ")
    .trim();
  return title || null;
}

/** A size in the units a person reads: "812 B", "14 KB", "3.2 MB". */
export function formatSize(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "";
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let v = bytes / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v >= 10 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

export type ArtifactState = "present" | "missing" | "edited";

/** What the file says about itself now (§7.1): gone, written since it was
 *  published (its mtime is later than the artifact's `updated_at`), or as
 *  it was. An upload is never "edited": the store's copy is the upload. */
export function artifactState(a: Pick<ArtifactRead, "exists" | "modified_at" | "updated_at" | "origin">): ArtifactState {
  if (!a.exists) return "missing";
  if (a.origin !== "upload" && a.modified_at && Date.parse(a.modified_at) > Date.parse(a.updated_at)) {
    return "edited";
  }
  return "present";
}

/**
 * An artifact in the conversation, drawn as what it is
 * (app-tools-and-cards.md §7.2): a picture, a document's opening lines, the
 * first lines of code, the corner of a table, a web page by its title, a
 * PDF, a file to download.
 *
 * Each kind is one fixed shape: whatever loads late — the picture, an
 * excerpt — fills a box reserved before it arrives, so the transcript never
 * moves under a reader (chat-scroll.md §5). The card is live (§7.1): it says
 * when the file has gone or been written since it was published, from the
 * artifact's description, which `artifact_saved` keeps current.
 *
 * Bytes come through the artifact's own routes as a blob with the bearer, as
 * the Artifacts app reads them — never a token in a URL: a picture's
 * thumbnail rather than the picture (artifacts-gallery-and-versions.md §4),
 * only the first 8 KB of a file whose card shows an excerpt, and only the
 * ranges of a PDF its first page needs (§5.4).
 */

import { useEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";
import {
  IconCode,
  IconDownload,
  IconFile,
  IconFileText,
  IconFileTypePdf,
  IconPhoto,
  IconTable,
  IconWorld,
} from "@tabler/icons-react";

import type { ArtifactRead } from "../api";
import type { AppLink } from "../lib/appLink";
import {
  EXCERPT_BYTES,
  EXCERPT_KINDS,
  artifactState,
  codeLanguage,
  firstLines,
  formatSize,
  htmlTitle,
  stripMarkdown,
  tableExcerpt,
  tableSummary,
  type ArtifactState,
} from "../lib/artifactPreview";
import { renderFirstPage } from "../lib/pdfjs";
import { act } from "../lib/sessionAction";
import { cn } from "../lib/utils";
import { useSessionStore } from "../stores/sessionStore";
import { SessionFrame } from "./SessionFrame";

const API = window.location.origin;
const FRAME = "artifact-card w-full max-w-md overflow-hidden rounded-xl border border-gray-300 bg-card";

/** Height of each kind's preview box in px — fixed, so the card is its
 *  final size before its preview loads. `image` is 16:9 of the width. */
export const PREVIEW_PX: Record<string, number> = {
  markdown: 74,
  text: 74,
  code: 96,
  table: 116,
  // The top of the first page — a title, a heading, the start of the text.
  pdf: 168,
};

/** The thumbnail width the card asks for: ≈450 CSS px at 2× (§4). */
export const CARD_THUMB_PX = 960;

const GLYPH: Record<string, ReactNode> = {
  image: <IconPhoto size={18} />,
  markdown: <IconFileText size={18} />,
  text: <IconFileText size={18} />,
  code: <IconCode size={18} />,
  table: <IconTable size={18} />,
  html: <IconWorld size={18} />,
  pdf: <IconFileTypePdf size={18} />,
};

type Preview =
  | { kind: "none" }
  | { kind: "loading" }
  | { kind: "image"; url: string }
  | { kind: "text"; text: string; cut: boolean }
  | { kind: "failed" };

/** The artifact as its file is now: the store's (kept by `artifact_saved`),
 *  else the one the card was given, refreshed once on mount so a card from
 *  an old transcript says what is true today. */
function useLiveArtifact(given: ArtifactRead): ArtifactRead {
  const live = useSessionStore((s) => s.artifacts[given.id]);
  const token = useSessionStore((s) => s.token);
  useEffect(() => {
    if (!token) return;
    let cancelled = false;
    fetch(`${API}/api/artifacts/${encodeURIComponent(given.id)}`, {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((a: ArtifactRead | null) => {
        if (!cancelled && a && a.id === given.id) useSessionStore.getState().upsertArtifact(a);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [given.id, token]);
  return live ?? given;
}

/** What the card previews: the picture (its thumbnail, or an SVG's own
 *  bytes), or the first `EXCERPT_BYTES` of text. Fetched again when the file
 *  changes (its mtime). The answer is kept with the key it was fetched for,
 *  so a change of file reads as loading at once, with no state written
 *  during the effect itself. */
function usePreview(a: ArtifactRead): Preview {
  const token = useSessionStore((s) => s.token);
  const wantsImage = a.kind === "image";
  const wantsText = EXCERPT_KINDS.has(a.kind);
  const wanted = !!token && a.exists && (wantsImage || wantsText);
  const key = `${a.id}|${a.modified_at ?? ""}|${a.exists}|${a.thumbnail ?? ""}|${token}`;
  const [fetched, setFetched] = useState<{ key: string; preview: Preview } | null>(null);

  useEffect(() => {
    if (!wanted) return;
    let cancelled = false;
    let url: string | null = null;
    const settle = (preview: Preview) => {
      if (!cancelled) setFetched({ key, preview });
    };
    const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
    if (wantsText) headers.Range = `bytes=0-${EXCERPT_BYTES - 1}`;
    const base = `${API}/api/artifacts/${encodeURIComponent(a.id)}`;
    // A raster image's thumbnail names its file (the key), so the browser
    // keeps it; anything else is read as it is now.
    const source =
      wantsImage && a.thumbnail
        ? `${base}/thumbnail?k=${encodeURIComponent(a.thumbnail)}&w=${CARD_THUMB_PX}`
        : `${base}/content`;
    fetch(source, { headers })
      .then(async (r) => {
        if (!r.ok) throw new Error(String(r.status));
        if (wantsImage) {
          url = URL.createObjectURL(await r.blob());
          settle({ kind: "image", url });
          return;
        }
        const buf = await r.arrayBuffer();
        // A range answer is the prefix; a full one (a server or file that
        // ignored the range) is cut here to the same prefix.
        const bytes = new Uint8Array(buf).slice(0, EXCERPT_BYTES);
        const total = Number(r.headers.get("Content-Range")?.split("/")[1] ?? NaN);
        const cut = Number.isFinite(total) ? total > bytes.length : buf.byteLength > EXCERPT_BYTES;
        const text = new TextDecoder("utf-8", { fatal: false }).decode(bytes, { stream: cut });
        settle({ kind: "text", text, cut });
      })
      .catch(() => settle({ kind: "failed" }));
    return () => {
      cancelled = true;
      if (url) URL.revokeObjectURL(url);
    };
  }, [wanted, key, token, a.id, a.thumbnail, wantsImage, wantsText]);

  if (!wanted) return { kind: "none" };
  return fetched && fetched.key === key ? fetched.preview : { kind: "loading" };
}

function StatePill({ state }: { state: ArtifactState }) {
  if (state === "present") return null;
  return (
    <span
      className={cn(
        "inline-flex h-5 shrink-0 items-center rounded-full border px-2 text-[11px] font-medium",
        state === "missing"
          ? "border-danger-border bg-danger-bg text-destructive"
          : "border-warn-border bg-warn-bg text-warn-foreground"
      )}
      data-testid="artifact-state"
      title={
        state === "missing"
          ? "The file this artifact names no longer exists"
          : "The file has been written since it was published; opening it shows it as it is now"
      }
    >
      {state === "missing" ? "Missing" : "Edited"}
    </span>
  );
}

/** A PDF's first page, drawn by pdf.js from the ranges it needs, the top of
 *  it filling a box of fixed height. Drawn again when the file changes. */
function PdfPreview({ a }: { a: ArtifactRead }) {
  const token = useSessionStore((s) => s.token);
  const canvas = useRef<HTMLCanvasElement>(null);
  const box = useRef<HTMLDivElement>(null);
  const key = `${a.id}|${a.modified_at ?? ""}|${token}`;
  const [drawn, setDrawn] = useState<{ key: string; ok: boolean } | null>(null);

  useEffect(() => {
    const el = canvas.current;
    if (!el || !token || !a.exists) return;
    const stop = new AbortController();
    const width = box.current?.clientWidth || 448;
    renderFirstPage(`${API}/api/artifacts/${encodeURIComponent(a.id)}/content`, token, el, width, stop.signal)
      .then(() => !stop.signal.aborted && setDrawn({ key, ok: true }))
      .catch(() => !stop.signal.aborted && setDrawn({ key, ok: false }));
    return () => stop.abort();
  }, [key, token, a.id, a.exists]);

  const state = drawn && drawn.key === key ? (drawn.ok ? "drawn" : "failed") : "loading";
  return (
    <div ref={box} className="relative size-full overflow-hidden bg-white" data-testid="artifact-pdf" data-state={state}>
      <canvas ref={canvas} className={cn("block w-full", state !== "drawn" && "invisible")} aria-label={`First page of ${a.title}`} />
      {state === "failed" && (
        <div className="absolute inset-0">
          <Unreadable />
        </div>
      )}
    </div>
  );
}

/** The preview box of one kind, at its fixed size. */
function PreviewBox({ a, preview, state }: { a: ArtifactRead; preview: Preview; state: ArtifactState }) {
  if (a.kind === "pdf") {
    return (
      <div className="overflow-hidden border-t border-gray-200 bg-gray-100" style={{ height: PREVIEW_PX.pdf }} data-testid="artifact-preview">
        {state === "missing" ? <Gone /> : <PdfPreview a={a} />}
      </div>
    );
  }
  if (a.kind === "image") {
    return (
      <div className="relative aspect-video border-t border-gray-200 bg-gray-100" data-testid="artifact-preview">
        {state === "missing" ? (
          <Gone />
        ) : preview.kind === "image" ? (
          <img src={preview.url} alt={a.title} className="absolute inset-0 size-full object-contain" />
        ) : preview.kind === "failed" ? (
          <Unreadable />
        ) : null}
      </div>
    );
  }
  const height = PREVIEW_PX[a.kind];
  if (!height) return null;
  const text = preview.kind === "text" ? preview.text : "";
  const cut = preview.kind === "text" && preview.cut;
  let body: ReactNode = null;
  if (state === "missing") body = <Gone />;
  else if (preview.kind === "failed") body = <Unreadable />;
  else if (preview.kind === "text" && (a.kind === "markdown" || a.kind === "text")) {
    const prose = a.kind === "markdown" ? stripMarkdown(text) : firstLines(text, 12).filter((l) => l.trim());
    body = (
      <p className="line-clamp-3 px-3 text-[12.5px] leading-[18px] text-gray-800" data-testid="artifact-excerpt">
        {prose.slice(0, 6).join(" ")}
      </p>
    );
  } else if (preview.kind === "text" && a.kind === "code") {
    body = (
      <pre className="overflow-hidden px-3 font-mono text-[11.5px] leading-4 text-gray-800" data-testid="artifact-excerpt">
        {firstLines(text, 5)
          .map((l) => l.replace(/\t/g, "  "))
          .join("\n")}
      </pre>
    );
  } else if (preview.kind === "text" && a.kind === "table") {
    const t = tableExcerpt(text, a.name, { cut });
    body = (
      <div className="px-3" data-testid="artifact-excerpt">
        <table className="w-full table-fixed text-[11.5px]">
          <tbody>
            {t.rows.map((row, i) => (
              <tr key={i} className={cn("h-[22px]", i === 0 && "font-semibold text-gray-950")}>
                {row.map((cell, j) => (
                  <td key={j} className="truncate border-b border-gray-100 pr-2 text-gray-800" title={cell}>
                    {cell}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
        <div className="mt-1 h-4 text-[11px] text-muted-foreground" data-testid="artifact-table-size">
          {tableSummary(t)}
        </div>
      </div>
    );
  }
  return (
    <div className="overflow-hidden border-t border-gray-200 bg-gray-50/60 py-2" style={{ height }} data-testid="artifact-preview">
      {body}
    </div>
  );
}

function Gone() {
  return (
    <div className="flex size-full items-center justify-center text-[12px] text-muted-foreground">
      This file no longer exists
    </div>
  );
}

function Unreadable() {
  return (
    <div className="flex size-full items-center justify-center text-[12px] text-muted-foreground">
      No preview
    </div>
  );
}

/** One artifact, as its kind is drawn. `link` opens it in the account's
 *  Artifacts app; null when that app is archived. */
export function ArtifactCard({
  sessionId,
  artifact,
  link,
}: {
  sessionId: string;
  artifact: ArtifactRead;
  link: AppLink | null;
}) {
  const a = useLiveArtifact(artifact);
  const preview = usePreview(a);
  const state = artifactState(a);
  const token = useSessionStore((s) => s.token);
  const app = useSessionStore((s) => (link ? s.applications.find((x) => x.id === link.app) : undefined));
  const openable = !!link && !!app && !app.archived;

  const pageTitle = a.kind === "html" && preview.kind === "text" ? htmlTitle(preview.text) : null;
  const size = formatSize(a.size);
  // `v3` once there is more than one version to tell apart (§5.4).
  const version = a.versions > 1 ? `v${a.version}` : null;
  const detail =
    a.kind === "html"
      ? ["Web page · opens in a sandbox", version].filter(Boolean).join(" · ")
      : [a.name, size, version].filter(Boolean).join(" · ");

  const open = (e: MouseEvent) => {
    if (!link || !openable) return;
    if (e.metaKey || e.ctrlKey) {
      void act({ do: "full", app: link.app, target: link.target ?? "" }, { by: "person" });
      return;
    }
    void act({ do: "open", sessionId, entry: { ...link, target: link.target ?? "" } }, { by: "person" });
  };

  const download = async () => {
    if (!token) return;
    const r = await fetch(`${API}/api/artifacts/${encodeURIComponent(a.id)}/content?download=1`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!r.ok) return;
    const url = URL.createObjectURL(await r.blob());
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = a.name;
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  };

  const openTitle = `Open ${a.title} in Artifacts beside the conversation (⌘/Ctrl-click: full width)`;
  const identity = (
    <>
      <span className="tile tile-plain shrink-0 text-gray-700">{GLYPH[a.kind] ?? <IconFile size={18} />}</span>
      <span className="min-w-0 flex-1 leading-snug">
        <span className="block truncate text-[13.5px] font-semibold text-gray-950" data-testid="artifact-title">
          {pageTitle ?? a.title}
        </span>
        <span className="block h-[18px] truncate text-[12px] text-muted-foreground" data-testid="artifact-detail">
          {openable ? detail : `${detail} · restore Artifacts to open it`}
        </span>
      </span>
    </>
  );

  return (
    <SessionFrame
      className={cn(FRAME, openable && "transition-colors hover:border-primary/60")}
      testId="artifact-card"
      data={{ "data-kind": a.kind, "data-state": state }}
    >
      <div className="flex h-14 items-center gap-3 px-3">
        {openable ? (
          <button
            type="button"
            onClick={open}
            className="flex min-w-0 flex-1 items-center gap-3 self-stretch text-left focus:outline-none focus-visible:underline"
            title={openTitle}
            aria-label={`Open ${a.title} beside the conversation`}
            data-testid="artifact-open"
          >
            {identity}
          </button>
        ) : (
          <span className="flex min-w-0 flex-1 items-center gap-3">{identity}</span>
        )}
        {a.kind === "code" && (
          <span
            className="shrink-0 rounded-md border border-gray-300 bg-gray-50 px-1.5 py-0.5 font-mono text-[10.5px] text-gray-700"
            data-testid="artifact-language"
          >
            {codeLanguage(a.name)}
          </span>
        )}
        <StatePill state={state} />
        {a.kind === "file" && a.exists && (
          <button
            type="button"
            onClick={download}
            className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg text-gray-600 hover:bg-gray-100 hover:text-gray-950"
            title={`Download ${a.name}`}
            aria-label={`Download ${a.name}`}
            data-testid="artifact-download"
          >
            <IconDownload size={15} />
          </button>
        )}
      </div>
      {/* The preview opens it too, for the pointer; the button above is the
          keyboard's way in, so this is not a second tab stop. */}
      <div onClick={openable ? open : undefined} className={cn(openable && "cursor-pointer")} title={openable ? openTitle : undefined}>
        <PreviewBox a={a} preview={preview} state={state} />
      </div>
    </SessionFrame>
  );
}

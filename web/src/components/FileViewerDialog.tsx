/**
 * Modal lightbox that renders a file from a conversation.
 *
 * Mounted once at the App level; opens when sessionStore.viewer is non-null,
 * on a *source* (lib/viewerSource.ts, apps-in-the-conversation.md §3.2): a
 * working-directory file (`/showme`, or the model deciding showing beats
 * quoting) or a file the user sent with a message. Every source answers the
 * same meta + bytes questions, so the renderers below never learn which one
 * they are drawing.
 *
 * Renderer dispatch (kind from the source's meta):
 *   markdown → react-markdown + remark-gfm + rehype-highlight
 *   code     → <pre><code class="language-x"> through highlight.js
 *   text     → <pre> plain
 *   image    → <img> with click-to-zoom
 *   pdf      → sandboxed <iframe>
 *   file, or text too large to render (`renderable: false`) → a card with the
 *            name, type, size and Download — a click is never a surprise
 *            download, and nothing is unopenable.
 *
 * A file among siblings (a message's attachments) steps with ← / → and a
 * horizontal swipe, and says where it is ("2 of 5"). Download is always in the
 * header; "open in a new tab" only where the bytes would be *shown* there
 * (`meta.inline`), since anywhere else the tab would just download.
 *
 * Visual reference: VM0's AttachmentLightbox
 * (vm0/turbo/apps/platform/src/views/zero-page/zero-attachment-chips.tsx)
 * — centered modal, ~1100px wide pane, dark backdrop, header w/
 * filename + actions in the top-right.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import type { KeyboardEvent, ReactNode, HTMLAttributes, TouchEvent } from "react";
import {
  IconCheck,
  IconChevronLeft,
  IconChevronRight,
  IconCopy,
  IconBookmark,
  IconBookmarkFilled,
  IconDownload,
  IconExternalLink,
  IconFile,
  IconRefresh,
  IconX,
  IconZoomIn,
  IconZoomOut,
} from "@tabler/icons-react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import rehypeHighlight from "rehype-highlight";
import rehypeKatex from "rehype-katex";
import * as DialogPrimitive from "@radix-ui/react-dialog";

import "highlight.js/styles/github.css";
import "katex/dist/katex.min.css";
import "./FileViewerDialog.css";

import type { AppLink, FileMeta } from "../api";
import { saveArtifact } from "../api/artifacts";
import { usePanelStore } from "../stores/panelStore";
import { useSessionStore } from "../stores/sessionStore";
import { cn } from "../lib/utils";
import { Button } from "./ui/button";
import {
  position,
  provisionalName,
  sourceKey,
  step,
  viewerUrls,
  type ViewerSource,
  type ViewerUrls,
} from "../lib/viewerSource";

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

// Map file extension → highlight.js language hint so the fenced
// <code> block gets the right grammar. Falls back to autodetection
// (rehype-highlight) when not in the table.
function languageHint(filename: string): string | null {
  const ext = filename.toLowerCase().split(".").pop() ?? "";
  const table: Record<string, string> = {
    py: "python",
    pyi: "python",
    js: "javascript",
    jsx: "javascript",
    ts: "typescript",
    tsx: "typescript",
    mjs: "javascript",
    cjs: "javascript",
    rs: "rust",
    go: "go",
    java: "java",
    kt: "kotlin",
    c: "c",
    h: "c",
    cpp: "cpp",
    hpp: "cpp",
    cs: "csharp",
    rb: "ruby",
    php: "php",
    swift: "swift",
    scala: "scala",
    sh: "bash",
    bash: "bash",
    zsh: "bash",
    sql: "sql",
    html: "html",
    css: "css",
    scss: "scss",
    less: "less",
    vue: "xml",
    lua: "lua",
    r: "r",
    dart: "dart",
    toml: "toml",
    yaml: "yaml",
    yml: "yaml",
    json: "json",
    xml: "xml",
    ini: "ini",
    tf: "hcl",
  };
  return table[ext] ?? null;
}

// A swipe is a mostly-horizontal drag at least this long; anything shorter
// or steeper is a tap or a scroll.
const SWIPE_MIN_PX = 50;

export function FileViewerDialog() {
  const viewer = useSessionStore((s) => s.viewer);
  const closeViewer = useSessionStore((s) => s.closeViewer);
  const showInViewer = useSessionStore((s) => s.showInViewer);
  const token = useSessionStore((s) => s.token);

  // memoized so the meta effect below doesn't refetch on every unrelated
  // store change.
  const urls = useMemo(
    () => (viewer ? viewerUrls(viewer.source, token) : null),
    [viewer, token]
  );

  const go = (delta: number) => {
    if (!viewer) return;
    const next = step(viewer.siblings, viewer.source, delta);
    if (next) showInViewer(next);
  };

  const onKeyDown = (e: KeyboardEvent) => {
    if (e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey) return;
    const target = e.target as HTMLElement;
    if (target.closest("input, textarea, [contenteditable='true']")) return;
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      go(-1);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      go(1);
    }
  };

  return (
    <DialogPrimitive.Root
      open={viewer !== null}
      onOpenChange={(next) => {
        if (!next) closeViewer();
      }}
    >
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay
          className="fixed inset-0 z-[100] bg-black/70 backdrop-blur-sm data-[state=open]:animate-in data-[state=open]:fade-in-0"
        />
        <DialogPrimitive.Content
          aria-describedby={undefined}
          onKeyDown={onKeyDown}
          className={cn(
            "fixed left-[50%] top-[50%] z-[100] flex flex-col",
            "translate-x-[-50%] translate-y-[-50%]",
            "w-[min(1100px,95vw)] h-[min(85vh,900px)]",
            "rounded-xl border border-border bg-card shadow-2xl",
            "focus:outline-none"
          )}
        >
          {viewer && urls ? (
            <FileViewerInner
              key={sourceKey(viewer.source)}
              source={viewer.source}
              siblings={viewer.siblings}
              urls={urls}
              token={token}
              onStep={go}
              onClose={closeViewer}
            />
          ) : null}
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}

interface InnerProps {
  source: ViewerSource;
  siblings: ViewerSource[];
  urls: ViewerUrls;
  token: string;
  onStep: (delta: number) => void;
  onClose: () => void;
}

const HEADER_BUTTON =
  "flex items-center justify-center size-8 rounded-md text-muted-foreground hover:text-foreground hover:bg-accent transition-colors disabled:opacity-40 disabled:pointer-events-none";

function FileViewerInner({ source, siblings, urls, token, onStep, onClose }: InnerProps) {
  const [meta, setMeta] = useState<FileMeta | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const swipeFrom = useRef<{ x: number; y: number } | null>(null);

  // 1) Fetch metadata first. The frontend dispatches its renderer
  //    off `kind`, and we want a clear error before we'd otherwise
  //    show a "loading" spinner that never resolves.
  useEffect(() => {
    let cancelled = false;
    setMeta(null);
    setError(null);
    (async () => {
      try {
        const res = await fetch(urls.meta, {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!res.ok) {
          const body = await res.text().catch(() => "");
          let msg = body;
          try {
            msg = JSON.parse(body).detail ?? body;
          } catch {
            // body wasn't JSON — fall back to the raw text
          }
          throw new Error(msg || `HTTP ${res.status}`);
        }
        const m = (await res.json()) as FileMeta;
        if (!cancelled) setMeta(m);
      } catch (e) {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [urls.meta, token, reloadKey]);

  const filename = meta?.name || provisionalName(source);
  const at = position(siblings, source);
  const counted = siblings.length > 1 && at >= 0;

  const onTouchStart = (e: TouchEvent) => {
    const t = e.touches[0];
    swipeFrom.current = e.touches.length === 1 ? { x: t.clientX, y: t.clientY } : null;
  };
  const onTouchEnd = (e: TouchEvent) => {
    const from = swipeFrom.current;
    swipeFrom.current = null;
    if (!from || !counted) return;
    // A zoomed image or a wide code line scrolls sideways under the finger;
    // that drag is the content's, not a request for the next file.
    const pane = e.currentTarget as HTMLElement;
    if (pane.scrollWidth > pane.clientWidth) return;
    const t = e.changedTouches[0];
    const dx = t.clientX - from.x;
    const dy = t.clientY - from.y;
    if (Math.abs(dx) < SWIPE_MIN_PX || Math.abs(dx) < Math.abs(dy) * 2) return;
    onStep(dx < 0 ? 1 : -1);
  };

  return (
    <>
      <header className="flex items-center gap-3 border-b border-border px-5 py-3">
        <IconFile size={18} className="text-muted-foreground shrink-0" />
        <div className="min-w-0 flex-1">
          <DialogPrimitive.Title className="text-sm font-semibold text-foreground truncate">
            {filename || "\u00a0"}
          </DialogPrimitive.Title>
          {source.kind === "workspace" && source.path !== filename && (
            <div className="text-xs text-muted-foreground truncate font-mono">
              {source.path}
            </div>
          )}
        </div>
        {meta && (
          <span className="text-xs text-muted-foreground shrink-0">
            {formatBytes(meta.size)}
          </span>
        )}
        {counted && (
          <div className="flex items-center gap-1 shrink-0">
            <button
              type="button"
              onClick={() => onStep(-1)}
              disabled={at === 0}
              className={HEADER_BUTTON}
              title="Previous file (←)"
              aria-label="Previous file"
            >
              <IconChevronLeft size={16} />
            </button>
            <span
              className="text-xs tabular-nums text-muted-foreground"
              data-testid="viewer-position"
            >
              {at + 1} of {siblings.length}
            </span>
            <button
              type="button"
              onClick={() => onStep(1)}
              disabled={at === siblings.length - 1}
              className={HEADER_BUTTON}
              title="Next file (→)"
              aria-label="Next file"
            >
              <IconChevronRight size={16} />
            </button>
          </div>
        )}
        {source.kind === "workspace" && meta && (
          <SaveArtifactButton
            sessionId={source.sessionId}
            path={source.path}
            token={token}
            onOpened={onClose}
          />
        )}
        <button
          type="button"
          onClick={() => setReloadKey((k) => k + 1)}
          className={HEADER_BUTTON}
          title="Reload"
          aria-label="Reload file"
        >
          <IconRefresh size={16} />
        </button>
        {meta?.inline && (
          <a
            href={urls.bytes}
            target="_blank"
            rel="noreferrer"
            className={HEADER_BUTTON}
            title="Open in new tab"
            aria-label="Open in new tab"
          >
            <IconExternalLink size={16} />
          </a>
        )}
        <a
          href={urls.download}
          download={filename || undefined}
          className={HEADER_BUTTON}
          title="Download"
          aria-label="Download file"
        >
          <IconDownload size={16} />
        </a>
        <button
          type="button"
          onClick={onClose}
          className={HEADER_BUTTON}
          title="Close"
          aria-label="Close"
        >
          <IconX size={18} />
        </button>
      </header>

      <div
        className="flex-1 min-h-0 overflow-auto bg-background"
        onTouchStart={onTouchStart}
        onTouchEnd={onTouchEnd}
      >
        {error ? (
          <FileError message={error} />
        ) : !meta ? (
          <FileLoading />
        ) : (
          <FileBody
            meta={meta}
            urls={urls}
            token={token}
            reloadKey={reloadKey}
          />
        )}
      </div>
    </>
  );
}

function FileLoading() {
  return (
    <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
      Loading…
    </div>
  );
}

function FileError({ message }: { message: string }) {
  return (
    <div className="flex h-full items-center justify-center px-6">
      <div className="max-w-md rounded-lg border border-destructive/30 bg-destructive/5 px-4 py-3 text-sm text-destructive">
        <div className="font-semibold mb-1">Couldn't open file</div>
        <div className="whitespace-pre-wrap break-words">{message}</div>
      </div>
    </div>
  );
}

interface BodyProps {
  meta: FileMeta;
  urls: ViewerUrls;
  token: string;
  reloadKey: number;
}

function FileBody({ meta, urls, token, reloadKey }: BodyProps) {
  if (!meta.renderable) return <FileCard meta={meta} downloadUrl={urls.download} />;
  if (meta.kind === "image") return <ImageBody bytesUrl={urls.bytes} alt={meta.name} />;
  if (meta.kind === "pdf") return <PdfBody bytesUrl={urls.bytes} />;
  return (
    <TextBody
      meta={meta}
      bytesUrl={urls.bytes}
      token={token}
      reloadKey={reloadKey}
    />
  );
}

/** A file the viewer does not draw — a kind it has no renderer for, or text
 * too large to put in the page — is still *opened*: what it is, and a way to
 * save it. */
/** "Save as artifact" (apps-in-the-conversation.md §6.3): keep a file the
 * viewer opened in the Artifacts app (`origin=user`). Once saved, the same
 * button opens it there, beside the conversation. Uploads have none — every
 * upload already is one (§6.2). */
function SaveArtifactButton({
  sessionId,
  path,
  token,
  onOpened,
}: {
  sessionId: string;
  path: string;
  token: string;
  onOpened: () => void;
}) {
  const [state, setState] = useState<
    | { kind: "idle" }
    | { kind: "saving" }
    | { kind: "saved"; link: AppLink | null }
    | { kind: "failed"; reason: string }
  >({ kind: "idle" });

  const onClick = async () => {
    if (state.kind === "saving") return;
    if (state.kind === "saved") {
      if (!state.link) return;
      usePanelStore.getState().open(sessionId, { ...state.link, target: state.link.target ?? "" });
      onOpened();
      return;
    }
    setState({ kind: "saving" });
    try {
      const saved = await saveArtifact(token, sessionId, path);
      setState({ kind: "saved", link: saved.link ?? null });
    } catch (e) {
      setState({ kind: "failed", reason: e instanceof Error ? e.message : String(e) });
    }
  };

  const saved = state.kind === "saved";
  const label = saved
    ? state.link
      ? "Saved — open it in Artifacts"
      : "Saved to Artifacts"
    : state.kind === "failed"
      ? `Couldn't save: ${state.reason}`
      : "Save as artifact";
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={state.kind === "saving" || (saved && !state.link)}
      className={cn(HEADER_BUTTON, saved && "text-primary hover:text-primary", state.kind === "failed" && "text-destructive")}
      title={label}
      aria-label={label}
      data-testid="save-artifact"
    >
      {saved ? <IconBookmarkFilled size={16} /> : <IconBookmark size={16} />}
    </button>
  );
}

function FileCard({ meta, downloadUrl }: { meta: FileMeta; downloadUrl: string }) {
  const why =
    meta.kind === "file"
      ? "This kind of file can't be previewed here."
      : "This file is too large to preview here.";
  return (
    <div className="flex h-full items-center justify-center px-6" data-testid="viewer-file-card">
      <div className="flex w-full max-w-sm flex-col items-center gap-3 rounded-lg border border-border bg-card px-6 py-8 text-center">
        <IconFile size={40} className="text-muted-foreground" stroke={1.25} />
        <div className="min-w-0 max-w-full">
          <div className="truncate text-sm font-semibold text-foreground">{meta.name}</div>
          <div className="mt-0.5 text-xs text-muted-foreground font-mono">
            {meta.mime_type.split(";")[0]} · {formatBytes(meta.size)}
          </div>
        </div>
        <p className="text-xs text-muted-foreground">{why}</p>
        <Button asChild size="sm">
          <a href={downloadUrl} download={meta.name}>
            <IconDownload />
            Download
          </a>
        </Button>
      </div>
    </div>
  );
}

function ImageBody({ bytesUrl, alt }: { bytesUrl: string; alt: string }) {
  const [zoomed, setZoomed] = useState(false);
  return (
    <div className="flex h-full items-center justify-center p-6">
      <button
        type="button"
        onClick={() => setZoomed((z) => !z)}
        className="group relative max-h-full max-w-full focus:outline-none"
        aria-label={zoomed ? "Zoom out" : "Zoom in"}
      >
        <img
          src={bytesUrl}
          alt={alt}
          className={cn(
            "block rounded-md shadow-md transition-transform",
            zoomed ? "max-h-none max-w-none cursor-zoom-out" : "max-h-[70vh] max-w-full object-contain cursor-zoom-in"
          )}
        />
        <span className="absolute right-2 top-2 flex items-center justify-center size-7 rounded-full bg-black/50 text-white opacity-0 transition-opacity group-hover:opacity-100">
          {zoomed ? <IconZoomOut size={14} /> : <IconZoomIn size={14} />}
        </span>
      </button>
    </div>
  );
}

function PdfBody({ bytesUrl }: { bytesUrl: string }) {
  // sandbox + same-origin: the file is served by our own backend, so
  // same-origin is required for the browser's PDF viewer to use the
  // bytes. allow-scripts lets the viewer's toolbar function.
  return (
    <iframe
      src={bytesUrl}
      title="PDF preview"
      className="block h-full w-full border-0 bg-white"
      sandbox="allow-same-origin allow-scripts"
    />
  );
}

interface TextBodyProps {
  meta: FileMeta;
  bytesUrl: string;
  token: string;
  reloadKey: number;
}

function TextBody({ meta, bytesUrl, token, reloadKey }: TextBodyProps) {
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setText(null);
    setError(null);
    (async () => {
      try {
        const res = await fetch(bytesUrl, {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!res.ok) {
          throw new Error(`HTTP ${res.status}`);
        }
        const body = await res.text();
        if (!cancelled) setText(body);
      } catch (e) {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bytesUrl, token, reloadKey]);

  if (error) return <FileError message={error} />;
  if (text === null) return <FileLoading />;
  if (meta.kind === "markdown") return <MarkdownBody text={text} />;
  if (meta.kind === "code") return <CodeBody text={text} path={meta.name} />;
  return <PlainTextBody text={text} />;
}

/**
 * Custom renderer for fenced code blocks inside markdown bodies.
 *
 * react-markdown calls our `pre` renderer for ```fenced blocks. The
 * standard inline `<code>` (without surrounding <pre>) is left alone —
 * we only enhance block-level code. Inside the pre we expect a single
 * <code class="language-xxx"> child (this is how rehype-highlight emits).
 *
 * We add two affordances GitHub gets right and we want here:
 *   - A language badge in the top-right showing the parsed language.
 *   - A copy-to-clipboard button next to it (icon-only, hover-revealed
 *     on desktop, always visible on touch).
 *
 * We extract the language and the raw code text from the child <code>
 * element so the copy button puts the *unhighlighted* source on the
 * clipboard (not the syntax-highlighted span soup).
 */
function MarkdownPreBlock({ children, className, ...rest }: HTMLAttributes<HTMLPreElement>) {
  const [copied, setCopied] = useState(false);

  // Drill into the <code> child to extract language + raw text. children
  // from react-markdown is normally a single React element; we defend
  // against null/array shapes.
  const code = Array.isArray(children) ? children[0] : children;
  let language: string | null = null;
  let rawText = "";
  if (
    code &&
    typeof code === "object" &&
    "props" in code &&
    code.props
  ) {
    const codeProps = code.props as { className?: string; children?: ReactNode };
    const m = (codeProps.className ?? "").match(/language-([\w-]+)/);
    language = m ? m[1] : null;
    rawText = extractText(codeProps.children);
  }

  const copy = async () => {
    if (!rawText) return;
    try {
      await navigator.clipboard.writeText(rawText);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1400);
    } catch {
      // Old browsers w/o clipboard API: ignore silently.
    }
  };

  return (
    <div className="md-codeblock group relative my-4">
      <div className="md-codeblock-toolbar absolute right-2 top-2 flex items-center gap-1 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
        {language && (
          <span className="md-codeblock-lang inline-flex items-center rounded border border-border bg-card/90 px-1.5 py-0.5 text-[10px] font-mono uppercase tracking-wider text-muted-foreground">
            {language}
          </span>
        )}
        <button
          type="button"
          onClick={copy}
          aria-label={copied ? "Copied" : "Copy code"}
          title={copied ? "Copied" : "Copy"}
          className="md-codeblock-copy inline-flex items-center justify-center size-6 rounded border border-border bg-card/90 text-muted-foreground hover:text-foreground hover:bg-card transition-colors"
        >
          {copied ? <IconCheck size={12} /> : <IconCopy size={12} />}
        </button>
      </div>
      <pre className={className} {...rest}>
        {children}
      </pre>
    </div>
  );
}

/** Flatten react-markdown's `children` into a plain string suitable
 *  for clipboard. Handles strings, arrays, and elements with their
 *  own children (e.g. highlight.js spans). */
function extractText(node: ReactNode): string {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(extractText).join("");
  if (typeof node === "object" && "props" in node && node.props) {
    return extractText((node.props as { children?: ReactNode }).children);
  }
  return "";
}

const MARKDOWN_COMPONENTS: Components = {
  pre: MarkdownPreBlock,
};

function MarkdownBody({ text }: { text: string }) {
  return (
    <article className="markdown md-github prose prose-sm max-w-none px-8 py-6">
      <Markdown
        remarkPlugins={[remarkGfm, remarkMath]}
        rehypePlugins={[
          [rehypeHighlight, { ignoreMissing: true }],
          rehypeKatex,
        ]}
        components={MARKDOWN_COMPONENTS}
      >
        {text}
      </Markdown>
    </article>
  );
}

function CodeBody({ text, path }: { text: string; path: string }) {
  const lang = languageHint(path);
  // rehype-highlight isn't used here — we feed text directly to
  // highlight.js to render a bare code file. Keep highlighting in
  // a `useEffect`-driven ref so React doesn't have to re-render
  // hundreds of <span>s on each parent state change.
  const ref = useRef<HTMLElement | null>(null);
  useEffect(() => {
    let cancelled = false;
    (async () => {
      const hljs = (await import("highlight.js")).default;
      if (cancelled || !ref.current) return;
      const result = lang
        ? hljs.highlight(text, { language: lang, ignoreIllegals: true })
        : hljs.highlightAuto(text);
      ref.current.innerHTML = result.value;
    })();
    return () => {
      cancelled = true;
    };
  }, [text, lang]);

  return (
    <pre className="hljs m-0 px-6 py-5 text-xs font-mono leading-relaxed bg-card overflow-x-auto">
      <code ref={ref} className={lang ? `language-${lang}` : undefined}>
        {text}
      </code>
    </pre>
  );
}

function PlainTextBody({ text }: { text: string }) {
  return (
    <pre className="m-0 px-6 py-5 text-xs font-mono leading-relaxed text-foreground bg-card whitespace-pre-wrap break-words overflow-x-auto">
      {text}
    </pre>
  );
}

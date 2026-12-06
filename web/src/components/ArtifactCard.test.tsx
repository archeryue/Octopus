/**
 * An artifact drawn as what it is (app-tools-and-cards.md §7.2): a picture,
 * an excerpt, a table's corner, a page's title — each in a box whose size is
 * fixed before its preview arrives — and live (§7.1): missing, or edited
 * since it was published.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// pdf.js is loaded from /vendor/pdfjs in a browser; here, a stand-in that
// records what it was asked to draw.
const renderFirstPage = vi.fn(async () => ({ pages: 3 }));
vi.mock("../lib/pdfjs", () => ({ renderFirstPage: (...args: unknown[]) => renderFirstPage(...(args as [])) }));
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import type { ArtifactRead } from "../api";
import { ArtifactCard, PREVIEW_PX } from "./ArtifactCard";
import { MessageBubble } from "./MessageBubble";
import { usePanelStore } from "../stores/panelStore";
import { useSessionStore, type Application, type Message } from "../stores/sessionStore";

const ARTIFACTS = {
  id: "art",
  name: "Artifacts",
  icon: "🗂",
  icon_src: null,
  status: "ready",
  archived: false,
} as unknown as Application;

const LINK = { app: "art", target: "#/a/x1", title: "Q3 memo", subtitle: "Artifacts" };

function artifact(over: Partial<ArtifactRead>): ArtifactRead {
  return {
    id: "x1",
    session_id: "s1",
    origin: "agent",
    title: "Q3 memo",
    name: "q3.md",
    path: "out/q3.md",
    kind: "markdown",
    mime_type: "text/markdown",
    created_at: "2026-12-05T10:00:00Z",
    updated_at: "2026-12-05T10:00:00Z",
    exists: true,
    size: 2048,
    modified_at: "2026-12-05T09:59:00Z",
    renderable: true,
    version: 1,
    versions: 1,
    edited: false,
    thumbnail: null,
    ...over,
  } as ArtifactRead;
}

/** The server: the artifact's description, and its bytes. */
function serve(a: ArtifactRead, body: string | Uint8Array, opts: { total?: number } = {}) {
  const seen: { url: string; headers: Record<string, string> }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      seen.push({ url, headers: (init?.headers ?? {}) as Record<string, string> });
      if (url.endsWith(`/api/artifacts/${a.id}`)) return new Response(JSON.stringify(a));
      if (url.includes(`/api/artifacts/${a.id}/thumbnail`)) {
        return new Response(new Uint8Array([0x52, 0x49, 0x46, 0x46]).buffer, { headers: { "Content-Type": "image/webp" } });
      }
      if (url.includes(`/api/artifacts/${a.id}/content`)) {
        const headers: Record<string, string> = {};
        if (opts.total !== undefined) headers["Content-Range"] = `bytes 0-${(body as string).length - 1}/${opts.total}`;
        return new Response(typeof body === "string" ? body : new Uint8Array(body).buffer, { status: opts.total !== undefined ? 206 : 200, headers });
      }
      return new Response("{}", { status: 404 });
    })
  );
  return seen;
}

function show(a: ArtifactRead, link: typeof LINK | null = LINK) {
  return render(<ArtifactCard sessionId="s1" artifact={a} link={link} />);
}

beforeEach(() => {
  useSessionStore.setState({ applications: [ARTIFACTS], artifacts: {}, token: "tok", mainView: "chat" });
  usePanelStore.setState({ panels: {} });
  // jsdom has no object URLs; the card only needs one to put in a src.
  URL.createObjectURL = vi.fn(() => "blob:preview");
  URL.revokeObjectURL = vi.fn();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("an artifact card, by kind", () => {
  it("document: the opening prose, read from the first 8 KB, in a box sized before it arrives", async () => {
    const a = artifact({});
    const seen = serve(a, "# Q3 memo\n\nRevenue **grew** 12%.\n\n- see [sheet](s.csv)", { total: 20000 });
    show(a);
    const box = screen.getByTestId("artifact-preview");
    expect(box.style.height).toBe(`${PREVIEW_PX.markdown}px`);
    await waitFor(() => expect(screen.getByTestId("artifact-excerpt")).toHaveTextContent("Q3 memo Revenue grew 12%. see sheet"));
    expect(screen.getByTestId("artifact-preview").style.height).toBe(`${PREVIEW_PX.markdown}px`);
    const content = seen.find((s) => s.url.includes("/content"))!;
    expect(content.headers.Range).toBe("bytes=0-8191");
    expect(content.headers.Authorization).toBe("Bearer tok");
    expect(content.url).not.toContain("tok");
    expect(screen.getByTestId("artifact-detail")).toHaveTextContent("q3.md · 2.0 KB");
  });

  it("code: the language and the first five lines", async () => {
    const a = artifact({ kind: "code", name: "build.py", title: "Build script" });
    serve(a, "import os\nimport sys\n\ndef main():\n    print(1)\n    print(2)\n");
    show(a);
    expect(screen.getByTestId("artifact-language")).toHaveTextContent("Python");
    await waitFor(() => expect(screen.getByTestId("artifact-excerpt").textContent).toBe("import os\nimport sys\n\ndef main():\n    print(1)"));
  });

  it("table: the corner of the CSV and its size", async () => {
    const a = artifact({ kind: "table", name: "sales.csv", title: "Sales" });
    serve(a, "region,q1,q2,q3,q4,total\nEU,1,2,3,4,10\nUS,5,6,7,8,26\nAPAC,1,1,1,1,4\nLATAM,2,2,2,2,8\n");
    show(a);
    await waitFor(() => expect(screen.getByTestId("artifact-table-size")).toHaveTextContent("4 rows × 6 columns"));
    const rows = screen.getByTestId("artifact-excerpt").querySelectorAll("tr");
    expect(rows).toHaveLength(4);
    expect(rows[0].querySelectorAll("td")).toHaveLength(4);
  });

  it("image: its thumbnail at the card's size, never the original, in a 16:9 box", async () => {
    const a = artifact({ kind: "image", name: "chart.png", title: "Chart", mime_type: "image/png", thumbnail: "2048-1733" });
    const seen = serve(a, new Uint8Array([0x89, 0x50, 0x4e, 0x47]));
    show(a);
    expect(screen.getByTestId("artifact-preview")).toHaveClass("aspect-video");
    await waitFor(() => expect(screen.getByRole("img")).toHaveAttribute("src", "blob:preview"));
    const thumb = seen.find((s) => s.url.includes("/thumbnail"))!;
    expect(thumb.url).toContain("/api/artifacts/x1/thumbnail?k=2048-1733&w=960");
    expect(thumb.headers.Authorization).toBe("Bearer tok");
    expect(seen.some((s) => s.url.includes("/content"))).toBe(false);
  });

  it("image without a thumbnail (an SVG): its own bytes", async () => {
    const a = artifact({ kind: "image", name: "logo.svg", title: "Logo", mime_type: "image/svg+xml", thumbnail: null });
    const seen = serve(a, "<svg xmlns='http://www.w3.org/2000/svg'/>");
    show(a);
    await waitFor(() => expect(screen.getByRole("img")).toHaveAttribute("src", "blob:preview"));
    const content = seen.find((s) => s.url.includes("/content"))!;
    expect(content.headers.Range).toBeUndefined();
  });

  it("page: its title, and no live preview", async () => {
    const a = artifact({ kind: "html", name: "report.html", title: "report.html" });
    serve(a, "<html><head><title>Quarterly report</title></head><body><script>x()</script>");
    const { container } = show(a);
    await waitFor(() => expect(screen.getByTestId("artifact-title")).toHaveTextContent("Quarterly report"));
    expect(screen.getByTestId("artifact-detail")).toHaveTextContent("Web page · opens in a sandbox");
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.queryByTestId("artifact-preview")).toBeNull();
  });

  it("PDF: its first page, drawn by pdf.js from ranges, in a box sized before it arrives", async () => {
    renderFirstPage.mockClear();
    const a = artifact({ kind: "pdf", name: "deck.pdf", title: "Deck", size: 3 * 1024 * 1024 });
    const seen = serve(a, "");
    show(a);
    expect(screen.getByTestId("artifact-detail")).toHaveTextContent("deck.pdf · 3.0 MB");
    expect(screen.getByTestId("artifact-preview").style.height).toBe(`${PREVIEW_PX.pdf}px`);
    await waitFor(() => expect(screen.getByTestId("artifact-pdf")).toHaveAttribute("data-state", "drawn"));
    const [url, token, canvas] = renderFirstPage.mock.calls[0] as unknown as [string, string, HTMLCanvasElement];
    expect(url).toMatch(/\/api\/artifacts\/x1\/content$/);
    expect(token).toBe("tok");
    expect(canvas.tagName).toBe("CANVAS");
    // pdf.js reads the bytes itself, by range; the card never fetches them whole.
    expect(seen.some((s) => s.url.includes("/content"))).toBe(false);
  });

  it("PDF it cannot draw: says so in the same box", async () => {
    renderFirstPage.mockRejectedValueOnce(new Error("Invalid PDF structure"));
    const a = artifact({ kind: "pdf", name: "broken.pdf", title: "Broken" });
    serve(a, "");
    show(a);
    await waitFor(() => expect(screen.getByTestId("artifact-pdf")).toHaveAttribute("data-state", "failed"));
    expect(screen.getByTestId("artifact-preview")).toHaveTextContent("No preview");
  });

  it("file: a download, fetched with the bearer rather than a token in a URL", async () => {
    const a = artifact({ kind: "file", name: "data.bin", title: "Data" });
    const seen = serve(a, new Uint8Array([1, 2, 3]));
    show(a);
    fireEvent.click(screen.getByTestId("artifact-download"));
    await waitFor(() => expect(seen.some((s) => s.url.endsWith("/content?download=1"))).toBe(true));
    const dl = seen.find((s) => s.url.endsWith("/content?download=1"))!;
    expect(dl.headers.Authorization).toBe("Bearer tok");
  });
});

describe("an artifact card is live", () => {
  it("keeps its shape when the file has gone, and says so", async () => {
    const a = artifact({ exists: false, size: null, modified_at: null });
    const seen = serve(a, "");
    show(a);
    expect(screen.getByTestId("artifact-card")).toHaveAttribute("data-state", "missing");
    expect(screen.getByTestId("artifact-state")).toHaveTextContent("Missing");
    expect(screen.getByTestId("artifact-preview")).toHaveTextContent("This file no longer exists");
    expect(screen.getByTestId("artifact-preview").style.height).toBe(`${PREVIEW_PX.markdown}px`);
    await waitFor(() => expect(seen.length).toBeGreaterThan(0));
    expect(seen.some((s) => s.url.includes("/content"))).toBe(false);
  });

  it("names its version once there is more than one", async () => {
    const a = artifact({ version: 3, versions: 3 });
    serve(a, "x");
    show(a);
    expect(screen.getByTestId("artifact-detail")).toHaveTextContent("q3.md · 2.0 KB · v3");
    await waitFor(() => expect(screen.getByTestId("artifact-excerpt")).toBeTruthy());
  });

  it("says when the file was written since it was published, and reads it again", async () => {
    const a = artifact({});
    const seen = serve(a, "First draft.");
    show(a);
    await waitFor(() => expect(screen.getByTestId("artifact-excerpt")).toHaveTextContent("First draft."));
    // The mount's refresh has landed, so it cannot overwrite what follows.
    await waitFor(() => expect(useSessionStore.getState().artifacts.x1).toBeTruthy());
    expect(screen.queryByTestId("artifact-state")).toBeNull();
    const reads = seen.filter((s) => s.url.includes("/content")).length;
    act(() => useSessionStore.getState().upsertArtifact({ ...a, edited: true, modified_at: "2026-12-05T11:00:00Z" }));
    expect(screen.getByTestId("artifact-state")).toHaveTextContent("Edited");
    await waitFor(() => expect(seen.filter((s) => s.url.includes("/content")).length).toBe(reads + 1));
  });

  it("refreshes what an old transcript says from the server on mount", async () => {
    const stale = artifact({});
    serve({ ...stale, exists: false }, "");
    show(stale);
    await waitFor(() => expect(screen.getByTestId("artifact-state")).toHaveTextContent("Missing"));
  });
});

describe("opening it", () => {
  it("opens in Artifacts beside the chat, from the header or the preview", async () => {
    const a = artifact({});
    serve(a, "x");
    show(a);
    fireEvent.click(screen.getByTestId("artifact-open"));
    expect(usePanelStore.getState().panels.s1?.at(-1)).toMatchObject({ app: "art", target: "#/a/x1" });
    usePanelStore.setState({ panels: {} });
    fireEvent.click(screen.getByTestId("artifact-preview"));
    expect(usePanelStore.getState().panels.s1?.at(-1)).toMatchObject({ target: "#/a/x1" });
    fireEvent.click(screen.getByTestId("artifact-open"), { metaKey: true });
    expect(useSessionStore.getState()).toMatchObject({ mainView: "application", activeApplicationId: "art" });
    await waitFor(() => expect(screen.getByTestId("artifact-excerpt")).toBeTruthy());
  });

  it("is a card, not a button, when there is no Artifacts app to open it in", async () => {
    const a = artifact({});
    serve(a, "x");
    show(a, null);
    expect(screen.queryByTestId("artifact-open")).toBeNull();
    expect(screen.getByTestId("artifact-detail")).toHaveTextContent("restore Artifacts to open it");
    await waitFor(() => expect(screen.getByTestId("artifact-excerpt")).toBeTruthy());
  });
});

describe("in the conversation", () => {
  it("is what a publish answer draws, by the artifact's kind", async () => {
    const a = artifact({ kind: "code", name: "x.ts", title: "Helper" });
    serve(a, "export const x = 1;\n");
    const publish: Message = {
      role: "assistant",
      type: "tool_use",
      tool_name: "mcp__artifacts__publish",
      tool_use_id: "toolu_7",
      tool_input: { path: "x.ts" },
    };
    const reply: Message = {
      role: "user",
      type: "tool_result",
      tool_use_id: "toolu_7",
      content: JSON.stringify({ artifact: a, link: LINK, note: "…" }),
    };
    useSessionStore.setState({ messages: { s1: [publish, reply] } });
    render(<MessageBubble message={publish} sessionId="s1" />);
    expect(screen.getByTestId("artifact-card")).toHaveAttribute("data-kind", "code");
    await waitFor(() => expect(screen.getByTestId("artifact-excerpt")).toHaveTextContent("export const x = 1;"));
  });
});

/**
 * Renderer-dispatch tests for FileViewerDialog.
 *
 * The dialog hits two endpoints — /meta returns the `kind` (which
 * picks the renderer), then /files returns the bytes. We mock
 * window.fetch so each test can stub a specific kind without
 * needing a real backend. The relationship between extension and
 * kind is enforced server-side and covered by tests/test_file_viewer.py;
 * here we only verify the frontend acts on kind correctly.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { FileViewerDialog } from "./FileViewerDialog";
import { useSessionStore } from "../stores/sessionStore";
import { usePanelStore } from "../stores/panelStore";

interface MetaPayload {
  kind: "markdown" | "code" | "text" | "image" | "pdf" | "file";
  mime_type: string;
  size: number;
  renderable?: boolean;
  inline?: boolean;
}

function mockFetch(meta: MetaPayload, body: string) {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();
    // Keep the requested path in the response so CodeBody can infer
    // the language hint from the extension (e.g. main.py → python). An
    // upload is named by its id here.
    const match = url.match(/[?&]path=([^&]+)/) ?? url.match(/attachments\/([^/?]+)/);
    const reqPath = match ? decodeURIComponent(match[1]) : "test";
    if (url.includes("/meta?")) {
      const name = reqPath.split("/").pop();
      const payload = { path: reqPath, name, renderable: true, inline: false, ...meta };
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return new Response(body, {
      status: 200,
      headers: { "content-type": meta.mime_type },
    });
  });
}

beforeEach(() => {
  useSessionStore.setState({ token: "tok", viewer: null });
});

afterEach(() => {
  cleanup();
  useSessionStore.setState({ viewer: null });
  vi.restoreAllMocks();
});

describe("FileViewerDialog", () => {
  it("renders nothing while viewer state is null", () => {
    render(<FileViewerDialog />);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("renders markdown body for kind=markdown", async () => {
    vi.stubGlobal(
      "fetch",
      mockFetch(
        { kind: "markdown", mime_type: "text/markdown; charset=utf-8", size: 22 },
        "# Hello\n\nWorld."
      )
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "doc.md"));

    // The H1 the markdown renderer produces
    await waitFor(() =>
      expect(screen.getByRole("heading", { name: "Hello" })).toBeInTheDocument()
    );
  });

  it("renders <img> for kind=image", async () => {
    vi.stubGlobal(
      "fetch",
      mockFetch(
        { kind: "image", mime_type: "image/png", size: 1024, inline: true },
        "ignored-binary"
      )
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "shot.png"));

    await waitFor(() => {
      const img = document.querySelector("img");
      expect(img).not.toBeNull();
      expect(img!.getAttribute("src")).toContain("/files?path=shot.png");
      expect(img!.getAttribute("src")).toContain("token=tok");
    });
  });

  it("renders sandboxed <iframe> for kind=pdf", async () => {
    vi.stubGlobal(
      "fetch",
      mockFetch(
        { kind: "pdf", mime_type: "application/pdf", size: 8000, inline: true },
        "ignored"
      )
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "doc.pdf"));

    await waitFor(() => {
      const iframe = document.querySelector("iframe");
      expect(iframe).not.toBeNull();
      expect(iframe!.getAttribute("src")).toContain("/files?path=doc.pdf");
      expect(iframe!.getAttribute("sandbox")).toContain("allow-same-origin");
    });
  });

  it("renders <pre><code> for kind=code", async () => {
    vi.stubGlobal(
      "fetch",
      mockFetch(
        { kind: "code", mime_type: "text/plain; charset=utf-8", size: 14 },
        "def main():\n    pass\n"
      )
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "main.py"));

    await waitFor(() => {
      const code = document.querySelector("pre code");
      expect(code).not.toBeNull();
      expect(code!.textContent).toContain("def main");
      expect(code!.className).toContain("language-python");
    });
  });

  it("renders plain <pre> for kind=text", async () => {
    vi.stubGlobal(
      "fetch",
      mockFetch(
        { kind: "text", mime_type: "text/plain; charset=utf-8", size: 5 },
        "logged"
      )
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "out.log"));

    await waitFor(() => {
      // text body is a bare <pre> with text directly inside (no <code>)
      const pres = document.querySelectorAll("pre");
      const match = Array.from(pres).find(
        (p) => p.querySelector("code") === null && p.textContent?.includes("logged")
      );
      expect(match).toBeDefined();
    });
  });

  it("shows an error when the meta endpoint returns 404", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ detail: "File not found: nope.md" }), {
          status: 404,
          headers: { "content-type": "application/json" },
        })
      )
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "nope.md"));

    await waitFor(() =>
      expect(screen.getByText(/Couldn't open file/i)).toBeInTheDocument()
    );
    expect(screen.getByText(/File not found/i)).toBeInTheDocument();
  });

  it("closes when the close button is clicked", async () => {
    vi.stubGlobal(
      "fetch",
      mockFetch(
        { kind: "text", mime_type: "text/plain; charset=utf-8", size: 1 },
        "x"
      )
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "x.txt"));

    await waitFor(() => expect(document.querySelector("pre")).not.toBeNull());
    const closeBtn = screen.getByRole("button", { name: /close/i });
    act(() => closeBtn.click());
    expect(useSessionStore.getState().viewer).toBeNull();
  });

  it("opens a file it cannot draw to a card that downloads it", async () => {
    vi.stubGlobal(
      "fetch",
      mockFetch(
        { kind: "file", mime_type: "application/zip", size: 2048, renderable: false },
        "ignored"
      )
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "out/data.zip"));

    const card = await screen.findByTestId("viewer-file-card");
    expect(card).toHaveTextContent("data.zip");
    expect(card).toHaveTextContent("application/zip · 2.0 KB");
    expect(card).toHaveTextContent(/can't be previewed/);
    const link = screen.getByRole("link", { name: "Download" });
    expect(link.getAttribute("href")).toContain("/files?path=out%2Fdata.zip&download=1");
    expect(link.getAttribute("download")).toBe("data.zip");
    // Its bytes were never fetched to be drawn.
    const calls = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls;
    expect(calls).toHaveLength(1);
  });

  it("says a renderable kind that is too large is too large", async () => {
    vi.stubGlobal(
      "fetch",
      mockFetch(
        { kind: "markdown", mime_type: "text/markdown; charset=utf-8", size: 3e6, renderable: false },
        "ignored"
      )
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "big.md"));
    expect(await screen.findByTestId("viewer-file-card")).toHaveTextContent(/too large/);
  });

  it("downloads from the header, and opens a new tab only where the file would be shown", async () => {
    vi.stubGlobal(
      "fetch",
      mockFetch({ kind: "text", mime_type: "text/plain; charset=utf-8", size: 1 }, "x")
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "x.txt"));
    await waitFor(() => expect(document.querySelector("pre")).not.toBeNull());
    const download = screen.getByRole("link", { name: "Download file" });
    expect(download.getAttribute("href")).toContain("download=1");
    expect(download.getAttribute("download")).toBe("x.txt");
    // A text file in its own tab would only download — so there is no such button.
    expect(screen.queryByRole("link", { name: "Open in new tab" })).toBeNull();
  });

  it("offers a new tab for an image, without the download flag", async () => {
    vi.stubGlobal(
      "fetch",
      mockFetch({ kind: "image", mime_type: "image/png", size: 1, inline: true }, "")
    );
    render(<FileViewerDialog />);
    act(() => useSessionStore.getState().openViewer("s1", "a.png"));
    const tab = await screen.findByRole("link", { name: "Open in new tab" });
    expect(tab.getAttribute("href")).not.toContain("download=1");
  });

  describe("Save as artifact", () => {
    const LINK = { app: "art", target: "#/a/x1", title: "doc.md", subtitle: "Artifacts" };

    function withSave(answer: () => Response) {
      const files = mockFetch({ kind: "text", mime_type: "text/plain; charset=utf-8", size: 1 }, "x");
      const calls: { url: string; init?: RequestInit }[] = [];
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = typeof input === "string" ? input : input.toString();
          calls.push({ url, init });
          if (url.endsWith("/api/artifacts") && init?.method === "POST") return answer();
          return files(input);
        })
      );
      return calls;
    }

    it("saves a working-directory file, then opens it in Artifacts beside the chat", async () => {
      const calls = withSave(
        () =>
          new Response(JSON.stringify({ artifact: { id: "x1" }, link: LINK }), {
            status: 201,
            headers: { "content-type": "application/json" },
          })
      );
      usePanelStore.setState({ panels: {} });
      render(<FileViewerDialog />);
      act(() => useSessionStore.getState().openViewer("s1", "out/doc.md"));
      const save = await screen.findByLabelText("Save as artifact");
      fireEvent.click(save);
      const open = await screen.findByLabelText("Saved — open it in Artifacts");
      const post = calls.find((c) => c.init?.method === "POST")!;
      expect(JSON.parse(String(post.init!.body))).toEqual({ session_id: "s1", path: "out/doc.md" });

      fireEvent.click(open);
      expect(usePanelStore.getState().panels.s1?.at(-1)).toMatchObject({ app: "art", target: "#/a/x1" });
      await waitFor(() => expect(useSessionStore.getState().viewer).toBeNull());
    });

    it("says why it could not save", async () => {
      withSave(
        () =>
          new Response(JSON.stringify({ detail: "File not found: 'out/doc.md'" }), {
            status: 404,
            headers: { "content-type": "application/json" },
          })
      );
      render(<FileViewerDialog />);
      act(() => useSessionStore.getState().openViewer("s1", "out/doc.md"));
      fireEvent.click(await screen.findByLabelText("Save as artifact"));
      expect(
        await screen.findByLabelText("Couldn't save: File not found: 'out/doc.md'")
      ).toBeInTheDocument();
    });

    it("is not offered for an upload, which already is one", async () => {
      vi.stubGlobal(
        "fetch",
        mockFetch({ kind: "text", mime_type: "text/plain; charset=utf-8", size: 1 }, "x")
      );
      render(<FileViewerDialog />);
      act(() =>
        useSessionStore
          .getState()
          .openViewerAt({ kind: "attachment", sessionId: "s1", attachmentId: "a.txt" })
      );
      await screen.findByText("x");
      expect(screen.queryByTestId("save-artifact")).toBeNull();
    });
  });

  describe("among a message's files", () => {
    const att = (id: string) => ({ kind: "attachment" as const, sessionId: "s1", attachmentId: id });
    const files = [att("one.txt"), att("two.txt"), att("three.txt")];

    beforeEach(() => {
      vi.stubGlobal(
        "fetch",
        mockFetch({ kind: "text", mime_type: "text/plain; charset=utf-8", size: 1 }, "x")
      );
    });

    const title = () => screen.getByRole("heading").textContent;

    it("names an upload by its meta and says where it is", async () => {
      render(<FileViewerDialog />);
      act(() => useSessionStore.getState().openViewerAt(files[1], files));
      await waitFor(() => expect(title()).toBe("two.txt"));
      expect(screen.getByTestId("viewer-position")).toHaveTextContent("2 of 3");
    });

    it("steps with the arrow keys and stops at the ends", async () => {
      render(<FileViewerDialog />);
      act(() => useSessionStore.getState().openViewerAt(files[0], files));
      const dialog = await screen.findByRole("dialog");
      fireEvent.keyDown(dialog, { key: "ArrowLeft" });
      expect(useSessionStore.getState().viewer?.source).toEqual(files[0]);
      fireEvent.keyDown(dialog, { key: "ArrowRight" });
      fireEvent.keyDown(dialog, { key: "ArrowRight" });
      await waitFor(() => expect(title()).toBe("three.txt"));
      expect(screen.getByTestId("viewer-position")).toHaveTextContent("3 of 3");
      expect(screen.getByRole("button", { name: "Next file" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "Previous file" }));
      expect(useSessionStore.getState().viewer?.source).toEqual(files[1]);
    });

    it("steps with a horizontal swipe, and ignores a vertical one", async () => {
      render(<FileViewerDialog />);
      act(() => useSessionStore.getState().openViewerAt(files[1], files));
      await screen.findByRole("dialog");
      // Each file mounts its own pane, so find the current one per swipe.
      const pane = () => screen.getByRole("dialog").querySelector("header + div")!;
      // A real touch event carries both lists (Radix's scroll lock reads
      // `changedTouches` on touchstart); a lifted finger is no longer in
      // `touches`.
      const swipe = (dx: number, dy: number) => {
        const down = [{ clientX: 200, clientY: 200 }];
        fireEvent.touchStart(pane(), { touches: down, changedTouches: down });
        const up = [{ clientX: 200 + dx, clientY: 200 + dy }];
        fireEvent.touchEnd(pane(), { touches: [], changedTouches: up });
      };
      swipe(10, 300);
      expect(useSessionStore.getState().viewer?.source).toEqual(files[1]);
      swipe(-120, 10);
      expect(useSessionStore.getState().viewer?.source).toEqual(files[2]);
      swipe(120, 0);
      expect(useSessionStore.getState().viewer?.source).toEqual(files[1]);
    });

    it("has no counter or arrows for a lone file", async () => {
      render(<FileViewerDialog />);
      act(() => useSessionStore.getState().openViewerAt(files[0]));
      await waitFor(() => expect(title()).toBe("one.txt"));
      expect(screen.queryByTestId("viewer-position")).toBeNull();
      expect(screen.queryByRole("button", { name: "Next file" })).toBeNull();
    });
  });
});

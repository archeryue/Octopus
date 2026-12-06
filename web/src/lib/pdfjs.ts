/**
 * pdf.js, loaded on demand from `/vendor/pdfjs/` (artifacts-gallery-and-versions.md
 * §5.3, §5.4) — the copy the build publishes, which the bundled Artifacts app
 * loads too. Nothing here is in the chat's bundle: the library arrives the
 * first time a PDF card scrolls into view.
 *
 * A PDF is read the way a browser's own viewer reads one: by ranges, with
 * the bearer in a header (never a token in a URL), fetching only what the
 * page being drawn needs — the first page of a 40 MB deck is a few requests.
 */

import type * as Pdfjs from "pdfjs-dist";

export const PDFJS_BASE = "/vendor/pdfjs/";

let loading: Promise<typeof Pdfjs> | null = null;

/** The library, once per page load. */
export function loadPdfjs(): Promise<typeof Pdfjs> {
  if (!loading) {
    loading = (import(/* @vite-ignore */ `${PDFJS_BASE}pdf.min.mjs`) as Promise<typeof Pdfjs>).then((lib) => {
      lib.GlobalWorkerOptions.workerSrc = `${PDFJS_BASE}pdf.worker.min.mjs`;
      return lib;
    });
    // A failed load (offline, a build without the files) may be retried.
    loading.catch(() => {
      loading = null;
    });
  }
  return loading;
}

/** What `getDocument` needs for a real PDF besides its bytes: CJK character
 *  maps, the standard fonts, the image decoders and the ICC profile. */
export function documentOptions(url: string, token: string) {
  return {
    url,
    httpHeaders: token ? { Authorization: `Bearer ${token}` } : undefined,
    disableAutoFetch: true,
    disableStream: true,
    rangeChunkSize: 64 * 1024,
    cMapUrl: `${PDFJS_BASE}cmaps/`,
    cMapPacked: true,
    standardFontDataUrl: `${PDFJS_BASE}standard_fonts/`,
    wasmUrl: `${PDFJS_BASE}wasm/`,
    iccUrl: `${PDFJS_BASE}iccs/`,
  };
}

/**
 * Draw page 1 of the PDF at `url` into `canvas`, `width` CSS pixels wide (at
 * the screen's density). Answers how many pages it has. `signal` stops it —
 * a card scrolled away, a component unmounted.
 */
export async function renderFirstPage(
  url: string,
  token: string,
  canvas: HTMLCanvasElement,
  width: number,
  signal?: AbortSignal
): Promise<{ pages: number }> {
  const lib = await loadPdfjs();
  const task = lib.getDocument(documentOptions(url, token));
  const stop = () => void task.destroy();
  signal?.addEventListener("abort", stop, { once: true });
  try {
    const doc = await task.promise;
    const page = await doc.getPage(1);
    const unscaled = page.getViewport({ scale: 1 });
    const dpr = typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1;
    const viewport = page.getViewport({ scale: (width / unscaled.width) * dpr });
    canvas.width = Math.floor(viewport.width);
    canvas.height = Math.floor(viewport.height);
    await page.render({ canvas, viewport }).promise;
    return { pages: doc.numPages };
  } finally {
    signal?.removeEventListener("abort", stop);
    void task.destroy();
  }
}

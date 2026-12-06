/* pdf.js for the Artifacts app (docs/plans/artifacts-gallery-and-versions.md
 * §5.2, §5.3) — the copy Octopus publishes at /vendor/pdfjs/, the same one
 * the conversation's card loads (web/src/lib/pdfjs.ts, whose
 * `documentOptions` this mirrors exactly). Loaded the first time a PDF is
 * shown, never before.
 *
 * A PDF is drawn here rather than handed to the browser because the app runs
 * in a sandboxed frame, where Chrome won't run its own PDF viewer and iOS
 * Safari shows one static page at best. It is read by ranges with the bearer
 * in a header — no token in a URL — fetching only what the page being drawn
 * needs.
 */
(function () {
  "use strict";

  var BASE = "/vendor/pdfjs/";
  var loading = null;

  /** The library, once per page load; a failed load may be retried. */
  function load() {
    if (!loading) {
      loading = import(BASE + "pdf.min.mjs").then(function (lib) {
        lib.GlobalWorkerOptions.workerSrc = BASE + "pdf.worker.min.mjs";
        return lib;
      });
      loading.catch(function () {
        loading = null;
      });
    }
    return loading;
  }

  function documentOptions(url, token) {
    return {
      url: url,
      httpHeaders: token ? { Authorization: "Bearer " + token } : undefined,
      disableAutoFetch: true,
      disableStream: true,
      rangeChunkSize: 64 * 1024,
      cMapUrl: BASE + "cmaps/",
      cMapPacked: true,
      standardFontDataUrl: BASE + "standard_fonts/",
      wasmUrl: BASE + "wasm/",
      iccUrl: BASE + "iccs/",
    };
  }

  /** A loading task for the PDF at `url`: `.promise` is the document,
   * `.destroy()` stops it and frees the worker's copy. */
  function open(url, token) {
    return load().then(function (lib) {
      return lib.getDocument(documentOptions(url, token));
    });
  }

  /** Page 1 of the PDF at `url`, drawn `width` CSS pixels wide at the
   * screen's density, as an image Blob — what a gallery tile keeps. `signal`
   * stops it (the page changed). */
  function firstPage(url, token, width, signal) {
    return open(url, token).then(function (task) {
      var stop = function () {
        task.destroy();
      };
      if (signal) {
        if (signal.aborted) stop();
        else signal.addEventListener("abort", stop, { once: true });
      }
      var canvas = document.createElement("canvas");
      return task.promise
        .then(function (doc) {
          return doc.getPage(1);
        })
        .then(function (page) {
          var unscaled = page.getViewport({ scale: 1 });
          var dpr = window.devicePixelRatio || 1;
          var viewport = page.getViewport({ scale: (width / unscaled.width) * dpr });
          canvas.width = Math.floor(viewport.width);
          canvas.height = Math.floor(viewport.height);
          return page.render({ canvas: canvas, viewport: viewport }).promise;
        })
        .then(function () {
          return new Promise(function (resolve, reject) {
            canvas.toBlob(function (blob) {
              if (blob) resolve(blob);
              else reject(new Error("The page could not be drawn"));
            }, "image/png");
          });
        })
        .finally(function () {
          if (signal) signal.removeEventListener("abort", stop);
          task.destroy();
        });
    });
  }

  window.ArtifactPdf = { load: load, open: open, firstPage: firstPage };
})();

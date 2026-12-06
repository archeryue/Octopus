/* Artifacts — the bundled application (docs/plans/apps-in-the-conversation.md
 * §6.6, docs/plans/artifacts-gallery-and-versions.md §5). Every artifact of
 * the account's: what agents published, what the user sent and saved.
 * Addressed by the hash so a conversation can link straight to any of it
 * (octopus.json):
 *
 *   #/                    the gallery — a grid of previews (or a list), in
 *                         sections by date; filter by agent, conversation,
 *                         kind and origin; search by title or path
 *   #/session/<id>        the gallery, narrowed to one conversation
 *   #/a/<id>              one artifact: its file as it is now
 *   #/a/<id>/v/<n>        one artifact as its version n was kept
 *
 * It has no data of its own: it reads the account's artifacts through
 * /api/artifacts with the token it was opened with (the `octopus_app_token`
 * cookie the Octopus page sets on /apps), sent as a bearer header — never in
 * a URL. Every file is fetched that way and shown from a `blob:` URL, revoked
 * when the page it belongs to goes away. Everything an artifact contains is
 * put in the page as text, rendered by `markdown.js` (which escapes all of
 * it), drawn by pdf.js onto a canvas, or run in a frame with no origin —
 * never as markup of this page, which runs as Octopus.
 */
(function () {
  "use strict";

  var root = document.getElementById("root");
  var framed = window.parent !== window;

  var KINDS = {
    markdown: "Markdown",
    html: "Page",
    table: "Table",
    image: "Image",
    pdf: "PDF",
    code: "Code",
    text: "Text",
    file: "File",
  };
  var GLYPH = {
    markdown: "MD",
    html: "WEB",
    table: "CSV",
    image: "IMG",
    pdf: "PDF",
    code: "</>",
    text: "TXT",
    file: "FILE",
  };
  var ORIGINS = {
    agent: "Published by an agent",
    upload: "Sent by you",
    user: "Saved by you",
  };
  var TEXT_KINDS = ["markdown", "html", "table", "code", "text"];
  var LANGUAGES = {
    py: "Python", js: "JavaScript", mjs: "JavaScript", cjs: "JavaScript", jsx: "JavaScript",
    ts: "TypeScript", tsx: "TypeScript", go: "Go", rs: "Rust", rb: "Ruby", java: "Java",
    kt: "Kotlin", swift: "Swift", c: "C", h: "C", cc: "C++", cpp: "C++", hpp: "C++",
    cs: "C#", php: "PHP", sh: "Shell", bash: "Shell", zsh: "Shell", ps1: "PowerShell",
    sql: "SQL", json: "JSON", yaml: "YAML", yml: "YAML", toml: "TOML", xml: "XML",
    css: "CSS", scss: "SCSS", lua: "Lua", r: "R", scala: "Scala", dart: "Dart",
    ex: "Elixir", exs: "Elixir", hs: "Haskell", vue: "Vue", svelte: "Svelte", ini: "INI",
  };

  // The server's limits (server/file_kinds.py, server/artifacts.py): text it
  // lets the app render, and the larger allowance for a page (§1.4).
  var TEXT_RENDER_LIMIT = 2 * 1024 * 1024;
  var HTML_RENDER_LIMIT = 25 * 1024 * 1024;
  // A gallery tile: a page runs in its tile only up to here (§5.2); an SVG
  // is shown from its bytes up to here.
  var HTML_TILE_LIMIT = 2 * 1024 * 1024;
  var SVG_TILE_LIMIT = 2 * 1024 * 1024;
  var EXCERPT_BYTES = 8192;
  var PREVIEW_CONCURRENCY = 6;
  var TABLE_ROWS = 2000;
  var MAX_ZOOM = 8;
  var LAYOUT_KEY = "octopus.artifacts.layout";

  var state = {
    items: null,
    error: null,
    q: "",
    agent: "",
    session: "",
    kind: "",
    origin: "",
    layout: readLayout(),
    scrollY: 0,
  };

  // ------------------------------------------------------------ plumbing

  /** What one page (or one part of a page) holds: its fetches, `blob:` URLs,
   * observers and listeners — all of it let go together when it goes. */
  function Scope() {
    this.ctrl = new AbortController();
    this.signal = this.ctrl.signal;
    this.blobs = [];
    this.cleanups = [];
    this.dead = false;
  }
  Scope.prototype.url = function (blob) {
    var u = URL.createObjectURL(blob);
    if (this.dead) {
      URL.revokeObjectURL(u);
      return "";
    }
    this.blobs.push(u);
    return u;
  };
  Scope.prototype.on = function (fn) {
    if (this.dead) fn();
    else this.cleanups.push(fn);
  };
  Scope.prototype.listen = function (target, type, fn, opts) {
    target.addEventListener(type, fn, opts);
    this.on(function () {
      target.removeEventListener(type, fn, opts);
    });
  };
  Scope.prototype.dispose = function () {
    if (this.dead) return;
    this.dead = true;
    this.ctrl.abort();
    this.cleanups.reverse().forEach(function (fn) {
      try {
        fn();
      } catch (_e) {
        /* a cleanup that fails has nothing left to clean */
      }
    });
    this.blobs.forEach(function (u) {
      URL.revokeObjectURL(u);
    });
    this.cleanups = [];
    this.blobs = [];
  };

  var pageScope = new Scope();

  function token() {
    var m = document.cookie.match(/(?:^|;\s*)octopus_app_token=([^;]*)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  /** A request to Octopus with the bearer. `opts.cache` defaults to
   * "no-store" — a file is the truth — and a thumbnail passes "default" so
   * the browser keeps what the server marked immutable. */
  function api(path, opts) {
    opts = opts || {};
    var headers = { Authorization: "Bearer " + token() };
    if (opts.range) headers.Range = opts.range;
    return fetch(location.origin + path, {
      method: opts.method || "GET",
      headers: headers,
      cache: opts.cache || "no-store",
      signal: opts.signal,
    }).then(function (res) {
      if (!res.ok) {
        return res
          .json()
          .catch(function () {
            return {};
          })
          .then(function (body) {
            var err = new Error(
              (body && typeof body.detail === "string" && body.detail) || "HTTP " + res.status
            );
            err.status = res.status;
            throw err;
          });
      }
      return res;
    });
  }

  function json(path, opts) {
    return api(path, opts).then(function (res) {
      return res.json();
    });
  }

  function aborted(e) {
    return e && e.name === "AbortError";
  }

  /** Tell Octopus where this frame is, so its Back and Copy link work. */
  function report(target, title) {
    if (framed) {
      window.parent.postMessage(
        { type: "octopus:v1:location", target: target, title: title || null },
        location.origin
      );
    }
  }

  function openSession(a) {
    window.parent.postMessage(
      { type: "octopus:v1:session", session_id: a.session_id },
      location.origin
    );
  }

  /** An element, with strings as text — never as markup. */
  function h(tag, attrs, children) {
    var el = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "class") el.className = v;
        else if (k === "text") el.textContent = v;
        else if (k.slice(0, 2) === "on") el.addEventListener(k.slice(2), v);
        else el.setAttribute(k, v === true ? "" : v);
      });
    }
    (children || []).forEach(function (c) {
      if (c === null || c === undefined || c === false) return;
      el.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return el;
  }

  // The app's own icons: constant paths, drawn with DOM calls.
  var ICONS = {
    grid: ["M4 4h7v7H4z", "M13 4h7v7h-7z", "M4 13h7v7H4z", "M13 13h7v7h-7z"],
    list: ["M4 6h16", "M4 12h16", "M4 18h16"],
    copy: ["M9 9h11v11H9z", "M5 15H4V4h11v1"],
    download: ["M12 4v11", "M7 10l5 5 5-5", "M5 20h14"],
    expand: ["M4 9V4h5", "M20 9V4h-5", "M4 15v5h5", "M20 15v5h-5"],
    shrink: ["M9 4v5H4", "M15 4v5h5", "M9 20v-5H4", "M15 20v-5h5"],
    chat: ["M4 5h16v11H9l-5 4z"],
    restore: ["M4 12a8 8 0 1 0 2.4-5.7", "M4 4v5h5"],
    remove: ["M5 7h14", "M10 7V4h4v3", "M7 7l1 13h8l1-13"],
    prev: ["M15 5l-7 7 7 7"],
    next: ["M9 5l7 7-7 7"],
    plus: ["M12 5v14", "M5 12h14"],
    minus: ["M5 12h14"],
  };

  function icon(name) {
    var NS = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("class", "icon");
    ICONS[name].forEach(function (d) {
      var p = document.createElementNS(NS, "path");
      p.setAttribute("d", d);
      svg.appendChild(p);
    });
    return svg;
  }

  /** A button with an icon and a label; the label hides on a phone, and
   * stays the button's name. */
  function iconButton(name, label, onclick, cls) {
    return h(
      "button",
      { class: "btn" + (cls ? " " + cls : ""), type: "button", "aria-label": label, title: label, onclick: onclick },
      [icon(name), h("span", { class: "btn-label", text: label })]
    );
  }

  function size(n) {
    if (n === null || n === undefined) return "";
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KB";
    return (n / 1024 / 1024).toFixed(1) + " MB";
  }

  function ago(iso) {
    if (!iso) return "";
    var then = new Date(iso).getTime();
    var s = Math.max(0, Math.round((Date.now() - then) / 1000));
    if (s < 60) return "just now";
    if (s < 3600) return Math.round(s / 60) + " min ago";
    if (s < 86400) return Math.round(s / 3600) + " h ago";
    if (s < 86400 * 7) return Math.round(s / 86400) + " d ago";
    return new Date(iso).toLocaleDateString();
  }

  function when(iso) {
    return iso ? new Date(iso).toLocaleString() : "";
  }

  function extension(name) {
    var m = /\.([A-Za-z0-9]{1,8})$/.exec(name || "");
    return m ? m[1].toLowerCase() : "";
  }

  function isSvg(a) {
    return a.mime_type === "image/svg+xml" || extension(a.name) === "svg";
  }

  function who(a) {
    if (a.origin === "agent") return a.agent_name || "An agent";
    return a.origin === "upload" ? "Sent by you" : "Saved by you";
  }

  function versionWho(a, v) {
    if (v.origin === "agent") return a.agent_name || "agent";
    if (v.origin === "restore") return "restored";
    return "you";
  }

  function contentUrl(id) {
    return "/api/artifacts/" + encodeURIComponent(id) + "/content";
  }

  function versionUrl(id, n) {
    return "/api/artifacts/" + encodeURIComponent(id) + "/versions/" + n + "/content";
  }

  function artifactHash(id, n) {
    return "#/a/" + encodeURIComponent(id) + (n ? "/v/" + n : "");
  }

  function galleryHash() {
    return state.session ? "#/session/" + encodeURIComponent(state.session) : "#/";
  }

  function show(node) {
    root.replaceChildren(node);
  }

  function typingIn(target) {
    if (!target || !target.tagName) return false;
    var tag = target.tagName.toLowerCase();
    return tag === "input" || tag === "textarea" || tag === "select" || target.isContentEditable;
  }

  /** A few words at the foot of the page that go away by themselves. */
  var toastTimer = 0;
  function toast(message) {
    var el = document.querySelector(".toast");
    if (!el) {
      el = h("div", { class: "toast", role: "status" });
      document.body.appendChild(el);
    }
    el.textContent = message;
    el.classList.add("on");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.classList.remove("on");
    }, 2600);
  }

  /** Ask before doing something that can't be undone. Answers true to go on. */
  function confirmDialog(opts) {
    return new Promise(function (resolve) {
      var previous = document.activeElement;
      var go = h("button", {
        class: "btn " + (opts.danger ? "danger-solid" : "primary"),
        type: "button",
        text: opts.confirm,
        onclick: function () {
          close(true);
        },
      });
      var cancel = h("button", {
        class: "btn",
        type: "button",
        text: "Cancel",
        onclick: function () {
          close(false);
        },
      });
      var box = h(
        "div",
        { class: "dialog", role: "alertdialog", "aria-modal": "true", "aria-labelledby": "dialog-title" },
        [h("h2", { id: "dialog-title", text: opts.title })]
          .concat(
            opts.body.map(function (p) {
              return h("p", { class: p.warn ? "warn" : null, text: p.text || p });
            })
          )
          .concat([h("div", { class: "dialog-actions" }, [cancel, go])])
      );
      var overlay = h("div", { class: "overlay" }, [box]);
      function key(e) {
        if (e.key === "Escape") {
          e.preventDefault();
          e.stopPropagation();
          close(false);
        } else if (e.key === "Tab") {
          // Focus stays in the dialog.
          var first = cancel;
          var last = go;
          if (e.shiftKey && document.activeElement === first) {
            e.preventDefault();
            last.focus();
          } else if (!e.shiftKey && document.activeElement === last) {
            e.preventDefault();
            first.focus();
          }
        }
      }
      function close(answer) {
        document.removeEventListener("keydown", key, true);
        overlay.remove();
        if (previous && previous.focus) previous.focus();
        resolve(answer);
      }
      overlay.addEventListener("click", function (e) {
        if (e.target === overlay) close(false);
      });
      document.addEventListener("keydown", key, true);
      document.body.appendChild(overlay);
      (opts.danger ? cancel : go).focus();
    });
  }

  /** Save `blob` as `name`, from a blob: URL — no token in any URL. */
  function saveBlob(blob, name) {
    var u = URL.createObjectURL(blob);
    var link = h("a", { href: u, download: name });
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(function () {
      URL.revokeObjectURL(u);
    }, 30000);
  }

  /** Text to the clipboard; the Clipboard API where the frame may use it,
   * the selection where it may not. */
  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).catch(function () {
        return copyBySelection(text);
      });
    }
    return copyBySelection(text);
  }

  function copyBySelection(text) {
    var area = h("textarea", { class: "offscreen", readonly: true, "aria-hidden": "true" });
    area.value = text;
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try {
      ok = document.execCommand("copy");
    } finally {
      area.remove();
    }
    return ok ? Promise.resolve() : Promise.reject(new Error("The browser refused to copy"));
  }

  /** An image's bytes as PNG — what every clipboard takes. */
  function asPng(blob) {
    if (blob.type === "image/png") return Promise.resolve(blob);
    return new Promise(function (resolve, reject) {
      var u = URL.createObjectURL(blob);
      var img = new Image();
      img.onload = function () {
        var canvas = document.createElement("canvas");
        canvas.width = img.naturalWidth || 1;
        canvas.height = img.naturalHeight || 1;
        canvas.getContext("2d").drawImage(img, 0, 0);
        URL.revokeObjectURL(u);
        canvas.toBlob(function (png) {
          if (png) resolve(png);
          else reject(new Error("The image could not be converted"));
        }, "image/png");
      };
      img.onerror = function () {
        URL.revokeObjectURL(u);
        reject(new Error("The image could not be read"));
      };
      img.src = u;
    });
  }

  function readLayout() {
    try {
      return localStorage.getItem(LAYOUT_KEY) === "list" ? "list" : "grid";
    } catch (_e) {
      return "grid";
    }
  }

  function writeLayout(layout) {
    state.layout = layout;
    try {
      localStorage.setItem(LAYOUT_KEY, layout);
    } catch (_e) {
      /* storage refused (private mode): the choice lasts this visit */
    }
  }

  // ------------------------------------------------------------- data

  function load() {
    return json("/api/artifacts").then(
      function (items) {
        var changed = JSON.stringify(items) !== JSON.stringify(state.items);
        state.items = items;
        state.error = null;
        return changed;
      },
      function (e) {
        state.error = e.message;
        return true;
      }
    );
  }

  function matches(a) {
    if (state.agent && a.agent_id !== state.agent) return false;
    if (state.session && a.session_id !== state.session) return false;
    if (state.kind && a.kind !== state.kind) return false;
    if (state.origin && (state.origin === "agent" ? a.origin !== "agent" : a.origin === "agent"))
      return false;
    var q = state.q.trim().toLowerCase();
    if (q && (a.title + " " + a.path).toLowerCase().indexOf(q) === -1) return false;
    return true;
  }

  /** What the gallery shows, in its order: newest change first. */
  function shownItems() {
    return (state.items || []).filter(matches).sort(function (x, y) {
      return x.updated_at < y.updated_at ? 1 : x.updated_at > y.updated_at ? -1 : 0;
    });
  }

  // ------------------------------------------------------------ previews

  /** Previews already drawn, kept across redraws of the gallery (a search
   * keystroke redraws it) and between visits: a Blob, or the text a tile
   * shows. Keyed by what the file is, so a changed file draws afresh. */
  var previewCache = new Map();
  var PREVIEW_CACHE_MAX = 400;

  function cached(key) {
    if (!previewCache.has(key)) return undefined;
    var v = previewCache.get(key);
    previewCache.delete(key);
    previewCache.set(key, v);
    return v;
  }

  function remember(key, value) {
    previewCache.set(key, value);
    while (previewCache.size > PREVIEW_CACHE_MAX) previewCache.delete(previewCache.keys().next().value);
    return value;
  }

  function previewKey(a, what) {
    return [what, a.id, a.size, a.modified_at || a.updated_at, a.thumbnail || ""].join("|");
  }

  /** Previews load as their tiles come into view, at most six at once. */
  function Loader(scope) {
    var queue = [];
    var active = 0;
    var io = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (e) {
          if (!e.isIntersecting) return;
          io.unobserve(e.target);
          var job = jobs.get(e.target);
          jobs.delete(e.target);
          if (job) queue.push(job);
        });
        pump();
      },
      { rootMargin: "300px 0px" }
    );
    var jobs = new Map();
    function pump() {
      while (!scope.dead && active < PREVIEW_CONCURRENCY && queue.length) {
        var job = queue.shift();
        active++;
        Promise.resolve()
          .then(job)
          .catch(function () {
            /* a preview that fails keeps its glyph */
          })
          .then(function () {
            active--;
            pump();
          });
      }
    }
    scope.on(function () {
      io.disconnect();
      queue.length = 0;
      jobs.clear();
    });
    this.watch = function (el, job) {
      jobs.set(el, job);
      io.observe(el);
    };
  }

  /** The first bytes of a file, as text: a ranged read, cut back to whole
   * lines when there was more. */
  function excerpt(a, scope) {
    var key = previewKey(a, "excerpt");
    var hit = cached(key);
    if (hit !== undefined) return Promise.resolve(hit);
    return api(contentUrl(a.id), { range: "bytes=0-" + (EXCERPT_BYTES - 1), signal: scope.signal })
      .then(function (res) {
        return res.arrayBuffer();
      })
      .then(function (buf) {
        var bytes = new Uint8Array(buf).subarray(0, EXCERPT_BYTES);
        var text = new TextDecoder("utf-8").decode(bytes);
        var more = (a.size || 0) > bytes.length;
        if (more) {
          var cut = text.lastIndexOf("\n");
          if (cut > 0) text = text.slice(0, cut);
        }
        return remember(key, { text: text, more: more });
      });
  }

  function fetchBlob(path, scope, key, opts) {
    var hit = key ? cached(key) : undefined;
    if (hit !== undefined) return Promise.resolve(hit);
    return api(path, { signal: scope.signal, cache: opts && opts.cache })
      .then(function (res) {
        return res.blob();
      })
      .then(function (blob) {
        if (opts && opts.type) blob = new Blob([blob], { type: opts.type });
        return key ? remember(key, blob) : blob;
      });
  }

  function glyph(a, big) {
    return h("span", { class: "glyph kind-" + a.kind + (big ? " big" : ""), "aria-hidden": "true" }, [
      h("span", { text: GLYPH[a.kind] || "FILE" }),
    ]);
  }

  function pictureInto(el, scope, blob, cls) {
    var u = scope.url(blob);
    if (!u) return;
    var img = h("img", { class: cls, alt: "", src: u, draggable: "false" });
    img.onload = function () {
      el.classList.add("drawn");
    };
    el.replaceChildren(img);
  }

  /** The 4:3 preview of a tile (`mode` "tile"), or the small square of a
   * list row ("row") — which only pictures draw into; text is unreadable
   * at that size, so a row shows the kind's glyph for the rest. §5.2. */
  function preview(a, mode, loader, scope) {
    var el = h("div", { class: "pv pv-" + a.kind + (mode === "row" ? " pv-row" : "") });
    el.appendChild(glyph(a, mode === "tile"));
    if (!a.exists) {
      el.classList.add("pv-gone");
      return el;
    }
    var visual = a.kind === "image" || a.kind === "pdf";
    if (mode === "row" && !visual) return el;

    if (a.kind === "image" && isSvg(a)) {
      if ((a.size || 0) > SVG_TILE_LIMIT) return el;
      loader.watch(el, function () {
        return fetchBlob(contentUrl(a.id), scope, previewKey(a, "svg"), { type: "image/svg+xml" }).then(
          function (blob) {
            pictureInto(el, scope, blob, "pv-contain");
          }
        );
      });
      return el;
    }
    if (a.kind === "image") {
      if (!a.thumbnail) return el;
      loader.watch(el, function () {
        // The server makes two sizes (§4): the larger only where the tile
        // has the device pixels to show it.
        var w = el.clientWidth * (window.devicePixelRatio || 1) > 480 ? 960 : 480;
        var path =
          "/api/artifacts/" + encodeURIComponent(a.id) + "/thumbnail?k=" + encodeURIComponent(a.thumbnail) + "&w=" + w;
        return fetchBlob(path, scope, previewKey(a, "thumb" + w), { cache: "default" }).then(function (blob) {
          pictureInto(el, scope, blob, "pv-cover");
        });
      });
      return el;
    }
    if (a.kind === "pdf") {
      loader.watch(el, function () {
        var key = previewKey(a, "pdf");
        var hit = cached(key);
        var drawn = hit
          ? Promise.resolve(hit)
          : window.ArtifactPdf.firstPage(location.origin + contentUrl(a.id), token(), 480, scope.signal).then(
              function (blob) {
                return remember(key, blob);
              }
            );
        return drawn.then(function (blob) {
          pictureInto(el, scope, blob, "pv-cover pv-top");
        });
      });
      return el;
    }
    if (a.kind === "markdown" || a.kind === "text" || a.kind === "code") {
      loader.watch(el, function () {
        return excerpt(a, scope).then(function (ex) {
          var lines = ex.text.split(/\r\n|\n|\r/).slice(0, 18);
          var body = h("div", { class: "pv-text" + (a.kind === "code" ? " mono" : "") });
          if (a.kind === "code") {
            body.appendChild(h("span", { class: "pv-lang", text: LANGUAGES[extension(a.name)] || extension(a.name).toUpperCase() || "Code" }));
          }
          lines.forEach(function (line) {
            var m = a.kind === "markdown" ? /^(#{1,6})\s+(.*)$/.exec(line) : null;
            body.appendChild(
              h("div", { class: m ? "pv-line pv-h" : "pv-line", text: m ? m[2] : line || " " })
            );
          });
          el.replaceChildren(body);
          el.classList.add("drawn");
        });
      });
      return el;
    }
    if (a.kind === "table") {
      loader.watch(el, function () {
        return excerpt(a, scope).then(function (ex) {
          var tsv = /\.tsv$/i.test(a.name);
          var rows = window.ArtifactCsv.parse(ex.text, tsv ? "\t" : ",", 5).rows;
          // The last row of a cut excerpt may be cut too.
          if (ex.more && rows.length > 4) rows = rows.slice(0, 4);
          else if (ex.more && rows.length > 1) rows = rows.slice(0, -1);
          rows = rows.slice(0, 4);
          if (!rows.length) return;
          var table = h(
            "table",
            { class: "pv-table" },
            rows.map(function (r, i) {
              var cells = [];
              for (var c = 0; c < 4; c++) cells.push(h(i === 0 ? "th" : "td", { text: r[c] || "" }));
              return h("tr", {}, cells);
            })
          );
          el.replaceChildren(table);
          el.classList.add("drawn");
        });
      });
      return el;
    }
    if (a.kind === "html") {
      if ((a.size || 0) <= HTML_TILE_LIMIT) {
        loader.watch(el, function () {
          return fetchBlob(contentUrl(a.id), scope, previewKey(a, "html"))
            .then(function (blob) {
              return blob.text();
            })
            .then(function (html) {
              // The page itself, shrunk: a desktop-width frame scaled to the
              // tile. No origin, no pointer, never focused.
              var frame = h("iframe", {
                class: "pv-frame",
                sandbox: "allow-scripts",
                referrerpolicy: "no-referrer",
                tabindex: "-1",
                "aria-hidden": "true",
                title: "",
                loading: "lazy",
              });
              frame.srcdoc = html;
              var fit = function () {
                frame.style.transform = "scale(" + el.clientWidth / 1280 + ")";
              };
              el.replaceChildren(frame);
              fit();
              var ro = new ResizeObserver(fit);
              ro.observe(el);
              scope.on(function () {
                ro.disconnect();
              });
              el.classList.add("drawn");
            });
        });
      } else {
        loader.watch(el, function () {
          return api(contentUrl(a.id), { range: "bytes=0-65535", signal: scope.signal })
            .then(function (res) {
              return res.text();
            })
            .then(function (text) {
              var m = /<title[^>]*>([\s\S]*?)<\/title>/i.exec(text.slice(0, 65536));
              var title = m ? decodeEntities(m[1]).replace(/\s+/g, " ").trim() : "";
              el.replaceChildren(
                h("div", { class: "pv-page-title" }, [
                  glyph(a, true),
                  h("span", { class: "pv-page-name", text: title || a.name }),
                  h("span", { class: "pv-page-size", text: size(a.size) }),
                ])
              );
            });
        });
      }
      return el;
    }
    // A file of no kind shown here: what it is, and how big.
    el.replaceChildren(
      h("div", { class: "pv-file" }, [
        glyph(a, true),
        h("span", { class: "pv-ext", text: extension(a.name) ? "." + extension(a.name) : a.name }),
        h("span", { class: "pv-size", text: size(a.size) }),
      ])
    );
    return el;
  }

  /** A <title>'s entities, decoded as text — by a parser that makes no
   * elements of this page's. */
  function decodeEntities(s) {
    var doc = new DOMParser().parseFromString("<!doctype html><title>" + s.replace(/</g, "&lt;") + "</title>", "text/html");
    return doc.title;
  }

  // ------------------------------------------------------------- gallery

  function sectionOf(iso, now) {
    var d = new Date(iso);
    var today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    var t = d.getTime();
    if (t >= today) return "Today";
    if (t >= today - 86400000) return "Yesterday";
    // Monday is the first day of a week.
    var weekStart = today - ((now.getDay() + 6) % 7) * 86400000;
    if (t >= weekStart) return "This week";
    return d.toLocaleDateString(undefined, {
      month: "long",
      year: d.getFullYear() === now.getFullYear() ? undefined : "numeric",
    });
  }

  function options(label, key, pairs) {
    return h(
      "select",
      {
        class: "filter",
        "aria-label": label,
        onchange: function (e) {
          state[key] = e.target.value;
          if (key === "session") {
            location.hash = galleryHash();
            return;
          }
          drawBody();
        },
      },
      [h("option", { value: "", text: label })].concat(
        pairs.map(function (p) {
          return h("option", { value: p[0], text: p[1], selected: state[key] === p[0] });
        })
      )
    );
  }

  function distinct(items, idKey, nameKey, fallback) {
    var seen = {};
    var out = [];
    items.forEach(function (a) {
      var id = a[idKey];
      if (!id || seen[id]) return;
      seen[id] = true;
      out.push([id, a[nameKey] || fallback]);
    });
    return out.sort(function (x, y) {
      return x[1].localeCompare(y[1]);
    });
  }

  function stateBadge(a) {
    if (!a.exists) return h("span", { class: "badge warn", text: "Missing" });
    if (a.edited) return h("span", { class: "badge edited", text: "Edited", title: "Changed since it was last published" });
    return null;
  }

  function tile(a, loader, scope) {
    var line = [a.session_name || "A conversation", ago(a.updated_at)];
    if (a.versions > 1) line.push("v" + a.version);
    return h(
      "a",
      {
        class: "item tile" + (a.exists ? "" : " gone"),
        href: artifactHash(a.id),
        role: "listitem",
        title: a.title + "\n" + a.path + "\n" + who(a) + " · " + when(a.updated_at),
      },
      [
        preview(a, "tile", loader, scope),
        h("span", { class: "tile-body" }, [
          h("span", { class: "tile-title", text: a.title }),
          h("span", { class: "tile-meta" }, [h("span", { class: "tile-line", text: line.join(" · ") }), stateBadge(a)]),
        ]),
      ]
    );
  }

  function row(a, loader, scope) {
    var meta = [a.path];
    if (a.session_name) meta.push(a.session_name);
    meta.push(who(a));
    return h(
      "a",
      { class: "item row" + (a.exists ? "" : " gone"), href: artifactHash(a.id), role: "listitem" },
      [
        preview(a, "row", loader, scope),
        h("span", { class: "item-main" }, [
          h("span", { class: "item-title", text: a.title }),
          h("span", { class: "item-meta", text: meta.join(" · ") }),
        ]),
        h("span", { class: "item-side" }, [
          stateBadge(a) || h("span", { class: "item-size", text: size(a.size) }),
          h("span", {
            class: "item-time",
            title: when(a.updated_at),
            text: ago(a.updated_at) + (a.versions > 1 ? " · v" + a.version : ""),
          }),
        ]),
      ]
    );
  }

  var bodyScope = null;

  /** The part of the gallery a search or a filter changes: the count and
   * the sections. Its previews are let go with it. */
  function drawBody() {
    var holder = document.querySelector(".gallery-body");
    if (!holder) return;
    if (bodyScope) bodyScope.dispose();
    bodyScope = new Scope();
    pageScope.on(bodyScope.dispose.bind(bodyScope));
    var scope = bodyScope;
    var shown = shownItems();
    var count = document.querySelector(".count");
    if (count) {
      count.textContent = String(shown.length);
      count.title = shown.length === state.items.length ? "" : shown.length + " of " + state.items.length;
    }
    if (!shown.length) {
      var empty = state.items.length
        ? "Nothing matches these filters."
        : "Nothing here yet. Files you send, and files your agents publish for you to look at, appear here.";
      holder.replaceChildren(h("div", { class: "empty" }, [h("p", { text: empty })]));
      return;
    }
    var loader = new Loader(scope);
    var now = new Date();
    var out = [];
    var current = null;
    var bucket = null;
    shown.forEach(function (a) {
      var label = sectionOf(a.updated_at, now);
      if (label !== current) {
        current = label;
        bucket = h("div", { class: state.layout === "grid" ? "tiles" : "rows", role: "list" });
        out.push(h("section", { class: "section", "aria-label": label }, [h("h2", { class: "section-title", text: label }), bucket]));
      }
      bucket.appendChild(state.layout === "grid" ? tile(a, loader, scope) : row(a, loader, scope));
    });
    holder.replaceChildren.apply(holder, out);
  }

  function layoutToggle() {
    function choice(layout, label) {
      return h(
        "button",
        {
          class: "seg-btn",
          type: "button",
          "aria-label": label,
          title: label,
          "aria-pressed": String(state.layout === layout),
          onclick: function (e) {
            if (state.layout === layout) return;
            writeLayout(layout);
            var pressed = e.currentTarget;
            Array.prototype.forEach.call(document.querySelectorAll(".layout .seg-btn"), function (b) {
              b.setAttribute("aria-pressed", String(b === pressed));
            });
            drawBody();
          },
        },
        [icon(layout)]
      );
    }
    return h("div", { class: "seg layout", role: "group", "aria-label": "Layout" }, [
      choice("grid", "Grid"),
      choice("list", "List"),
    ]);
  }

  function drawGallery() {
    if (state.error && !state.items) {
      show(h("div", { class: "page" }, [h("div", { class: "notice" }, [h("p", { text: "Couldn't load artifacts: " + state.error })])]));
      return;
    }
    if (!state.items) {
      show(h("div", { class: "loading", text: "Loading…" }));
      return;
    }
    var items = state.items;
    var search = h("input", {
      class: "search",
      type: "search",
      placeholder: "Search titles and paths",
      "aria-label": "Search artifacts",
      value: state.q,
      oninput: function (e) {
        state.q = e.target.value;
        drawBody();
      },
    });
    var sessions = distinct(items, "session_id", "session_name", "A conversation");
    if (state.session && !sessions.some(function (s) { return s[0] === state.session; })) {
      sessions.unshift([state.session, "This conversation"]);
    }
    var head = h("header", { class: "bar" }, [
      h("div", { class: "bar-title" }, [h("h1", { text: "Artifacts" }), h("span", { class: "count" })]),
      h("div", { class: "bar-tools" }, [search, layoutToggle()]),
    ]);
    var filters = h("div", { class: "filters" }, [
      options("All agents", "agent", distinct(items, "agent_id", "agent_name", "An agent")),
      options("All conversations", "session", sessions),
      options(
        "All kinds",
        "kind",
        Object.keys(KINDS).map(function (k) {
          return [k, KINDS[k]];
        })
      ),
      options("Anyone", "origin", [
        ["agent", "Made by an agent"],
        ["mine", "Sent or saved by you"],
      ]),
    ]);
    // A reload of the gallery (a focus, a finished fetch) must not take the
    // caret out of the search box mid-word.
    var typing = document.activeElement && document.activeElement.classList.contains("search");
    show(h("div", { class: "page gallery" }, [head, filters, h("div", { class: "gallery-body" })]));
    drawBody();
    if (typing) {
      search.focus();
      search.setSelectionRange(search.value.length, search.value.length);
    }
  }

  function galleryPage(sessionId, scope) {
    state.session = sessionId || "";
    report(galleryHash(), "Artifacts");
    drawGallery();
    if (state.items) window.scrollTo(0, state.scrollY);
    scope.listen(window, "scroll", function () {
      state.scrollY = window.scrollY;
    }, { passive: true });
    // Back on the gallery after a while away: what was published meanwhile shows.
    scope.listen(window, "focus", function () {
      load().then(function (changed) {
        if (changed && !scope.dead) drawGallery();
      });
    });
    load().then(function (changed) {
      if (scope.dead || !changed) return;
      var first = !document.querySelector(".gallery-body");
      drawGallery();
      if (first) window.scrollTo(0, state.scrollY);
    });
  }

  // -------------------------------------------------------------- viewer

  /** What the viewer is showing: the file as it is now, or one version. */
  function sourceFor(a, version) {
    if (!version) {
      return {
        n: 0,
        url: contentUrl(a.id),
        size: a.size,
        exists: a.exists,
        renderable: a.renderable,
        name: a.name,
        label: "the current file",
      };
    }
    var limit = a.kind === "html" ? HTML_RENDER_LIMIT : TEXT_KINDS.indexOf(a.kind) !== -1 ? TEXT_RENDER_LIMIT : Infinity;
    return {
      n: version.n,
      url: versionUrl(a.id, version.n),
      size: version.size,
      exists: version.kept,
      renderable: version.size <= limit,
      name: "v" + version.n + "-" + a.name,
      label: "v" + version.n,
    };
  }

  /** The version this one is compared with: the newest kept version before
   * it — or, for the current file edited since its newest version, that
   * newest kept one. */
  function baseFor(a, versions, src) {
    // The current file, unedited, is the newest version: compare as that.
    var at = src.n === 0 && !a.edited && versions.length ? versions[0].n : src.n;
    for (var i = 0; i < versions.length; i++) {
      var v = versions[i];
      if (!v.kept) continue;
      if (at === 0 || v.n < at) return v;
    }
    return null;
  }

  function texts(scope) {
    var memo = {};
    return function (url) {
      if (!memo[url]) {
        memo[url] = api(url, { signal: scope.signal }).then(function (res) {
          return res.text();
        });
      }
      return memo[url];
    };
  }

  function versionSwitcher(a, versions, src) {
    if (versions.length <= 1 && !a.edited && a.exists) {
      return versions.length ? h("span", { class: "vlabel", text: "v" + versions[0].n }) : null;
    }
    var newest = versions.length ? versions[0].n : 0;
    var currentIsNewest = a.exists && !a.edited && newest > 0;
    var opts = [];
    if (!currentIsNewest) {
      opts.push(
        h("option", {
          value: "current",
          text: a.exists ? "Current file (edited)" : "Current file (missing)",
          selected: src.n === 0,
        })
      );
    }
    versions.forEach(function (v) {
      var selected = src.n === v.n || (src.n === 0 && currentIsNewest && v.n === newest);
      opts.push(
        h("option", {
          value: String(v.n),
          text: "v" + v.n + " · " + ago(v.created_at) + " · " + versionWho(a, v) + (v.kept ? "" : " · not kept"),
          selected: selected,
          disabled: !v.kept && !selected,
        })
      );
    });
    return h(
      "select",
      {
        class: "filter version",
        "aria-label": "Version",
        onchange: function (e) {
          var value = e.target.value;
          var n = value === "current" ? 0 : Number(value);
          location.hash = artifactHash(a.id, n && !(currentIsNewest && n === newest) ? n : 0);
        },
      },
      opts
    );
  }

  /** A picture's versions, as what each was (§4): a strip of their
   * thumbnails under the heading, each opening that version. Only for an
   * image with more than one kept version — for the rest the switcher's
   * words say it. */
  function versionStrip(a, versions, src, scope) {
    var kept = versions.filter(function (v) {
      return v.kept;
    });
    if (a.kind !== "image" || kept.length < 2) return null;
    var newest = versions[0].n;
    var currentIsNewest = a.exists && !a.edited;
    var strip = h("nav", { class: "vstrip", "aria-label": "Versions" });
    kept.forEach(function (v) {
      var showing = src.n === v.n || (src.n === 0 && currentIsNewest && v.n === newest);
      var pv = h("span", { class: "pv vstrip-pv" }, [glyph(a, false)]);
      var link = h(
        "a",
        {
          class: "vstrip-item",
          href: artifactHash(a.id, currentIsNewest && v.n === newest ? 0 : v.n),
          "aria-current": showing ? "page" : null,
          title: "v" + v.n + " · " + when(v.created_at) + " · " + versionWho(a, v),
        },
        [pv, h("span", { class: "vstrip-label", text: "v" + v.n })]
      );
      strip.appendChild(link);
      var path = isSvg(a)
        ? versionUrl(a.id, v.n)
        : v.thumbnail
          ? "/api/artifacts/" + encodeURIComponent(a.id) + "/versions/" + v.n + "/thumbnail?w=480"
          : null;
      if (!path) return;
      // A kept version never changes, so the browser may keep its picture.
      api(path, { signal: scope.signal, cache: "default" })
        .then(function (res) {
          return res.blob();
        })
        .then(function (blob) {
          if (isSvg(a)) blob = new Blob([blob], { type: "image/svg+xml" });
          pictureInto(pv, scope, blob, isSvg(a) ? "pv-contain" : "pv-cover");
        })
        .catch(function () {
          /* the glyph stays */
        });
    });
    return strip;
  }

  function artifactPage(id, n, scope) {
    show(h("div", { class: "loading", text: "Loading…" }));
    Promise.all([
      json("/api/artifacts/" + encodeURIComponent(id), { signal: scope.signal }),
      json("/api/artifacts/" + encodeURIComponent(id) + "/versions", { signal: scope.signal }).catch(function (e) {
        if (aborted(e)) throw e;
        return [];
      }),
    ]).then(
      function (got) {
        if (scope.dead) return;
        var a = got[0];
        var versions = got[1];
        var version = null;
        if (n) {
          version = versions.filter(function (v) {
            return v.n === n;
          })[0];
          if (!version) {
            location.replace(artifactHash(a.id));
            return;
          }
        }
        report(artifactHash(a.id, n), a.title + (n ? " · v" + n : ""));
        drawArtifact(a, versions, sourceFor(a, version), scope);
      },
      function (e) {
        if (scope.dead || aborted(e)) return;
        report(artifactHash(id, n), "Artifacts");
        show(
          h("div", { class: "page" }, [
            h("header", { class: "bar" }, [h("a", { class: "back", href: galleryHash(), text: "← All artifacts" })]),
            h("div", { class: "notice" }, [
              h("p", { class: "notice-title", text: e.status === 404 ? "This artifact was removed" : "Couldn't open it" }),
              h("p", { text: e.status === 404 ? "It is no longer in Artifacts." : e.message }),
            ]),
          ])
        );
      }
    );
  }

  function drawArtifact(a, versions, src, scope) {
    var newest = versions.length ? versions[0] : null;
    var textOf = texts(scope);
    var page = h("div", { class: "viewer-page kind-" + a.kind });
    var stage = h("div", { class: "stage" });
    var tools = h("div", { class: "vtools" });
    var body = h("div", { class: "vbody" }, [tools, stage]);

    // ---- actions
    var actions = h("div", { class: "actions" });
    var copyable = src.exists && src.renderable && (TEXT_KINDS.indexOf(a.kind) !== -1 || a.kind === "image");
    if (copyable) {
      var copyBtn = iconButton("copy", "Copy", function () {
        var done = a.kind === "image" ? copyImage(src, scope) : textOf(src.url).then(copyText);
        done.then(
          function () {
            toast(a.kind === "image" ? "Image copied" : "Copied");
          },
          function (e) {
            toast("Couldn't copy: " + e.message);
          }
        );
      });
      actions.appendChild(copyBtn);
    }
    if (src.exists) {
      actions.appendChild(
        iconButton("download", "Download", function () {
          api(src.url + "?download=1", { signal: scope.signal })
            .then(function (res) {
              return res.blob();
            })
            .then(function (blob) {
              saveBlob(blob, src.n ? "v" + src.n + "-" + a.name : a.name);
            })
            .catch(function (e) {
              if (!aborted(e)) toast("Couldn't download: " + e.message);
            });
        })
      );
      actions.appendChild(fullScreenButton(page, body, scope));
    }
    if (framed && a.session_id) {
      actions.appendChild(
        iconButton("chat", "Open the conversation", function () {
          openSession(a);
        })
      );
    }
    var restorable =
      src.n > 0 && src.exists && a.origin !== "upload" && (src.n !== (newest && newest.n) || a.edited || !a.exists);
    if (restorable) {
      actions.appendChild(
        iconButton("restore", "Restore this version", function () {
          restore(a, newest, src, scope);
        })
      );
    }
    actions.appendChild(
      iconButton(
        "remove",
        "Remove",
        function () {
          confirmDialog({
            title: "Remove “" + a.title + "” from Artifacts?",
            body: [
              a.origin === "upload"
                ? "The file you sent stays in its conversation."
                : "The file itself stays where it is, at " + a.path + ".",
              versions.length > 1 ? "Its " + versions.length + " kept versions are removed with it." : "",
            ].filter(Boolean),
            confirm: "Remove",
            danger: true,
          }).then(function (yes) {
            if (!yes) return;
            api("/api/artifacts/" + encodeURIComponent(a.id), { method: "DELETE" }).then(
              function () {
                if (state.items) {
                  state.items = state.items.filter(function (x) {
                    return x.id !== a.id;
                  });
                }
                location.hash = galleryHash();
              },
              function (e) {
                toast("Couldn't remove it: " + e.message);
              }
            );
          });
        },
        "danger"
      )
    );

    // ---- heading
    var made = [];
    if (a.session_name) made.push("in “" + a.session_name + "”");
    var meta = [
      (a.origin === "agent" ? "Published by " + (a.agent_name || "an agent") : ORIGINS[a.origin] || a.origin) +
        (made.length ? " " + made[0] : ""),
      when(a.created_at),
    ];
    var details = [a.path];
    if (src.exists && src.size !== null && src.size !== undefined) details.push(size(src.size));
    if (src.n === 0 && a.modified_at) details.push("modified " + ago(a.modified_at));
    if (src.n > 0) {
      var v = versions.filter(function (x) {
        return x.n === src.n;
      })[0];
      details.push("v" + src.n + " kept " + ago(v.created_at));
    }

    page.append(
      h("header", { class: "bar vbar" }, [
        h("a", { class: "back", href: galleryHash(), text: "← All artifacts" }),
        actions,
      ]),
      h("div", { class: "heading" }, [
        glyph(a, false),
        h("div", { class: "heading-main" }, [
          h("h1", { text: a.title }),
          h("p", { class: "item-meta", text: meta.join(" · ") }),
          h("p", { class: "item-meta", text: details.join(" · ") }),
        ]),
        versionSwitcher(a, versions, src),
      ]),
      body
    );
    var strip = versionStrip(a, versions, src, scope);
    if (strip) page.insertBefore(strip, body);
    show(page);

    // ---- the content
    if (!src.exists) {
      stage.classList.add("stage-notice");
      if (src.n === 0) {
        var kept = versions.filter(function (x) {
          return x.kept;
        })[0];
        stage.appendChild(
          h("div", { class: "notice" }, [
            h("p", { class: "notice-title", text: "This file no longer exists" }),
            h("p", { text: "It was at " + a.path + (a.session_name ? ", in “" + a.session_name + "”." : ".") }),
            kept ? h("p", { text: "Its v" + kept.n + " was kept." }) : null,
            kept ? h("a", { class: "btn primary", href: artifactHash(a.id, kept.n), text: "Open v" + kept.n }) : null,
          ])
        );
      } else {
        stage.appendChild(
          h("div", { class: "notice" }, [
            h("p", { class: "notice-title", text: "v" + src.n + "’s bytes were not kept" }),
            h("p", {
              text:
                "A version is kept for files up to 25 MB, and the newest 20 versions of an artifact keep their bytes. " +
                "This one was " + size(src.size) + ".",
            }),
          ])
        );
      }
      return;
    }
    if (!src.renderable) {
      stage.classList.add("stage-notice");
      stage.appendChild(
        h("div", { class: "notice" }, [
          h("p", { class: "notice-title", text: a.name }),
          h("p", { text: (KINDS[a.kind] || "File") + " · " + size(src.size) + " — too large or not a kind shown here. Download it to open it." }),
        ])
      );
      return;
    }

    if (a.kind === "image") return imageView(a, src, stage, tools, scope);
    if (a.kind === "pdf") return pdfView(a, src, stage, tools, scope);
    if (TEXT_KINDS.indexOf(a.kind) !== -1) return textView(a, versions, src, stage, tools, scope, textOf);
    stage.classList.add("stage-notice");
    stage.appendChild(
      h("div", { class: "notice" }, [
        h("p", { class: "notice-title", text: a.name }),
        h("p", { text: (KINDS[a.kind] || "File") + " · " + size(src.size) + " — not a kind shown here. Download it to open it." }),
      ])
    );
  }

  function copyImage(src, scope) {
    if (!window.ClipboardItem || !navigator.clipboard || !navigator.clipboard.write) {
      return Promise.reject(new Error("this browser can't put an image on the clipboard"));
    }
    // The item is made now, inside the click, with the PNG still to come:
    // Safari allows a clipboard write only within the gesture.
    var png = api(src.url, { signal: scope.signal })
      .then(function (res) {
        return res.blob();
      })
      .then(asPng);
    return navigator.clipboard.write([new window.ClipboardItem({ "image/png": png })]);
  }

  /** Full screen for the content: the browser's own where this frame may use
   * it, else the content laid over the whole frame. */
  function fullScreenButton(page, body, scope) {
    var native = !!(document.fullscreenEnabled && body.requestFullscreen);
    var btn = iconButton("expand", "Full screen", toggle);
    function on() {
      return native ? document.fullscreenElement === body : page.classList.contains("expanded");
    }
    function sync() {
      var full = on();
      btn.replaceChildren(icon(full ? "shrink" : "expand"), h("span", { class: "btn-label", text: full ? "Exit full screen" : "Full screen" }));
      btn.setAttribute("aria-label", full ? "Exit full screen" : "Full screen");
      btn.title = full ? "Exit full screen" : "Full screen";
      body.classList.toggle("is-full", full);
      window.dispatchEvent(new Event("resize"));
    }
    function toggle() {
      if (native) {
        if (on()) document.exitFullscreen();
        else body.requestFullscreen().catch(function (e) {
          toast("Couldn't go full screen: " + e.message);
        });
      } else {
        page.classList.toggle("expanded");
        sync();
      }
    }
    if (native) {
      scope.listen(document, "fullscreenchange", sync);
      scope.on(function () {
        if (document.fullscreenElement) document.exitFullscreen();
      });
    }
    // Escape leaves the frame-wide view (the browser's own handles itself).
    scope.listen(document, "keydown", function (e) {
      if (e.key === "Escape" && !native && on()) {
        e.stopImmediatePropagation();
        page.classList.remove("expanded");
        sync();
      }
    }, true);
    // Inside the frame-wide view, the button is in the bar it covers; the
    // content carries its own way out.
    if (!native) {
      body.appendChild(
        h("button", {
          class: "btn exit-full",
          type: "button",
          text: "Exit full screen",
          onclick: function () {
            page.classList.remove("expanded");
            sync();
          },
        })
      );
    }
    return btn;
  }

  function restore(a, newest, src, scope) {
    var body = [
      "The working file at " + a.path + " is overwritten with v" + src.n + "’s bytes, and that is kept as a new version" +
        (newest ? ", v" + (newest.n + 1) : "") + ".",
    ];
    if (a.edited) {
      body.push({
        warn: true,
        text:
          "The file has been changed since v" + (newest ? newest.n : "") +
          " was kept. Those changes are not a version, and restoring loses them.",
      });
    }
    confirmDialog({ title: "Restore v" + src.n + "?", body: body, confirm: "Restore v" + src.n }).then(function (yes) {
      if (!yes || scope.dead) return;
      api("/api/artifacts/" + encodeURIComponent(a.id) + "/versions/" + src.n + "/restore", { method: "POST" })
        .then(function (res) {
          return res.json();
        })
        .then(
          function (restored) {
            if (state.items) {
              state.items = state.items.map(function (x) {
                return x.id === restored.id ? restored : x;
              });
            }
            toast("Restored v" + src.n + " as v" + restored.version);
            location.hash = artifactHash(a.id);
          },
          function (e) {
            toast("Couldn't restore it: " + e.message);
          }
        );
    });
  }

  // ---------------------------------------------------------- image view

  /** The gallery's current order — its filters and search kept — of the
   * images, for stepping from one to the next. */
  function imageOrder() {
    return shownItems()
      .filter(function (x) {
        return x.kind === "image";
      })
      .map(function (x) {
        return x.id;
      });
  }

  function imageView(a, src, stage, tools, scope) {
    stage.classList.add("stage-image");
    var img = h("img", { class: "zoomable", alt: a.title, draggable: "false" });
    var canvas = h("div", { class: "image-canvas" }, [img]);
    stage.appendChild(canvas);
    var level = h("span", { class: "zoom-level", "aria-live": "polite" });
    var position = h("span", { class: "position" });
    var prevBtn = h("button", { class: "nav prev", type: "button", "aria-label": "Previous image", title: "Previous (←)", onclick: function () { step(-1); } }, [icon("prev")]);
    var nextBtn = h("button", { class: "nav next", type: "button", "aria-label": "Next image", title: "Next (→)", onclick: function () { step(1); } }, [icon("next")]);
    stage.append(prevBtn, nextBtn);
    tools.append(
      h("div", { class: "seg" }, [
        h("button", { class: "seg-btn", type: "button", "aria-label": "Zoom out", title: "Zoom out (−)", onclick: function () { zoomBy(1 / 1.5); } }, [icon("minus")]),
        level,
        h("button", { class: "seg-btn", type: "button", "aria-label": "Zoom in", title: "Zoom in (+)", onclick: function () { zoomBy(1.5); } }, [icon("plus")]),
      ]),
      h("button", { class: "btn small", type: "button", text: "Fit", title: "Fit (0)", onclick: function () { zoomTo(1); } }),
      h("span", { class: "spacer" }),
      position
    );

    var nw = 0;
    var nh = 0;
    var fit = 1; // the scale at which the whole image fits the stage
    var z = 1; // zoom, relative to fit
    var px = 0;
    var py = 0;

    function neighbours() {
      var order = state.items ? imageOrder() : [];
      var i = order.indexOf(a.id);
      return {
        i: i,
        count: order.length,
        prev: i > 0 ? order[i - 1] : null,
        next: i !== -1 && i < order.length - 1 ? order[i + 1] : null,
      };
    }
    function drawNav() {
      var nb = neighbours();
      prevBtn.hidden = !nb.prev;
      nextBtn.hidden = !nb.next;
      position.textContent = nb.i !== -1 && nb.count > 1 ? nb.i + 1 + " of " + nb.count : "";
    }
    function step(delta) {
      var nb = neighbours();
      var to = delta < 0 ? nb.prev : nb.next;
      // Stepping replaces this entry, so Back goes to the gallery.
      if (to) location.replace(artifactHash(to));
    }
    if (!state.items) {
      load().then(function () {
        if (!scope.dead) drawNav();
      });
    }
    drawNav();

    function clamp() {
      var w = nw * fit * z;
      var hh = nh * fit * z;
      var mx = Math.max(0, (w - stage.clientWidth) / 2);
      var my = Math.max(0, (hh - stage.clientHeight) / 2);
      px = Math.min(mx, Math.max(-mx, px));
      py = Math.min(my, Math.max(-my, py));
    }
    function apply() {
      clamp();
      img.style.width = nw * fit + "px";
      img.style.height = nh * fit + "px";
      img.style.transform = "translate(-50%, -50%) translate(" + px + "px, " + py + "px) scale(" + z + ")";
      level.textContent = Math.round(fit * z * 100) + "%";
      stage.classList.toggle("zoomed", z > 1.001);
    }
    function measure() {
      if (!nw) return;
      var pad = 16;
      fit = Math.min(1, (stage.clientWidth - pad) / nw, (stage.clientHeight - pad) / nh);
      if (!(fit > 0)) fit = 1;
      apply();
    }
    /** Zoom to `next` keeping the point (qx, qy) — relative to the stage's
     * centre — where it is. */
    function zoomTo(next, qx, qy) {
      next = Math.min(MAX_ZOOM, Math.max(1, next));
      qx = qx || 0;
      qy = qy || 0;
      px = qx - ((qx - px) * next) / z;
      py = qy - ((qy - py) * next) / z;
      z = next;
      if (z === 1) {
        px = 0;
        py = 0;
      }
      apply();
    }
    function zoomBy(f) {
      zoomTo(z * f);
    }
    function centreOffset(clientX, clientY) {
      var r = stage.getBoundingClientRect();
      return [clientX - r.left - r.width / 2, clientY - r.top - r.height / 2];
    }

    // Pointer: drag to pan when zoomed, pinch to zoom, swipe to step, click
    // to zoom in (or back to fit).
    var pointers = new Map();
    var start = null;
    var pinch = null;
    var moved = false;
    stage.addEventListener("pointerdown", function (e) {
      if (e.target.closest && e.target.closest(".nav")) return;
      if (e.pointerType === "mouse" && e.button !== 0) return;
      pointers.set(e.pointerId, [e.clientX, e.clientY]);
      stage.setPointerCapture(e.pointerId);
      if (pointers.size === 1) {
        start = {
          x: e.clientX,
          y: e.clientY,
          px: px,
          py: py,
          t: Date.now(),
          touch: e.pointerType !== "mouse",
          onImage: e.target === img,
        };
        moved = false;
      } else if (pointers.size === 2) {
        var pts = Array.from(pointers.values());
        var mid = centreOffset((pts[0][0] + pts[1][0]) / 2, (pts[0][1] + pts[1][1]) / 2);
        pinch = { d: Math.hypot(pts[0][0] - pts[1][0], pts[0][1] - pts[1][1]), z: z, mid: mid };
        moved = true;
      }
    });
    stage.addEventListener("pointermove", function (e) {
      if (!pointers.has(e.pointerId)) return;
      pointers.set(e.pointerId, [e.clientX, e.clientY]);
      if (pinch && pointers.size === 2) {
        var pts = Array.from(pointers.values());
        var d = Math.hypot(pts[0][0] - pts[1][0], pts[0][1] - pts[1][1]);
        if (pinch.d > 0) zoomTo((pinch.z * d) / pinch.d, pinch.mid[0], pinch.mid[1]);
        return;
      }
      if (!start) return;
      var dx = e.clientX - start.x;
      var dy = e.clientY - start.y;
      if (Math.abs(dx) > 4 || Math.abs(dy) > 4) moved = true;
      if (z > 1) {
        px = start.px + dx;
        py = start.py + dy;
        apply();
      }
    });
    function end(e) {
      if (!pointers.has(e.pointerId)) return;
      pointers.delete(e.pointerId);
      if (pointers.size < 2) pinch = null;
      if (pointers.size || !start) return;
      var dx = e.clientX - start.x;
      var dy = e.clientY - start.y;
      var swipe = start.touch && z === 1 && Math.abs(dx) > 50 && Math.abs(dx) > 1.5 * Math.abs(dy) && Date.now() - start.t < 800;
      if (e.type === "pointerup" && swipe) step(dx < 0 ? 1 : -1);
      else if (e.type === "pointerup" && !moved && start.onImage) {
        var q = centreOffset(e.clientX, e.clientY);
        if (z > 1) zoomTo(1);
        else zoomTo(2, q[0], q[1]);
      }
      start = null;
    }
    stage.addEventListener("pointerup", end);
    stage.addEventListener("pointercancel", end);
    stage.addEventListener(
      "wheel",
      function (e) {
        // A trackpad pinch arrives as a wheel with ctrlKey.
        if (!e.ctrlKey && z === 1) return;
        e.preventDefault();
        var q = centreOffset(e.clientX, e.clientY);
        if (e.ctrlKey) zoomTo(z * Math.exp(-e.deltaY / 100), q[0], q[1]);
        else {
          px -= e.deltaX;
          py -= e.deltaY;
          apply();
        }
      },
      { passive: false }
    );
    scope.listen(document, "keydown", function (e) {
      if (typingIn(e.target) || e.metaKey || e.ctrlKey || e.altKey || document.querySelector(".overlay")) return;
      if (e.key === "ArrowLeft") step(-1);
      else if (e.key === "ArrowRight") step(1);
      else if (e.key === "+" || e.key === "=") zoomBy(1.5);
      else if (e.key === "-" || e.key === "_") zoomBy(1 / 1.5);
      else if (e.key === "0") zoomTo(1);
      else return;
      e.preventDefault();
    });
    var ro = new ResizeObserver(measure);
    ro.observe(stage);
    scope.on(function () {
      ro.disconnect();
    });

    stage.classList.add("is-loading");
    api(src.url, { signal: scope.signal })
      .then(function (res) {
        return res.blob();
      })
      .then(function (blob) {
        if (isSvg(a)) blob = new Blob([blob], { type: "image/svg+xml" });
        img.onload = function () {
          nw = img.naturalWidth || 300;
          nh = img.naturalHeight || 150;
          stage.classList.remove("is-loading");
          measure();
        };
        img.onerror = function () {
          stage.classList.remove("is-loading");
          canvas.replaceChildren(h("div", { class: "notice" }, [h("p", { text: "This image can't be shown here. Download it to open it." })]));
        };
        img.src = scope.url(blob);
      })
      .catch(function (e) {
        if (aborted(e)) return;
        stage.classList.remove("is-loading");
        canvas.replaceChildren(h("div", { class: "notice" }, [h("p", { text: "Couldn't open it: " + e.message })]));
      });
  }

  // ------------------------------------------------------------ PDF view

  function pdfView(a, src, stage, tools, scope) {
    stage.classList.add("stage-pdf", "is-loading");
    var pagesEl = h("div", { class: "pdf-pages" });
    stage.appendChild(pagesEl);
    var where = h("span", { class: "position", "aria-live": "polite" });
    var level = h("span", { class: "zoom-level" });
    tools.append(
      where,
      h("span", { class: "spacer" }),
      h("div", { class: "seg" }, [
        h("button", { class: "seg-btn", type: "button", "aria-label": "Zoom out", title: "Zoom out", onclick: function () { zoom(1 / 1.25); } }, [icon("minus")]),
        level,
        h("button", { class: "seg-btn", type: "button", "aria-label": "Zoom in", title: "Zoom in", onclick: function () { zoom(1.25); } }, [icon("plus")]),
      ]),
      h("button", { class: "btn small", type: "button", text: "Fit width", onclick: function () { setScale("fit"); } })
    );

    var doc = null;
    var slots = []; // { el, w, h (unscaled), drawn: scale | null, task }
    var mode = "fit";
    var scale = 1;
    var PAD = 24;
    var dpr = window.devicePixelRatio || 1;

    function fitScale() {
      var w0 = slots.length ? slots[0].w : 612;
      return Math.max(0.1, (stage.clientWidth - PAD * 2) / w0);
    }
    function layout() {
      var before = stage.scrollHeight > 0 ? stage.scrollTop / stage.scrollHeight : 0;
      scale = mode === "fit" ? fitScale() : mode;
      level.textContent = Math.round(scale * 100) + "%";
      slots.forEach(function (s) {
        s.el.style.width = Math.floor(s.w * scale) + "px";
        s.el.style.height = Math.floor(s.h * scale) + "px";
      });
      stage.scrollTop = before * stage.scrollHeight;
      slots.forEach(function (s, i) {
        if (s.visible && s.drawn !== scale) draw(i);
      });
      track();
    }
    function setScale(next) {
      mode = next === "fit" ? "fit" : Math.min(5, Math.max(0.25, next));
      layout();
    }
    function zoom(f) {
      setScale(scale * f);
    }
    function draw(i) {
      var s = slots[i];
      if (s.task) s.task.cancel();
      var at = scale;
      doc.getPage(i + 1).then(function (pg) {
        if (scope.dead || !s.visible || at !== scale) return;
        var vp1 = pg.getViewport({ scale: 1 });
        if (vp1.width !== s.w || vp1.height !== s.h) {
          // A page of its own size: the slot takes it.
          s.w = vp1.width;
          s.h = vp1.height;
          s.el.style.width = Math.floor(s.w * scale) + "px";
          s.el.style.height = Math.floor(s.h * scale) + "px";
        }
        var vp = pg.getViewport({ scale: scale * dpr });
        var canvas = h("canvas", { class: "pdf-canvas", "aria-label": "Page " + (i + 1) });
        canvas.width = Math.floor(vp.width);
        canvas.height = Math.floor(vp.height);
        s.task = pg.render({ canvas: canvas, viewport: vp });
        return s.task.promise.then(
          function () {
            s.task = null;
            if (scope.dead || !s.visible || at !== scale) return;
            s.drawn = at;
            s.el.replaceChildren(canvas);
            s.el.classList.add("drawn");
          },
          function (e) {
            s.task = null;
            if (e && e.name === "RenderingCancelledException") return;
            s.el.replaceChildren(h("span", { class: "pdf-error", text: "Page " + (i + 1) + " couldn't be drawn" }));
          }
        );
      }).catch(function () {
        if (scope.dead) return;
        s.el.replaceChildren(h("span", { class: "pdf-error", text: "Page " + (i + 1) + " couldn't be read" }));
      });
    }
    function forget(i) {
      // Out of view: its canvas goes, so a long PDF holds only what is near.
      var s = slots[i];
      if (s.task) s.task.cancel();
      s.task = null;
      s.drawn = null;
      s.el.replaceChildren(h("span", { class: "pdf-num", text: String(i + 1) }));
      s.el.classList.remove("drawn");
    }
    var ticking = false;
    function track() {
      if (ticking) return;
      ticking = true;
      requestAnimationFrame(function () {
        ticking = false;
        if (!slots.length) return;
        var mid = stage.scrollTop + stage.clientHeight / 2;
        var k = 0;
        var lo = 0;
        var hi = slots.length - 1;
        while (lo <= hi) {
          var m = (lo + hi) >> 1;
          if (slots[m].el.offsetTop <= mid) {
            k = m;
            lo = m + 1;
          } else hi = m - 1;
        }
        where.textContent = "Page " + (k + 1) + " of " + slots.length;
      });
    }

    window.ArtifactPdf.open(location.origin + src.url, token())
      .then(function (t) {
        scope.on(function () {
          t.destroy();
        });
        return t.promise;
      })
      .then(function (d) {
        if (scope.dead) return;
        doc = d;
        return d.getPage(1).then(function (first) {
          if (scope.dead) return;
          var vp = first.getViewport({ scale: 1 });
          stage.classList.remove("is-loading");
          for (var i = 0; i < d.numPages; i++) {
            var el = h("div", { class: "pdf-page", "data-page": String(i + 1) }, [h("span", { class: "pdf-num", text: String(i + 1) })]);
            slots.push({ el: el, w: vp.width, h: vp.height, drawn: null, task: null, visible: false });
            pagesEl.appendChild(el);
          }
          var io = new IntersectionObserver(
            function (entries) {
              entries.forEach(function (e) {
                var i = Number(e.target.getAttribute("data-page")) - 1;
                var s = slots[i];
                s.visible = e.isIntersecting;
                if (s.visible && s.drawn !== scale) draw(i);
                else if (!s.visible && (s.drawn !== null || s.task)) forget(i);
              });
            },
            { root: stage, rootMargin: "800px 0px" }
          );
          slots.forEach(function (s) {
            io.observe(s.el);
          });
          scope.on(function () {
            io.disconnect();
            slots.forEach(function (s) {
              if (s.task) s.task.cancel();
            });
          });
          layout();
          stage.addEventListener("scroll", track, { passive: true });
          var ro = new ResizeObserver(function () {
            if (mode === "fit") layout();
          });
          ro.observe(stage);
          scope.on(function () {
            ro.disconnect();
          });
        });
      })
      .catch(function (e) {
        if (scope.dead || aborted(e)) return;
        stage.classList.remove("is-loading");
        stage.replaceChildren(
          h("div", { class: "notice" }, [
            h("p", { class: "notice-title", text: "This PDF couldn't be drawn" }),
            h("p", { text: (e && e.message) || String(e) }),
            h("p", { text: "Download it to open it in another reader." }),
          ])
        );
      });
  }

  // ----------------------------------------------------------- text view

  function textView(a, versions, src, stage, tools, scope, textOf) {
    var base = baseFor(a, versions, src);
    var views = [];
    if (a.kind === "markdown" || a.kind === "html") {
      views.push(["preview", "Preview"], ["source", "Source"]);
    } else if (a.kind === "table") {
      views.push(["table", "Table"], ["source", "Source"]);
    } else {
      views.push(["source", a.kind === "code" ? "Code" : "Text"]);
    }
    var comparable = base && base.size <= TEXT_RENDER_LIMIT && (src.size || 0) <= TEXT_RENDER_LIMIT;
    if (base) views.push(["changes", "Changes from v" + base.n]);

    var showing = views[0][0];
    var buttons = {};
    if (views.length > 1) {
      tools.appendChild(
        h(
          "div",
          { class: "seg tabs", role: "tablist", "aria-label": "View" },
          views.map(function (v) {
            var b = h("button", {
              class: "seg-btn text",
              type: "button",
              role: "tab",
              text: v[1],
              "aria-selected": String(v[0] === showing),
              onclick: function () {
                select(v[0]);
              },
            });
            buttons[v[0]] = b;
            return b;
          })
        )
      );
    }
    var viewScope = null;
    function select(which) {
      showing = which;
      Object.keys(buttons).forEach(function (k) {
        buttons[k].setAttribute("aria-selected", String(k === which));
      });
      if (viewScope) viewScope.dispose();
      viewScope = new Scope();
      scope.on(viewScope.dispose.bind(viewScope));
      var vs = viewScope;
      stage.className = "stage stage-text stage-" + which + (a.kind === "html" && which === "preview" ? " stage-page" : "");
      stage.replaceChildren(h("div", { class: "loading", text: "Loading…" }));
      var work =
        which === "changes"
          ? comparable
            ? Promise.all([textOf(versionUrl(a.id, base.n)), textOf(src.url)]).then(function (pair) {
                return diffView(pair[0], pair[1], base, src);
              })
            : Promise.resolve(
                h("div", { class: "notice" }, [
                  h("p", { class: "notice-title", text: "Too large to compare here" }),
                  h("p", { text: "Files over 2 MB aren't compared in the app. Download both versions to compare them." }),
                ])
              )
          : textOf(src.url).then(function (text) {
              return rendered(a, which, text);
            });
      work.then(
        function (node) {
          if (vs.dead) return;
          stage.replaceChildren(node);
        },
        function (e) {
          if (vs.dead || aborted(e)) return;
          stage.replaceChildren(h("div", { class: "notice" }, [h("p", { text: "Couldn't open it: " + e.message })]));
        }
      );
    }
    select(showing);
  }

  function rendered(a, which, text) {
    if (which === "preview" && a.kind === "markdown") {
      var doc = h("article", { class: "md" });
      doc.innerHTML = window.ArtifactMarkdown.render(text); // escapes every character of the source
      return h("div", { class: "doc" }, [doc]);
    }
    if (which === "preview" && a.kind === "html") return page(a, text);
    if (which === "table") return grid(a, text);
    return h("pre", { class: "code" }, [h("code", { text: text })]);
  }

  /** An agent's page, running in a frame with no origin: its scripts run,
   * but not as Octopus — no cookies, no storage, no reach into this app. */
  function page(a, html) {
    var frame = h("iframe", {
      class: "html-frame",
      sandbox: "allow-scripts",
      referrerpolicy: "no-referrer",
      title: a.title,
    });
    frame.srcdoc = html;
    return frame;
  }

  function grid(a, text) {
    var tsv = /\.tsv$/i.test(a.name);
    var parsed = window.ArtifactCsv.parse(text, tsv ? "\t" : ",", TABLE_ROWS);
    var rows = parsed.rows;
    if (!rows.length) return h("p", { class: "muted", text: "This table is empty." });
    var width = rows.reduce(function (m, r) {
      return Math.max(m, r.length);
    }, 0);
    function cells(tag, values) {
      var out = [];
      for (var k = 0; k < width; k++) out.push(h(tag, { text: values[k] || "" }));
      return out;
    }
    var table = h("table", {}, [
      h("thead", {}, [h("tr", {}, cells("th", rows[0]))]),
      h(
        "tbody",
        {},
        rows.slice(1).map(function (r) {
          return h("tr", {}, cells("td", r));
        })
      ),
    ]);
    return h("div", { class: "grid" }, [
      h("div", { class: "grid-scroll" }, [table]),
      parsed.truncated
        ? h("p", { class: "muted", text: "Showing the first " + TABLE_ROWS + " rows — download it for the rest." })
        : null,
    ]);
  }

  /** "Changes from vN": a line diff, unchanged runs folded (diff.js). */
  function diffView(before, after, base, src) {
    var result = window.ArtifactDiff.lines(before, after);
    var into = src.n ? "v" + src.n : "the current file";
    if (result.tooLarge) {
      return h("div", { class: "notice" }, [
        h("p", { class: "notice-title", text: "Too many changes to show line by line" }),
        h("p", {
          text:
            "v" + base.n + " and " + into + " differ by " + result.tooLarge +
            ", past what the app compares. Download both versions to compare them.",
        }),
      ]);
    }
    if (!result.added && !result.removed) {
      return h("div", { class: "notice" }, [
        h("p", { class: "notice-title", text: "No line changed" }),
        h("p", { text: "v" + base.n + " and " + into + " have the same lines; they differ only in line endings or a final newline." }),
      ]);
    }
    var lines = h("div", { class: "diff-lines", role: "table", "aria-label": "Changes from v" + base.n });
    function line(op) {
      var kind = op[0];
      var text = kind === "+" ? result.b[op[1]] : result.a[op[1]];
      return h("div", { class: "dl dl-" + (kind === "+" ? "add" : kind === "-" ? "del" : "same"), role: "row" }, [
        h("span", { class: "dl-n", text: kind === "+" ? "" : String(op[1] + 1) }),
        h("span", { class: "dl-n", text: kind === "-" ? "" : String((kind === "+" ? op[1] : op[2]) + 1) }),
        h("span", { class: "dl-sign", text: kind === "=" ? " " : kind === "+" ? "+" : "−", "aria-label": kind === "+" ? "added" : kind === "-" ? "removed" : null }),
        h("span", { class: "dl-text", text: text === "" ? " " : text }),
      ]);
    }
    window.ArtifactDiff.hunks(result.ops, 3).forEach(function (item) {
      if (item.op) {
        lines.appendChild(line(item.op));
        return;
      }
      var fold = item.fold;
      var btn = h("button", {
        class: "dl-fold",
        type: "button",
        text: "Show " + fold.length + " unchanged line" + (fold.length === 1 ? "" : "s"),
        onclick: function () {
          var frag = document.createDocumentFragment();
          fold.forEach(function (op) {
            frag.appendChild(line(op));
          });
          btn.replaceWith(frag);
        },
      });
      lines.appendChild(btn);
    });
    return h("div", { class: "diff" }, [
      h("p", { class: "diff-summary" }, [
        h("span", { class: "add", text: "+" + result.added }),
        h("span", { class: "del", text: "−" + result.removed }),
        h("span", { class: "muted", text: "lines, from v" + base.n + " to " + into }),
      ]),
      lines,
    ]);
  }

  // --------------------------------------------------------------- routing

  function route() {
    pageScope.dispose();
    pageScope = new Scope();
    bodyScope = null;
    var scope = pageScope;
    var hash = location.hash || "#/";
    var m = hash.match(/^#\/a\/([^/?#]+)(?:\/v\/(\d+))?/);
    if (m) {
      window.scrollTo(0, 0);
      // Escape goes back to the gallery from a viewer with nothing else open.
      scope.listen(document, "keydown", function (e) {
        if (e.key !== "Escape" || e.defaultPrevented || typingIn(e.target)) return;
        if (document.querySelector(".overlay") || document.fullscreenElement) return;
        location.hash = galleryHash();
      });
      return artifactPage(decodeURIComponent(m[1]), m[2] ? Number(m[2]) : 0, scope);
    }
    m = hash.match(/^#\/session\/([^/?#]+)/);
    return galleryPage(m ? decodeURIComponent(m[1]) : "", scope);
  }

  window.addEventListener("hashchange", route);
  route();
})();

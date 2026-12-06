# Artifacts: a gallery you can see, and versions you can go back to

> **Status:** in-progress — The Artifacts app becomes a thumbnail gallery with a real viewer (images you can zoom and step through, PDFs that render anywhere, pages and documents with a source view), and every publish keeps a version you can open, compare and restore.

Builds on [`apps-in-the-conversation.md`](apps-in-the-conversation.md) §6
(what an artifact is, the record, the app) and
[`app-tools-and-cards.md`](app-tools-and-cards.md) §7.2 (the conversation's
card drawn by kind). It changes one decision of the first: §11.1, "a reference,
not a copy" (§3 below says what is kept and why).

## 1. What is wrong today

Looked at on a copy of the live data (2026-12-06; 45 artifacts on the owner's
account, 42 of them images):

1. **The list shows no pictures.** Every image is a green `IMG` square beside
   its name, and thirty of them are called `image.png`. Nothing tells one from
   another without opening each.
2. **Every upload says "4 h ago".** The startup backfill (§6.2) dated each
   upload by the message that carried it, and messages older than
   `messages.created_at` have none, so it fell back to *now* — the moment of
   the backfill. The file on disk still says when it arrived.
3. **A PDF opens blank.** The app shows a PDF as a `blob:` URL in an
   `<iframe>`, which hands it to the browser's own PDF viewer. The app itself
   is a sandboxed frame (the side panel's `sandbox=…`), Chrome does not run its
   PDF viewer inside a sandboxed frame, and iOS Safari shows a blob PDF as one
   static page at best. Inside Octopus, the one place the app runs, a PDF is
   empty.
4. **A large page does not open.** `RENDER_LIMIT_BYTES` (2 MB) is the file
   viewer's limit for text it renders itself; the app applies it to HTML too,
   so a 6.9 MB saved web page is "too large or not a kind shown here".
5. **An image is a dead end.** It opens fitted to the box, with no way to look
   closer and no way to the next one without going back to the list.
6. **What the agent changed is gone.** An artifact is a reference (§11.1):
   when the agent rewrites the report, the old report no longer exists
   anywhere. "Make it shorter" cannot be undone, and nobody can see what
   changed.

Claude's artifacts do the things missing here: a gallery of previews, a viewer
with a source view, copy, download and full screen, and a version for every
change the model makes, with a switcher to go back. This plan takes all of
that and adapts it to what an artifact is here: a file in a working directory
or an upload, not a blob the model holds.

## 2. The shape

- **Thumbnails, made by the server** (§4): a raster image's thumbnail is a
  small WebP the server makes once with Pillow and keeps, so a gallery of
  phone photos costs tens of kilobytes per tile instead of megabytes. A PDF's
  first page, a document's opening lines, a table's corner and a page's own
  rendering are drawn by the app from a small read (§5.2).
- **Versions, kept at publish** (§3): every publish or save that changes the
  file's bytes keeps a snapshot, numbered. The working file is still the
  truth — what an artifact opens to is the file as it is now — and a version
  is what it was when it was published.
- **A viewer worth opening** (§5.3): images zoom and step; PDFs render with
  pdf.js inside the app, so they work in the panel and on a phone; pages and
  Markdown have a source view; text kinds can show what changed from the
  version before.

## 3. Versions

### 3.1 What a version is

**The file's bytes at the moment it was published.** Not every write: an agent
writes a file many times while making it, and only the publish says "this is
for you to look at" (the same reason §6.3 of the first plan refused
auto-detection).

- **Agent and user artifacts.** `publish` (both origins) reads the file
  through the runtime, hashes it (SHA-256), and compares the hash with the
  newest version's. Same bytes → no new version (a re-publish that only
  retitles stays at its number). Different → version *n+1*: the bytes are
  copied into the account's artifact store (§3.3) and a row is added.
- **Uploads.** An upload never changes, so it has exactly one version, and its
  bytes are the attachment itself — the version row points at the attachment's
  path rather than copying it.
- **Restore** (§3.4) makes a version too.

### 3.2 The record

```sql
CREATE TABLE artifact_versions (
    artifact_id TEXT NOT NULL REFERENCES artifacts(id) ON DELETE CASCADE,
    n INTEGER NOT NULL,             -- 1, 2, 3 … per artifact, never reused
    user_id TEXT,                   -- the owner (tenant isolation, as every table)
    origin TEXT NOT NULL,           -- agent | user | upload | restore
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,            -- the working file's, when it was kept
    stored_path TEXT,               -- the snapshot; the attachment for an upload;
                                    -- NULL when the file was too large to keep
    created_at TEXT NOT NULL,
    PRIMARY KEY (artifact_id, n)
);
```

- **Limits.** A snapshot is kept for a file up to **25 MB**; a larger one still
  gets its version row (number, size, hash, time) with `stored_path` NULL, and
  the viewer says that version's bytes were too large to keep. The newest
  **20** versions of an artifact keep their bytes; an older version's
  snapshot is deleted and its row stays, so the numbering and the history of
  *when* stay whole. Both numbers are module constants, not settings: nobody
  has asked to tune them.
- **Edited since.** `size` and `mtime` are the working file's at the moment it
  was kept, so "this file was changed after it was last published" is the
  current `stat` differing from the newest version's — exact, where the first
  plan's `modified_at > updated_at` was a guess that a re-publish defeated.
- **Existing artifacts.** A one-time step at startup (stamped in
  `history_state`, like the uploads backfill) gives every artifact without a
  version its version 1: an upload's points at its attachment, an agent or
  user artifact's file is snapshotted as it is now (a file already gone gets
  no version, and says it is missing as before).

### 3.3 Where the bytes live

Inside the account's attachment store, beside the per-session upload
directories: `<paths(owner).attachments>/.artifacts/` — what Octopus keeps on
the user's behalf, like what they sent. Not a new `UserPaths` field: the path
fields are the runtime wire protocol's (`wire.PATH_FIELDS`, `/v1/info`'s
templates), and a field added there is a protocol change every runtime
implementation must make, for a directory that needs no placement of its own.
A session id is twelve hex characters, so `.artifacts` can never be one.

```
.artifacts/<artifact id>/v<n>__<name>      a version's bytes
.artifacts/<artifact id>/thumb-<key>.webp  the thumbnail (§4)
```

Every read and write goes through the runtime's file ops, as every tenant file
does. Removing an artifact removes its directory; deleting a session removes
the directories of that session's artifacts before its rows go (the rows
cascade).

### 3.4 Restore

`POST /api/artifacts/{id}/versions/{n}/restore` writes version *n*'s bytes back
to the working file and keeps that as a new version (`origin='restore'`). The
path is re-confined exactly as a read is (`locate`), so a restore can write
only where the artifact's session may show a file. Refused (409) for an upload
(there is nothing to restore it over) and for a version whose bytes were not
kept. The working file is overwritten whatever it held: the confirmation in
the app says so, and when the file was edited since its newest version the
app says *that* too, because those edits are not a version and will be gone.

### 3.5 What the agent sees

`mcp__artifacts__publish` answers with the version it made (`version: 3`, or
the same number when nothing changed), and the note says which. `list` shows
each artifact's newest version. The agent is not given restore: putting back
an old file is the user's call, made where they can see both.

## 4. Thumbnails

`GET /api/artifacts/{id}/thumbnail?k=<key>` — a WebP of at most 480 px on its
longer side, for a raster image (`png`, `jpeg`, `gif`, `webp`, `bmp`,
`tiff`): the file read through the runtime (up to 40 MB), decoded by Pillow
with `MAX_IMAGE_PIXELS` bounding a decompression bomb, turned the way its EXIF
says (a phone photo is stored sideways), the first frame of an animation,
transparency kept. Made on first request on a worker thread (at most two at
once), written to the artifact's directory, and served from there afterwards.

- **The key** is `<size>-<mtime>` of the file the thumbnail was made from, and
  `ArtifactRead.thumbnail` carries it (null when there is no thumbnail to
  make: not a raster image, missing, too large). So the URL changes exactly
  when the file does, and the answer is `Cache-Control: private, max-age=31536000, immutable`:
  a gallery revisited costs nothing. A key that is not the current one is a
  404, and a new thumbnail replaces the old file.
- **Per version**: `GET /api/artifacts/{id}/versions/{n}/thumbnail` — the same
  for a kept version, so the version switcher shows what each was.
- SVG is not rasterized: the app shows an SVG itself, in an `<img>` (where its
  scripts never run), from the bytes — SVGs are small.
- An image Pillow cannot read gets no thumbnail (`thumbnail: null` after the
  first failure is remembered in the directory as `thumb-<key>.none`), and the
  tile shows the kind's glyph.

## 5. The Artifacts app

### 5.1 The gallery

- **Grid by default**, a list as the alternative (the choice kept in the app's
  `localStorage`). A tile is the preview (4:3), the title, and one line: the
  conversation, when, and `v3` when there is more than one version; a missing
  or edited artifact says so on the tile.
- **Sections by date** (Today, Yesterday, This week, then by month), newest
  first — by `updated_at`, which a new version moves.
- Filters and search as today. The count in the header counts what is shown.
- **Previews load as tiles come into view** (an `IntersectionObserver`), at
  most six at once, and every `blob:` URL is revoked when the page changes.

### 5.2 Previews, by kind

| Kind | Tile |
|---|---|
| image (raster) | the server's thumbnail (§4), `object-fit: cover` |
| image (SVG) | the SVG itself, in an `<img>` |
| pdf | the first page, drawn by pdf.js from ranged reads of the file |
| markdown / text | the opening lines, from the first 8 KB, as text |
| code | the language and the first lines, monospaced |
| table | the corner of the CSV (4 × 4) |
| html | the page itself, scaled down, in a `sandbox="allow-scripts"` frame with pointer events off — only for pages up to 2 MB; a larger one shows its `<title>` |
| file | the glyph, the extension and the size |

### 5.3 The viewer

One artifact, `#/a/<id>` (and `#/a/<id>/v/<n>` for a version):

- **Header**: title; the conversation, who made it, when; the **version
  switcher** — `v3 · 2 h ago · Octo` for each kept version, plus **Current
  file (edited)** when the working file differs from the newest version.
- **Actions**: Copy (the text of a text kind; an image as PNG through the
  Clipboard API), Download (this version's bytes), Full screen, Open the
  conversation, Restore this version (an older version of an agent or user
  artifact), Remove.
- **Image**: fitted; click or `+`/`-`/`0` to zoom (up to 8×) with the image
  draggable when larger than the box; `←`/`→` and on-screen arrows step through
  the gallery's current order (its filters and search kept), swipe on a phone.
- **PDF**: pdf.js renders the pages into canvases as they scroll into view,
  with page *k* of *n*, zoom, and fit to width. pdf.js is the SPA's
  `pdfjs-dist` dependency, published by the build at `/vendor/pdfjs/` — the
  legacy build (it runs on a phone's Safari), its worker, and what a real PDF
  needs beside them (CJK character maps, the standard fonts, the image
  decoders, the ICC profile); the dev server serves the same files from
  `node_modules`. The app and the conversation's card both load it from
  there, so there is one copy, at the version `package.json` pins, and none
  in the repository.
- **Page / Markdown**: Preview and Source. HTML up to 25 MB renders (the 2 MB
  limit is the file viewer's for text it renders itself, §1.4).
- **Changes**: for a text kind with an earlier kept version, "Changes from vN"
  shows a line diff (added / removed, unchanged runs folded), computed in the
  app.

### 5.4 The conversation's card

`ArtifactCard` (app-tools-and-cards.md §7.2) uses the same sources: an image's
thumbnail from §4 instead of the whole file, a PDF's first page through
pdf.js (loaded on demand, so the chat bundle does not carry it), and a `v3`
badge when there is more than one version. "Edited" comes from the server's
`edited` (§3.2), not from comparing times in the browser.

## 6. The dates

- `record_upload` dates an upload by its message when the message has a time,
  and by the file's modification time when it has none — the moment the file
  was written, which is the moment it was sent.
- A one-time repair (stamped in `history_state`) sets each upload artifact's
  `created_at` to the earlier of its stored date and its file's modification
  time, and `updated_at` with it when the two were equal. For an upload made
  live the two already agree; for a backfilled one it restores the real date.

## 7. API

| Route | |
|---|---|
| `GET /api/artifacts` / `{id}` | `ArtifactRead` gains `version` (newest number, 0 when none), `versions` (how many), `edited`, `thumbnail` (the key, or null) |
| `GET /api/artifacts/{id}/versions` | `ArtifactVersionRead[]`, newest first: `n`, `origin`, `size`, `sha256`, `kept`, `created_at`, `thumbnail` |
| `GET /api/artifacts/{id}/versions/{n}/content` | the version's bytes, by the same disposition rules as `content` |
| `GET /api/artifacts/{id}/thumbnail?k=` | §4 |
| `GET /api/artifacts/{id}/versions/{n}/thumbnail` | §4 |
| `POST /api/artifacts/{id}/versions/{n}/restore` | §3.4 → `ArtifactRead`, broadcasts `artifact_saved` |

Every one is scoped to the account like the routes it sits beside, and the
route-scoping test lists them.

## 8. Order of work

1. Backend: the dates (§6), the version table, store and step (§3), thumbnails
   (§4), the routes (§7), the MCP answer (§3.5) — with hermetic tests.
2. `pdfjs-dist` in the SPA, published at `/vendor/pdfjs/` by the build.
3. The app: gallery, previews, viewer, versions, restore.
4. The conversation's card.
5. Verified on a copy of the live data (the passive rig), then every tier.

## 9. Decisions (2026-12-06)

- **Pillow** for thumbnails: the user agreed after the trade-off was laid out
  (a new dependency, against a gallery that would otherwise download every
  original).
- **Versions** at publish, with bytes kept: the user agreed; this replaces
  `apps-in-the-conversation.md` §11.1's "a reference, not a copy" for what was
  *published*. The working file stays the truth for what an artifact opens to.

## 10. What this defers

Nothing.

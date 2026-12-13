# Applications in the conversation: cards, links and a side panel

> **Status:** shipped — A file opens as a preview instead of downloading; an Application can be opened at one of its own pages from a card in the chat, in the side panel beside the conversation; and the first bundled Application, Artifacts, collects what agents make.

> **Since octo step 4 (2026-12-08):** the agent reaches this through `octox`, not MCP tools — `octox apps list|open` and `octox artifacts publish|list` over `/api/v1`; the cards are unchanged. See [`octo-cli.md`](octo-cli.md) §8; what follows records the design as it was built then.

> **Implementation status: AGREED (2026-11-30), being built in §10's order.**
> §11 records the decisions taken in review.

Related: [`applications.md`](applications.md) (the app platform this extends),
[`application-backends.md`](application-backends.md),
[`app-agent-access.md`](app-agent-access.md),
[`agent-router-and-channels.md`](agent-router-and-channels.md) §5.9 (bundled
Applications, which this builds first), [`octo-cli.md`](octo-cli.md) §2.3
(app scopes), [`chat-scroll.md`](chat-scroll.md) §5 (late content reserves its
size), [`mobile.md`](mobile.md), [`runtime-providers.md`](runtime-providers.md)
§12 (where a tenant's files are read).

---

## 1. What is wrong today

**A file you sent opens as a download.** A thumbnail is
`<a href=… target=_blank>`, and the route answers `Content-Disposition:
attachment`, so the browser saves it; any other file is an explicit `<a
download>`. To look at the image you just sent you have to find it in your
Downloads folder. The app already has a good viewer — `FileViewerDialog`
(markdown, code, text, zoomable image, PDF, with download and copy) — but it
only knows working-directory paths and only `/showme` opens it.

**What an agent makes has nowhere to be.** A report, a chart, a slide deck: the
agent writes it into its working directory and says the path. To see it you
type `/showme`, or open a terminal. There is no "here is what I made" object in
the conversation, nothing collects them across sessions, and the agent itself
has no way to put something in front of you.

**An Application is a separate place.** An app opens only as the whole main
pane, only at its front page. An agent that has just written a note into
Sapphire cannot say "here it is" and have it open at that note; reading the
app means leaving the conversation.

These are one problem at three sizes: **the conversation cannot point at
things**, and the places those things live cannot be opened beside it.

## 2. The shape

Three mechanisms, each useful alone, which compose:

1. **The preview** (§3): every file in a conversation — an upload, a
   `/showme` path, an artifact — opens in one viewer, with download as an action
   inside it, never as the click.
2. **The app link and the side panel** (§4, §5): a framework-level way to name
   *a page of an Application* (`app` + `target`), render it in the conversation
   as a card, and open it in a resizable panel to the right of the chat — or
   full width. Any Application can be linked to: Sapphire, OctoFeature, one
   you built yesterday.
3. **Artifacts, the first bundled Application** (§6, §7): an artifact is a
   named reference to a file — one an agent published from its working
   directory, or one the user sent — listed and viewed by an official app that
   ships with Octopus. An artifact card in the chat is just an app link to that
   app.

The order is the build order (§10): 1 stands alone; 2 is the platform; 3 is the
first thing built on it.

## 3. The preview

### 3.1 Behaviour

- **Click a thumbnail or a file chip → the viewer opens on it.** Images open
  large (fit to screen; the viewer's existing zoom), PDFs inline, text /
  markdown / code rendered as `/showme` renders them. A file the viewer cannot
  render (a zip, a `.docx`) opens to a card with its name, type, size and a
  **Download** button — a click is still never a surprise download.
- **Download is a hover action.** On a pointer device each thumbnail and chip
  shows a small download button in its corner on hover (and on keyboard
  focus). On touch (`hover: none`, [`mobile.md`](mobile.md)) there is no hover:
  the tap opens the viewer, and download is in the viewer's header.
- **Arrow keys move between the files of the same message** (← / →; swipe on
  touch), the counter shows "2 of 5". Esc closes.

### 3.2 One viewer, three sources

`FileViewerDialog` is generalised from "a working-directory path" to a
**source**:

```ts
type ViewerSource =
  | { kind: "workspace"; sessionId: string; path: string }     // /showme
  | { kind: "attachment"; sessionId: string; attachmentId: string }
  | { kind: "artifact"; artifactId: string };                   // §6
```

Each source answers the same two questions the dialog already asks —
*meta* (kind, mime, size, name) and *bytes URL* — so the renderers are
untouched. `viewer` in the store becomes `{ source, siblings? }`;
`openViewer(sessionId, path)` stays as the `/showme` shorthand.

### 3.3 Serving, safely

- The attachment route gains `GET …/attachments/{id}/meta` (the
  `/files/meta` shape) so the viewer dispatches the same way.
- **Disposition is the request's choice, defaulting to safe:** `?download=1`
  answers `attachment` (the hover button); otherwise `inline` *only* for types
  that cannot run script when opened directly — raster images and PDF — and
  `attachment` for everything else. An uploaded `.html` or `.svg` must never
  render inline on Octopus's origin (that is script on the origin that holds
  the user's bearer). Text-like files reach the viewer through `fetch`, which
  is unaffected by disposition.
- Every inline answer carries `X-Content-Type-Options: nosniff` and
  `Content-Security-Policy: sandbox` — and the artifact route (§6.4) answers by
  these same rules, so there is one policy for a file of the user's, not two.

## 4. App links

### 4.1 What a link is

```
{ app: <application id>, target: <app-relative URL>, title, subtitle?, icon? }
```

`target` is a path + query + fragment *inside the app*, e.g.
`#/note/projects/octopus.md`. Opening a link loads `/apps/{app}/{target}` —
the URL the app is already served at. Nothing about this needs an app to
change: a link with an empty target opens the front page, which works for
every app that exists today.

### 4.2 How an app says which pages it has: `octopus.json`

An app opts into deep links with a manifest at its root:

```json
{
  "name": "Sapphire",
  "links": [
    { "target": "#/note/{path}", "describe": "A note, by its vault path (e.g. inbox/today.md)" },
    { "target": "#/search/{query}", "describe": "Search results" }
  ],
  "navigate": "hash"
}
```

- `links` is for the **agent**: it is what `mcp__apps__list` shows, so the model
  knows Sapphire has notes addressable by path. It is documentation the app
  owns, not a router Octopus enforces; `{placeholders}` are URL-encoded on
  substitution.
- `navigate` says how an **already open** app moves to a new target without a
  reload: `"hash"` (Octopus sets `location.hash`; the app listens to
  `hashchange`), `"message"` (Octopus posts `{type:"octopus:navigate",
  target}`; the app handles it), or absent (Octopus reloads the iframe at the
  new URL — always correct, merely slower).
- The build brief (`applications.md` §6) tells a building agent to write
  `octopus.json` and route by hash, so new apps are linkable by default.
  Sapphire gets the small change it needs (its router already has `go({view,
  path})`; it gains a hash reader and `hashchange`).

The manifest is also where the scopes of `octo-cli.md` §2.3 will be declared —
one file per app, not two.

### 4.3 The app ↔ Octopus message protocol

`window.postMessage` between the iframe and the SPA, versioned
(`octopus:v1:*`):

| Direction | Message | Meaning |
|---|---|---|
| Octopus → app | `navigate {target}` | Go to this page (when `navigate: "message"`) |
| app → Octopus | `location {target, title}` | "I am now at …" — the panel's title and the link "copy" / "open full" use it |
| app → Octopus | `open {app?, target, mode?}` | Open a link — another app, or this one full width (`mode: "panel" \| "full"`) |
| app → Octopus | `session {session_id}` | Go to this conversation (Artifacts' "Open the conversation"). The SPA fetches the session first and selects it only if this account can read it — an app naming someone else's session id gets a 404 and nothing moves |

The SPA accepts messages only from the iframe it mounted (`event.source`
check) and only of these shapes. Apps are same-origin today (§8), so they
*could* reach into the parent directly; the protocol exists so that they do not
have to, and so that the day apps move to their own origin nothing about them
changes.

## 5. The side panel

### 5.1 Layout

The session page gains an optional right panel: **chat | panel**, split by a
drag handle (min 360 px for each side; the split is remembered per device).
The panel's header: app icon and name, the page's title (from `location`),
and four actions — back (within the panel's own history), **open full width**
(the existing `ApplicationView`, at the same target), copy link, close.

- **One panel per session, one app in it at a time.** Opening another link
  replaces it; the panel keeps a back stack of what it showed, so "back" returns
  to the previous card's page. (Tabs are a decision, §11.)
- **The panel belongs to the session.** Switching sessions shows that
  session's panel (or none); coming back restores it. The iframe of the session
  you are on stays mounted, as `ChatView` itself does (`App.tsx`), so an app
  keeps its state while you scroll the chat.
- **Narrow screens** (`max-width`, [`mobile.md`](mobile.md)): there is no room
  for two columns, so the panel is a full-height sheet over the chat with a
  close and an "open full" — the same component, a different frame.

### 5.2 What opens it

- A **card** in the conversation (§5.3) — click opens the panel; ⌘/Ctrl-click
  or the card's "open full" opens `ApplicationView`.
- The **sidebar**: a pinned app gains "open beside chat" in its menu.
- An **app** asking (`open` message, §4.3) — e.g. Artifacts' "show in
  conversation".

### 5.3 The card

`AppLinkCard` — the app's icon, the link's title and subtitle, the app name,
and a thumbnail when the link carries one (an image artifact). It reserves its
full height before anything loads ([`chat-scroll.md`](chat-scroll.md) §5): a
card is one fixed shape. A link whose app is archived or gone renders the same
card, disabled, saying so — a transcript never shows a broken spinner.

The card *is* the result. A call whose card says everything its tool_result
can — the app link, the artifact, the bg chip, each including the refusal —
is shown as the call and its card, without the raw result row repeating it as
JSON (`web/src/lib/cardedTools.ts`). The row is filtered out of the list, not
rendered empty: a zero-height row throws off the virtualized list's
measuring, and paging back moves the list by how far the rows that stay have
moved, since a page can bring the call of a result that was showing alone. A
tool whose card does not show a refusal keeps its row — the delegation card,
for one, would hide a "No agent named …" answer.

The card is also live, and an app can draw cards of its own:
[`app-tools-and-cards.md`](app-tools-and-cards.md) §7.1 has the link card
follow its app's current status and the artifact card say "missing" or
"edited" as the file changes; §7.2 draws an artifact by its kind (a picture,
a document's opening lines, code, a table's corner, a page's title); and §6
is the `DataCard` an app's own tools answer with.

## 6. Artifacts

### 6.1 What an artifact is

**A named reference to a file in the session's working directory** — or, for
what the user sent, to the uploaded file.

- **A reference, not a copy** (decided in review, §11): the artifact *is* the
  file. Opening it shows what is on disk now — there is no second copy to drift
  from the first, and nothing to explain about which of two versions a card
  means. When the agent improves the report, the card opens the improved
  report.
- What follows from that, said rather than hidden: a file that has since been
  deleted (by the agent, by `/rewind`, by a cleanup) opens to "this file no
  longer exists at `<path>`", with the session it came from; the card in the
  transcript says the same. Archiving a session leaves its working directory,
  and so its artifacts, where they are.
- **Data in the core, view in the app.** As `agent-router-and-channels.md`
  §5.9 draws the line for the Board: the table and the routes are Octopus's
  (the conversation's cards must not depend on an app running); the browsing is
  the bundled Artifacts app's.

### 6.2 The record

Table `artifacts`: `id`, `user_id`, `session_id`, `agent_id`, `origin`
(`agent` | `upload` | `user`), `title`, `path` (absolute, on the tenant's
runtime), `kind` (`markdown` | `code` | `text` | `image` | `pdf` | `html` |
`table` | `file`, from the extension at publish time), `mime_type`,
`attachment_id` (for `upload`), `created_at`, `updated_at`.

- **One artifact per file per session:** `UNIQUE (session_id, path)`.
  Publishing a path again updates its title and `updated_at`; it does not make a
  second artifact.
- **Every upload is an artifact** (`origin='upload'`), created in the same
  request that saves the file, pointing at the attachment's path. Existing
  uploads are backfilled once at startup from the attachment metadata in each
  session's history, so an install upgrading to this sees everything it was
  ever sent.
- Size, modification time and existence are **not stored** — they are read
  from the runtime (`stat`) whenever the artifact is listed or opened, because
  the file is the truth.
- Deleting an artifact removes the reference only. Deleting a session removes
  its artifact rows (its working directory is the session's to clean up, as
  today); deleting an account deletes both.

### 6.3 How one gets made

- **The agent publishes:** a new in-process MCP namespace
  `mcp__artifacts__publish(path, title?)` — resolves the path against the
  session's working directory, confines it as the file viewer does (the
  session's roots, symlinks resolved on the runtime — `file_viewer.py`),
  checks it is a regular file, and answers the artifact id.
  `mcp__artifacts__list(session_only?)` lets it find what it published before.
  The tool's result is what the card renders from (§6.5), so the card is in the
  transcript exactly as the bg chip is — persisted, restored on reload,
  backend-agnostic (both harnesses get the same MCP namespace; no `if backend`).
- **The system prompt says when:** "when you produce a document, image, chart,
  or page meant for the user to look at, publish it" — one line in the shared
  assembly, beside the bg and delegation guidance.
- **The user sends:** every upload (§6.2).
- **The user picks:** the viewer's header gains "Save as artifact" for a
  `/showme` file (`origin='user'`).

Not auto-detection of every file a `Write` tool touched (decided, §11): most
writes are scaffolding, and a feed of everything is a feed nobody reads.

### 6.4 Serving

`GET /api/artifacts/{id}/content` streams the file through
`runtime_file_response`, with the §3.3 disposition rules, after confining the
stored path again — a reference is re-checked on every read, so a symlink
swapped in after publishing cannot point it outside the session's roots
(an upload is re-resolved through the attachment store, a published file
through the file viewer's `resolve_safe_path`). Served `no-store`: the file is
the truth, and a cached copy would be the second version §6.1 refuses.

**HTML artifacts** never render from this route — like any other HTML it is
answered as an attachment (§3.3). The Artifacts app fetches the text with the
bearer and renders it in `<iframe sandbox="allow-scripts" srcdoc=…>`: an
opaque origin, so an agent's page may run its own script but cannot read
Octopus's cookie, call its API as the user, or reach into the app around it.
This replaces the plan's first answer (`Content-Security-Policy: sandbox
allow-scripts` on an inline response): that needed the frame's URL to carry
the token, since a frame cannot send an `Authorization` header, and a `srcdoc`
frame needs no URL at all. The app fetches every artifact this way — images
and PDFs become `blob:` URLs — so no token appears in any URL it makes.

### 6.5 In the conversation

A `mcp__artifacts__publish` tool call renders as an `AppLinkCard` to
`{app: <Artifacts>, target: "#/a/<id>"}`, read from the call's own
tool_result (the pattern `lib/bgRunOutcome.ts` established): published → the
card; refused (no such file, outside the workspace) → the card says so;
published while the account's Artifacts app is archived → the artifact is
named, with no link to open.
Clicking opens the Artifacts app in the side panel at that artifact. An
upload's thumbnail stays as it is (§3) — it already is the card.

### 6.6 The Artifacts app

A bundled Application (§7) — `apps/artifacts/` in the repository:

- **List** — every artifact in the account, newest first; filter by agent, by
  session, by kind, and by origin (made by an agent / sent or saved by you);
  search by title and by the path as shown (relative to the working
  directory — never the absolute path, whose every segment would match).
- **Artifact page** (`#/a/<id>`) — the rendered artifact (the same renderers
  as the viewer, plus a table view for CSV and a sandboxed frame for HTML), its
  path, size and modification time, download, "open the session it came from",
  remove.
- `octopus.json` declares `#/a/{id}` and `#/session/{session_id}` (that
  session's artifacts), `navigate: "hash"`.

## 7. Bundled Applications

The platform piece `agent-router-and-channels.md` §5.9 calls for, built now
because Artifacts is the first to need it (the Board will be the second):

- **Source in the repo** (`apps/<slug>/`), served read-only from the install —
  updated by upgrading Octopus, never by an agent's build turn.
- **Per account, one row**: `applications` gains `bundled` (the slug, NULL for
  an ordinary app). The startup backfill and account creation install every
  bundled app for every account (pinned by default for Artifacts); the user can
  unpin or archive it like any app. Its `app_dir` is the install's
  `apps/<slug>`; it has no build session, and the Iterate popover becomes
  **Fork** — copy into an ordinary app the user owns and can change.
- **Data per account, decided by the token**: the app has no data of its own on
  disk; it reads the account's artifacts through `/api/artifacts` with the
  token it is opened with.
- **Not deletable while shipped**: archiving hides it; a later upgrade that
  drops a bundled app archives its rows.

## 8. Trust, stated plainly

An Application today runs same-origin with `allow-scripts allow-same-origin`,
and its cookie (`octopus_app_token`, `path=/apps`, not HttpOnly) is the
**user's own bearer**. An app can therefore do anything its owner can. That was
an accepted trade for apps the user's own agent wrote (`applications.md` §3) and
it does not change here. What changes is that apps now open *beside the
conversation* and receive links from it, so this proposal is careful about what
it adds:

- Nothing in §4–§5 widens what an app can reach; the message protocol only
  lets an app ask the SPA to open a link, which the user then sees.
- Content that is *not* an app — an uploaded file, an agent's HTML artifact —
  never runs on the origin (§3.3, §6.4).
- Real per-app permissions — manifest scopes, a scoped app token instead of the
  user's bearer — are `octo-cli.md` §2.3 and its step 3, deferred (§6). A
  bundled app is shipped with Octopus and trusted as Octopus is; the scoped
  token, when it exists, is what lets an *ordinary* app open in the panel
  without the user's bearer.

## 9. What the agent can do in a conversation

A new in-process MCP namespace, `mcp__apps__*`, in the default per-agent set
(backfilled like `schedule`):

- `list()` — the account's apps (live, not archived): id, name, description,
  and each app's `links` from `octopus.json`.
- `open(app, target?, title?)` — answers a link, rendered as an `AppLinkCard`.
  Opening is the user's click; the agent never moves the user's screen.

## 10. Order of work

Each step ships with its tests (vitest for the components and the pure
helpers, pytest for routes and the MCP namespaces, e2e for the flows) and
leaves `main` releasable.

1. **The preview** (§3): viewer sources, attachment meta + disposition rules,
   hover download, keyboard and swipe between a message's files.
2. **App links and the panel** (§4, §5): `octopus.json`, the message protocol,
   the split layout and its mobile sheet, `AppLinkCard`, `mcp__apps__*`, the
   build-brief change, Sapphire's hash routes.
3. **Bundled Applications** (§7): the `bundled` column, install-per-account,
   serving from the install, Fork.
4. **Artifacts** (§6): the table and the upload backfill, routes,
   `mcp__artifacts__*`, the prompt line, the card, "Save as artifact", and
   `apps/artifacts/`.

## 11. Decisions (review, 2026-11-30)

1. **An artifact is a reference to the file in the working directory**, not a
   snapshot — no second copy to fall out of step with the first (§6.1).
2. **Every file the user sends is an artifact** (§6.2).
3. **Publishing is explicit** — the tool, the prompt line, the user's button —
   not every written file (§6.3).
4. **Artifacts is a bundled app, built now**, which brings "bundled
   Applications" forward from `octo-cli.md`'s first step (§7).
5. **The panel shows one app at a time, with a back stack** (§5.1).
6. **Agents list and open apps from the conversation**; creating and changing
   apps stays a thing the user starts (§9).

## 12. What this defers

- **Per-app permissions and a scoped app token** — `octo-cli.md` §2.3 and its
  step 3, deferred there (§6); a genuine dependency, not deferred polish (§8).
- **Apps on their own origin** — what would make the panel safe for apps
  nobody on the account wrote (a template marketplace). The message protocol
  (§4.3) is written so apps need no change when it happens.

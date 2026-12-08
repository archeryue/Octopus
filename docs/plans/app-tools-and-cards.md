# App tools and live cards

> **Status:** shipped — An Application declares tools its backend runs, the agent calls them by name, and each result is a card the app describes and Octopus draws, which stays current after the call.

> **Since octo step 4 (2026-12-08):** the agent reaches this through `octox`, not MCP tools — `octox apps tools` and `octox apps call` over `/api/v1/apps`; the cards are unchanged. See [`octo-cli.md`](octo-cli.md) §8; what follows records the design as it was built then.

Builds on [`apps-in-the-conversation.md`](apps-in-the-conversation.md) (links,
the side panel, the card) and [`application-backends.md`](application-backends.md)
(an app's own server). The direction it points in, an Octopus that hosts MCP
Apps, is [`mcp-apps-host.md`](mcp-apps-host.md); §9 says how the two meet.

## 1. What is missing

An agent can do two things with an Application today: list it, and hand the
user a link into it (`mcp__apps__open`). It cannot *use* one. To find a note in
Sapphire it opens Sapphire's search page and the user reads the answer; the
agent never sees it. Everything an app knows stays behind its page.

The card has the same limit. `AppLinkCard` is one shape for every app (icon,
title, subtitle), so a search result, a build, a generated image and a note all
look like "a link to an app". Whatever a card shows is fixed when its call
returns, even when the thing it describes changes a minute later. The bg-task
chip is the one exception, because it follows a record Octopus updates.

Claude's connectors (MCP Apps) and Claude Code's plugins do three things we
don't. This plan takes those three:

1. **A tool comes with its card.** The app that runs a tool also says what its
   result looks like.
2. **The app describes the card; Octopus draws it.** The app sends data, not
   markup, and the transcript stays one fixed-shape list.
3. **A card follows what it shows.** It stays current after the call, as the bg
   chip does.

## 2. The shape

```
octopus.json  ──tools──▶  mcp__apps__<app>__<tool>  (the agent calls it)
                                │
                     Octopus POSTs to the app's backend
                                │
                 { text: for the model, card: for the user }
                                │
      text ─▶ the model reads it         card ─▶ a DataCard in the transcript
                                                   │
                     the app's backend PUTs a new version later ─▶ it redraws
```

## 3. Declaring tools: `octopus.json`

```json
{
  "links": [ ... ],
  "navigate": "hash",
  "tools": [
    {
      "name": "search_notes",
      "description": "Search the vault's notes by words in their title or body.",
      "input_schema": {
        "type": "object",
        "properties": { "query": { "type": "string" } },
        "required": ["query"]
      },
      "endpoint": "api/octopus/search"
    }
  ]
}
```

- `name`: `[a-z][a-z0-9_]{0,31}`, unique within the app.
- `description`: what the model reads. At most 1,024 characters.
- `input_schema`: a JSON Schema object (`type: "object"`), at most 8 KB.
  Octopus validates the arguments against it before calling the app, so a
  model's bad arguments come back to the model as a message and never reach
  the backend.
- `endpoint`: where the backend answers. App-relative, and must sit under
  `api/`, because a tool is always the app's own server
  (`/apps/{id}/api/*` is already that server's prefix). A tool is never
  pointed at a page.
- At most 8 tools per app. An app without a backend (no executable
  `start.sh`) declares none. Its `tools` are ignored with a log line, as any
  malformed entry is (`app_manifest.parse_manifest` is lenient, and stays so).

The build brief (`applications.md` §6) gains a paragraph telling a building
agent how to declare a tool and answer one. That makes new apps usable by
default, as hash routing made them linkable.

## 4. How the agent reaches them

The tools appear in the `apps` namespace as first-class MCP tools, named
`mcp__apps__<app>__<tool>`. `<app>` is the app's slug (its directory name),
cut to 20 characters, with a numeric suffix where two of an account's apps
would collide. The whole name stays within 64 characters, the limit both
CLIs pass through. A model sees `mcp__apps__sapphire__search_notes` and its
schema like any other tool, instead of discovering it through a generic
`call(app, tool, args)` and a description to read first.

Mechanism: the `apps` FastMCP server gets a `list_tools` / `call_tool` pair
that adds the account's app tools to the static `list` and `open`. They are
computed per request from the verified scope (`mcp_identity`), the same scope
`list` already reads. `list_tools` asks Octopus for the account's live apps and
their manifests (`GET /api/sessions/{sid}/apps`, which gains `tools`). The
lookup a call needs, name → (app, tool), is recomputed from the same answer, so
there is no registry to keep in step.

- **Scope:** an agent with `apps` in its MCP set sees every live,
  non-archived app of its account. A bundled app declares no tools today. An
  archived app's tools disappear with it.
- **Freshness:** both CLIs list tools when their MCP connection starts, which
  is at the start of a turn's process. A tool added to a manifest is therefore
  callable from the next turn. That is the same freshness `list` already has,
  and it is stated in the tool's own description of the namespace.
- `mcp__apps__list` also prints each app's tools (name and description).
  Asked "what can Sapphire do", the model answers without having to scan its
  tool list.

## 5. Calling one

`POST /api/sessions/{sid}/apps/{app}/tools/{tool}` is the session-scoped route
the MCP tool calls, as `open` calls `/apps/open`. It:

1. validates the arguments against `input_schema` (422 with the validator's
   message on failure);
2. mints a card id and writes an `app_cards` row (§7) in state `pending`;
3. starts the backend if it isn't running (`backend_supervisor.ensure_running`,
   the same path the proxy takes);
4. POSTs to `http://<dial>/<endpoint>` with

   ```json
   { "arguments": { ... }, "card_id": "c_…", "session_id": "…", "tool": "search_notes" }
   ```

   The request carries the header `X-Octopus-App-Token: <app scope token>`, so
   a backend can tell Octopus's call from a stray request on its port. A 60 s
   read timeout applies; a slower tool answers at once and finishes through the
   card (§7).
5. reads the answer:

   ```json
   { "text": "3 notes match \"octopus\": …", "card": { ... } }
   ```

   `text` is what the model reads, at most 32 KB. `card` is optional and is
   checked against §6; a bad card is dropped with the reason logged and put
   into the result, and the text still goes through. A non-2xx answer or a
   non-JSON body becomes an `Error …` text naming the status.

The MCP tool returns JSON the conversation reads back from the call's own
tool_result, in the pattern `open` and `publish` set:

```json
{ "text": "...", "card": { "id": "c_…", "app": "…", "version": 1, ... } }
```

The model reads the `text` and sees that a card exists. It does not need the
card's body, which is capped at 4 KB so it costs little either way.

## 6. The card

A card is data in a fixed vocabulary, drawn by one component, `DataCard`. An
app chooses one **layout** and fills its slots. Octopus decides every pixel.

```json
{
  "layout": "list",
  "title": "Notes matching “octopus”",
  "subtitle": "3 of 41 notes",
  "status": { "label": "Done", "tone": "ok" },
  "items": [
    { "title": "Octopus roadmap", "subtitle": "projects/octopus.md",
      "target": "#/note/projects%2Foctopus.md" }
  ],
  "actions": [
    { "label": "Open search", "open": "#/search/octopus" },
    { "label": "Summarize these", "send": "Summarize the three notes above." }
  ]
}
```

| Layout | Slots beyond the header | Fixed height |
|---|---|---|
| `summary` | `fields`: up to 6 `{label, value}` rows | header + one row per declared field |
| `list` | `items`: up to 5 `{title, subtitle?, target? or send?}` | header + `rows` rows, where `rows` = items at creation, at least 1 |
| `media` | `image`: an app-relative path, plus `caption` | header + a 16:9 box |
| `progress` | `progress`: `{value 0–1 or null, label}`, plus `fields` up to 3 | header + bar + fields |

Every layout has the header: the app's icon, `title` (one line, required),
`subtitle` (one line, always reserved, so a subtitle added later doesn't move
anything), and `status` (`{label, tone: ok|warn|error|busy}`). Every layout
may have an `actions` row of up to 3 buttons. Whether the row is there is
fixed by the first card; the buttons in it may change. A count such as "3 of
41" goes in the subtitle, not in a slot of its own.

- **Height is a function of the data**, computed before render: text is
  clamped to its lines, lists reserve their rows, and images draw in a fixed
  box. A card therefore obeys chat-scroll §5: it takes its final size before
  anything loads, because nothing in it loads late. The thumbnail's box is
  fixed and the image fills it.
- **Text is text.** Nothing in a card is HTML or Markdown, so nothing an app
  writes runs or renders as anything but characters.
- **Images are the app's own files** (`/apps/{id}/<path>`, the path
  normalized as a link target is). There are no external URLs, so a card
  cannot track who views it.
- **Actions run only on a click**, and there are three kinds. `open` shows a
  target in the app, beside the chat. Clicking an item with a `target` does
  the same. `full` shows it at full width. `send` sends its text as the
  user's next message, exactly as if they had typed it and pressed Enter, and
  is queued when a turn is running, as typed messages are. It is the one
  action that starts a turn. Its full text is the button's tooltip, so the
  user can read what they will send before they click. An item may carry a
  `send` instead of a `target` (never both): clicking the row sends it the
  same way. This is how a row acts on itself — Sapphire's checklist rows send
  "mark this done" — without a card ever holding state or calling the app:
  the turn it starts is the agent's, and the app's tool does the write.
- **While the call runs** the card is its header alone, from the tool's name,
  with a busy status. A layout is not known until the app answers (nothing
  declares one up front), so the body arrives with the answer, the way any
  tool row's result does. A failed call draws the error in the same
  header-sized frame. A card whose app is gone draws disabled, saying so
  (§5.3 of the parent plan).
- **A call that fails after the app drew** (the backend wrote a progress card
  mid-call, then died or timed out) keeps the card as the app's last word,
  in state `error`. Its status reads "Failed" so it does not spin forever
  over a call that has ended.

The transcript shows the call and its card, not the raw result JSON. App tools
join `CARDED_TOOLS` by prefix (`mcp__apps__*__*`). A tool that returns no card
keeps its result row, because then the text is the only thing showing what
happened.

## 7. Live cards

The card in a tool result is version 1. The truth lives in a table:

```sql
CREATE TABLE app_cards (
  id TEXT PRIMARY KEY,            -- c_<12 hex>
  app_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  user_id TEXT,                   -- the session's owner
  tool TEXT NOT NULL,
  state TEXT NOT NULL,            -- pending | ready | error
  shape TEXT,                     -- fixed at the first card: {layout, rows, fields, actions}
  data TEXT,                      -- the card JSON
  version INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

- **Who updates.** Only the app the card belongs to, by
  `PUT /apps/{id}/octopus/cards/{card_id}` with `{card, version}`. The caller
  is the backend (with `OCTOPUS_APP_TOKEN`, at `$OCTOPUS_CARDS_API/{card_id}`,
  a variable its environment gains beside `OCTOPUS_AGENT_API`) or the app's
  page (the same auth every `/apps/{id}/…` route takes). `octopus/` joins `api/` and `agent/` as a
  reserved prefix inside an app. The version must be the current one plus
  one, or the request gets 409 with the current version, so two writers cannot
  silently overwrite each other.
- **What an update may change.** The values, not the shape. The first card
  fixes the shape: the layout, the rows reserved (a list's items at creation),
  the field count (`summary`, `progress`), and whether there is an actions
  row. A list may show fewer items than it reserved, and its reserved rows
  stay blank. An update that would change the card's height is refused (422,
  saying which slot). This is
  how a live card keeps chat-scroll's promise: a card that moves the
  transcript under a reader is exactly what that plan removed.
- **Delivery.** An update broadcasts `app_card_updated {card}` to the
  session's viewers. On load and on reconnect the client fetches
  `GET /api/sessions/{sid}/cards`, the latest version of every card in the
  session, as it fetches bg tasks. `DataCard` draws the store's version when
  it has one, and the tool_result's otherwise.
- **The model** sees updates only when it asks. `text` was its answer at call
  time, and a later version is the user's view. (Feeding updates back into the
  conversation is what `mcp-apps-host.md` §6 does with
  `ui/update-model-context`, and it is deliberately not invented here first.)
- **Lifetime.** A card lives as long as its session. Archiving the session
  keeps it, and deleting the session deletes it. Deleting the app leaves the
  row and draws it disabled.

### 7.1 The built-in cards follow too

The same rule applies to the cards Octopus draws for itself:

- **App link** (`AppLinkCard`) draws the app's current status (building,
  failed, archived) from the applications store, which application events
  already keep current, instead of the status at call time.
- **Artifact** draws "missing" or "edited since it was published" from the
  artifact's live meta. "Edited" means the file's mtime is later than the
  artifact's `updated_at`. The meta is fetched when the card mounts, and again
  on an `artifact_saved` event, which a publish, a save and an upload now
  broadcast to the session's owner. Until now they broadcast nothing.
- **bg task**: already live.

### 7.2 Artifact cards by kind

An artifact card says what the artifact is at a glance, so each kind
(`artifacts.artifact_kind`: the viewer's kinds plus `html` and `table`) has
its own card. Each is one fixed shape: whatever loads late
(a picture, an excerpt) fills a box reserved before it arrives. Every card
opens the artifact in the Artifacts app beside the chat. Every card shows the
title, the file name with its size, and the live status of §7.1.

| Kind | The card |
|---|---|
| `image` | **Picture.** A 16:9 box with the image contained in it, on a neutral ground, and the title beneath. |
| `markdown`, `text` | **Document.** A page glyph and the title; then an excerpt: the first lines of prose, with Markdown syntax stripped (`#`, `*`, links reduced to their text), clamped to 3 lines. |
| `code` | **Code.** The language (from the extension) as a chip, and the first 5 lines in monospace, unhighlighted, clamped. |
| `table` | **Table.** The first 3 rows by up to 4 columns of the CSV, header row bold, cells clamped to one line, plus "*n* rows × *m* columns" (counted within the excerpt, "*n*+ rows" when cut). |
| `html` | **Page.** A globe glyph, the page's `<title>` (else the file name), and "Web page · opens in a sandbox". No live preview: an iframe per card is what the transcript can't afford, and the page runs when opened. |
| `pdf` | **PDF.** A PDF glyph, the title, and the size. |
| `file` | **File.** A generic glyph, the size, and a Download action, because nothing renders it. |

- **What is fetched.** The picture is fetched whole, the excerpt kinds only
  their first 8 KB (`Range: bytes=0-8191`, which the artifact file route
  already serves). Both go through the artifact's own route with the bearer as
  a blob, as the Artifacts app does, so no token is ever in a URL.
- **Missing.** A missing file keeps its card's shape, with the preview area
  saying "This file no longer exists".
- **The same component** draws the card wherever an artifact card appears.

## 8. Trust

- A tool runs on the app's own backend with the app's own privileges, which is
  what the app has today. Declaring a tool gives the app no new reach into
  Octopus. It gives the *model* a way to call the app, and the user approved
  that when they gave the agent the `apps` namespace.
- A card is data in a closed vocabulary. It can't run code, load an external
  resource, or act without a click. Its strings are length-capped (title 120,
  subtitle 200, a field value 200, an item 200) and the whole card is capped at
  4 KB.
- Updates authenticate as the app. One app cannot touch another app's card:
  the card's `app_id` must match the path's, and a 404 says nothing more.

## 9. Toward MCP Apps

[`mcp-apps-host.md`](mcp-apps-host.md) makes Octopus host MCP Apps:
third-party interactive views, in sandboxed iframes on their own origin. The
two designs are built to meet.

- **The split is MCP's.** `text` is MCP's `content`, the card is
  `structuredContent`, and an app tool is an MCP tool. When an Octopus
  Application can serve an MCP endpoint of its own, it keeps its tools and
  cards as they are.
- **A declarative card is the light path.** A tool can later add a `ui://`
  view as well, for interaction a card can't express. It would render inline
  on the sandbox origin and fill the panel when expanded. Neither path
  replaces the other.
- `app_cards` becomes the record a host keeps of a view's latest model
  context, so it is not thrown away.

## 10. Sapphire, first

Sapphire is the first consumer, so the feature is proven on a real vault
rather than a fixture:

- `search_notes(query)` returns a `list` card of the matches. Each item opens
  the note beside the chat, and `more` counts the rest.
- `read_note(path)` returns the note's text to the model and a `summary` card
  (title, folder, words, last change) whose action opens it.
- `pull()` returns a `progress` card that the backend updates while the git
  pull runs, and that ends `ok` or `error`. This is the live-card case.

The changes go into `~/.octopus-dev/applications/sapphire` (its `server.py`
and `octopus.json`), backed up first, as the hash-route patch was. The two
read-only tools are verified on the real vault. `pull` changes the vault, so
it is verified on a copy of it, served by a second Sapphire backend. The real
vault is pulled only when the user asks.

## 11. Tests

- **Manifest:** the tool schema, limits, `endpoint` under `api/`, and
  no-backend apps, all lenient as the existing tests are.
- **Namespace:** dynamic `list_tools` per account; names, cuts and
  collisions; a call routed to the right app; an archived app's tools gone;
  another account's apps invisible (tenant isolation, behavioural *and* in the
  structural route test).
- **Call route:** argument validation; backend not running → started; non-2xx
  / non-JSON / slow; a bad card dropped while the text goes through; the card
  row written.
- **Updates:** version check (409); shape check (422 for each slot); app
  mismatch (404); broadcast and snapshot route.
- **Frontend:**
  - `DataCard` for each layout, in the pending, error, disabled and updated
    states;
  - heights equal across versions;
  - each action (`open` / `full` / `send`);
  - carded-row filtering by prefix;
  - the artifact card for every kind, with heights equal before and after its
    preview loads, and the missing / edited states.
- **E2E fast:** a fixture app with a backend declares a tool. The test calls
  it through the route and checks the card. A backend PUT updates it live.
  Clicking an item opens the panel.
- **Real tier:** Claude and Codex each call a fixture app's tool and the card
  appears, which proves both CLIs list and call dynamic tools.
- **Real data:** Sapphire's three tools on the real vault, with screenshots
  read.

## 12. Order of work

1. Manifest `tools` + `GET …/apps` carrying them.
2. Call route, `app_cards`, card validation.
3. Dynamic tools in the `apps` namespace; `list` prints them.
4. `DataCard` + carded filtering; the store and snapshot; `app_card_updated`.
5. Update route with version and shape checks.
6. Built-in cards live (§7.1); artifact cards by kind (§7.2).
7. Build brief; Sapphire's tools.
8. Every tier; docs (this plan → shipped, the parent plan's §5.3, CLAUDE.md).

## 13. What this defers

- A card's own interactive UI (an iframe). That is MCP Apps, in
  `mcp-apps-host.md`, on a sandboxed origin, and not built twice.
- Pushing card updates to the model. This waits for
  `ui/update-model-context` in the host plan, which settles how a model is told
  about a change it didn't cause.

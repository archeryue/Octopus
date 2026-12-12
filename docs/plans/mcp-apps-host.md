# Octopus as an MCP Apps host

> **Status:** in-progress — Octopus renders MCP Apps (the MCP UI extension, `io.modelcontextprotocol/ui`) the way Claude does: a connector's interactive view inline in the conversation, expandable beside it, on a sandboxed origin of its own.

Designed 2026-12-05. Since 2026-12-09 it is the second half of
[`plugins.md`](plugins.md) (roadmap item 4). That plan owns what a view shares
with an App Card (the frame, the heights, the actions and their consent) and how
an Application provides one, which §8 here only pointed at. Since 2026-12-10 a
remote MCP server is simply what a **custom Connector** is (`plugins.md` §2).
This one owns its sign-in and tokens (§3), the proxy (§4), the sandbox (§5) and the protocol
(§6). Follows
[`app-tools-and-cards.md`](app-tools-and-cards.md), whose declarative cards are
the light path this plan's views sit beside.

## 1. Why

MCP Apps is the open standard for a tool that comes with its own interface. A
server marks a tool with `_meta.ui.resourceUri: "ui://…"`. A host that speaks
the extension renders that HTML in a sandboxed iframe, pushes it the tool's
input and result, and lets it call the server's tools, post a message into
the chat, or ask to be shown larger. Claude, ChatGPT and others host it, and
connectors such as Higgsfield ship views for it.

Octopus can't show any of them. Its agents can call a remote MCP server only
if the user configured it inside a CLI by hand. Even then, the view the server
offers is thrown away and the user sees JSON. Hosting the extension does two
things: every MCP Apps connector works in Octopus as it does in Claude, and
Octopus's own Applications get an interactive-view path that is a standard
rather than a protocol of our own.

Spec read for this plan: `specification/2026-01-26/apps.mdx`
(modelcontextprotocol/ext-apps), and Claude's host notes
(claude.com/docs/connectors/building/mcp-apps/*).

## 2. The shape

```
 CLI turn ──streamable HTTP──▶ Octopus /mcp/remote/<conn>  ──▶  remote MCP server
                                   │  (proxy: holds the token,        ▲
                                   │   filters app-only tools,        │ tools/call,
                                   │   records each call's result)    │ resources/read
                                   ▼                                  │
                          transcript: the call's view  ◀─postMessage─▶ sandbox origin
                          (inline, then the side panel)     (double iframe)
```

Four pieces, built in this order:

1. **Custom Connectors** (§3). A user adds a server by URL and signs in.
   Octopus holds the credential.
2. **The proxy** (§4). A CLI reaches the server only through Octopus, which is
   how Octopus sees each call and its result, and can answer for the view.
3. **The sandbox** (§5). A second origin serves the view, with the CSP the
   server declared.
4. **The view in the conversation** (§6, §7). This covers lifecycle, the
   protocol, display modes, and fitting into the virtualized transcript.

## 3. The custom Connector's connection

Built-in Connectors are Octopus's own MCP namespaces over a service's API. A
custom one is a remote MCP server, the kind `mcp`. What a person sees and which
addresses are allowed is `plugins.md` §2; underneath:

- **Adding one:** a URL (streamable HTTP; legacy SSE is not supported, as in
  Claude) and nothing else. The name comes from the server. Installed per account,
  like every connector.
- **Auth** follows the MCP authorization spec: protected-resource metadata, then
  the authorization server's metadata, then PKCE, with the `resource` named. How
  Octopus introduces itself is whichever the server takes, in the spec's order:

  1. A **client-id metadata document**: a public page at Octopus's own address
     (`/oauth/client.json`) whose URL *is* the client id. It needs
     `public_url` to be `https`, and it holds nothing about an account.
  2. **Dynamic registration.** The registered client is kept with the
     installation.
  3. Otherwise the form asks for a **client id** (and secret) made by hand, and
     shows the redirect address to register.

  EspHub is the first case and only that one: its authorization server (Clerk)
  has no registration endpoint (checked 2026-12-10). It also accepts an API key
  as the bearer, and some servers accept nothing else, so the form has **Use a
  key instead**. The redirect is driven by the existing login manager
  (`connectors/oauth.py`), with a provider built from discovery instead of a
  fixed table. Tokens are stored as every connector secret is, encrypted under
  the account's key, and refreshed by the connector manager's existing lifecycle.
  Whether a server has a sign-in is decided by its metadata, not by its first
  answer: EspHub introduces itself and lists its tools to anyone.
- **Agents** attach it like any connector, so it appears in an agent's form,
  and a turn assembles it through `assembly` like the others.

**The icons change places with it** (Archer, 2026-12-10). A Connector is now
something you plug in by its address, so it gets the plug that Channels has
today (`IconPlugConnected`), and Channels gets the bolt (`IconBolt`). They
change together, everywhere: the two rows in the sidebar's Manage group, each
Connector's row on the Connectors page, the empty Channels page, and an
Application's Connectors panel, whose plug is a slightly different one now.

## 4. The proxy

A turn never connects to the remote server. Its MCP entry is
`/mcp/remote/<installation>`, served in-process next to the built-in namespaces
(`mcp_http.py`), with the per-session bearer that already proves who is
calling. The proxy is a streamable-HTTP MCP server on one side and an MCP
client to the remote server on the other.

- **Initialize.** The proxy's client advertises the extension to the remote
  server: `capabilities.extensions["io.modelcontextprotocol/ui"] =
  {mimeTypes: ["text/html;profile=mcp-app"]}`. A server that offers views only
  to hosts that support them then offers them.
- **`tools/list`** is forwarded with two changes. Tools whose
  `_meta.ui.visibility` lacks `"model"` are removed, because the spec forbids
  showing app-only tools to the agent. And the proxy records name →
  `resourceUri` for the tools that have a view.
- **`tools/call`** is forwarded, and its whole `CallToolResult`
  (`content`, `structuredContent`, `_meta`) is recorded against the turn's
  tool-use id.
- **Tokens stay in Octopus.** The CLI holds the session bearer only, so no
  third-party credential is ever in a CLI's config, environment or process
  list. This is the same rule the runtime keeps for server variables
  (`runtime-providers.md`).
- **Harness-neutral.** Every CLI speaks streamable-HTTP MCP, so no
  profile learns anything new. The tool-use id the CLI reports is how the
  transcript row finds its recorded result.
- **Linking a call to its view.** The proxy stamps every result it returns
  with a call id of its own, `_meta["octopus/call"]`, and the profile says how
  that meets the CLI's tool-use id. Measured on all three on 2026-12-10, with
  three identical calls asked for at once:

  | CLI | What ties them | Exact? |
  |---|---|---|
  | Claude Code 2.1.332 | The request's `_meta["claudecode/toolUseId"]` *is* the tool-use id | Yes |
  | Codex 0.164.0 | The result's `_meta` comes back whole on the `mcp_tool_call` item, stamp included. (The request's `callId` appears nowhere in its stream) | Yes |
  | agy 1.5.27 | Nothing. It drops the result's `_meta` and sends no call id | By order: it starts one MCP call only when the last has ended |

  So the rule lives on `RuntimeProfile`, and matching by order (same session,
  same server, same tool, same arguments, oldest unmatched first) is the
  fallback for a CLI that offers neither.
- **What the model reads is settled here, not by the CLI.** Claude Code, given a
  result with both, shows the model `structuredContent` and drops `content`;
  Codex and agy show `content`. The extension says `structuredContent` is for the
  view and is not added to the model's context. So for a tool that has a view the
  proxy records the whole result, and passes the CLI `content` alone. Another
  tool's `structuredContent` goes through, up to the size every Connector's
  result is held to. `outputSchema` is left out of every listing, since a CLI
  that has read one refuses a result without its `structuredContent`.

## 5. The sandbox origin

A view never runs on Octopus's origin. A second origin serves the spec's
double iframe:

- **Where.** `OCTOPUS_PAGES_ORIGIN` (`settings.pages_origin`): a second name
  for this same server, such as `https://octo-pages.endlex.ai`, never the one
  people use. `server/pages.py` answers every request for that name before
  anything of Octopus's sees it, and serves one thing there: the outer frame.
  Without it no page is shown, and a tool that has one is read as its text.
  Every page shares that one origin; a wildcard domain giving each Connector
  a name of its own, as Claude does, is what a second name for each would
  need, and one origin per Octopus is what the tunnel gives today.
- **Only to an address Octopus signed.** The SPA asks Octopus for a frame's
  address, which carries the page's declared domains and the origin allowed to
  show it, signed with the master key and good for a day. The response's own
  headers are built from it: the CSP, and `frame-ancestors` naming Octopus. So
  neither the page nor a site that found the address can widen them, and the
  name serves nothing to anyone else.
- **The outer frame** is a static proxy page on that origin
  (`allow-scripts allow-same-origin`). It announces
  `ui/notifications/sandbox-proxy-ready`, receives
  `sandbox-resource-ready {html, csp, permissions}`, and creates the inner
  iframe. It forwards every message except the `sandbox-*` ones, in both
  directions.
- **CSP** comes from the resource's `_meta.ui.csp` (`connectDomains`,
  `resourceDomains`, `frameDomains`, `baseUriDomains`) and is set on the outer
  frame's response; the page is a `srcdoc` frame inside it, which takes that
  policy. With none declared, the spec's restrictive default applies.
  An undeclared domain is never allowed. Entries without a scheme are dropped.
- **Permissions** (`camera`, `microphone`, `geolocation`, `clipboardWrite`)
  map to the iframe's `allow` attribute only after the user grants them for
  that connector. What was granted is reported in `hostCapabilities.sandbox`.
- **First display** asks the user, once per connector, with **Allow once** and
  **Always allow**, before any of the connector's views loads.

## 6. The protocol

JSON-RPC 2.0 over `postMessage`, through the outer frame. The SPA side is one
module (`web/src/lib/mcpAppsHost.ts`), and it accepts messages only from the
frame it mounted, as `AppPanel` does today.

**Handshake.** The view sends `ui/initialize`, and Octopus answers with
`hostInfo`, `hostCapabilities` (`openLinks`, `serverTools`,
`serverResources`, `logging`, `sandbox`) and `hostContext`. Octopus sends
nothing until `ui/notifications/initialized`.

`sandbox` is what the page's frame was actually given, in the standard's own
shape: `permissions` keyed by name (`{camera: {}}`), and `csp`, the declared
sources a policy can carry (`pages.granted`, the same value the frame's policy
is signed with). A tool told without a title or description has neither key in
`toolInfo.tool`, never a null. Pages are built on the MCP Apps library
(`@modelcontextprotocol/ext-apps`), whose `App` validates every answer and
notification and refuses the whole page on one wrong field: Higgsfield's first
page, on 2026-12-12, refused `ui/initialize` because `sandbox.permissions` was
a list. So the host is tested against that library, not against our reading
of the spec (§10).

**Host context:**
- `theme` and `styles.variables`, mapped from `tokens.css` onto the spec's
  `--color-*`, `--font-*`, `--border-radius-*` and `--shadow-*` names.
- `displayMode`, `availableDisplayModes` and `containerDimensions`.
- `locale`, `timeZone` and `platform` (`web`, or `mobile` at mobile width).
- `deviceCapabilities` and `safeAreaInsets`.
- `toolInfo {id, tool}`.

Changes go out as `host-context-changed`.

**Host → view:**
- `tool-input-partial`, while the model is still writing the call, if the
  stream carries partial input.
- `tool-input`, once.
- `tool-result` or `tool-cancelled`.
- `ui/resource-teardown`, before an unmount Octopus chooses (§7).

**View → host:**

| Request | What Octopus does |
|---|---|
| `tools/call` | Proxied to the same connection only. Allowed for tools whose visibility includes `"app"`, or omits visibility. Runs without a prompt, as in Claude, because the user already allowed the view. |
| `resources/read` | Proxied to the same connection. |
| `ui/message` | Posts a user message into the session, marked as from the connector, and starts a turn. The first time per connector it asks first. |
| `ui/open-link` | Opens in a new tab after a confirmation naming the host. |
| `ui/request-display-mode` | `inline` ↔ `fullscreen`. Needs a recent click or key press in the view. Answers with the mode actually set. |
| `ui/update-model-context` | Keeps the latest per view, overwriting the previous one. It goes into the session's next turn as a block at the head of the prompt the CLI reads, naming the connector and saying it is the page's; the message its person sees is unchanged, and every harness gets it the same way. |
| `ui/notifications/size-changed` | Resizes the inline frame within its cap (§7). |
| `notifications/message` | The connector's log, on the Harness page. |

## 7. In the conversation

**Display modes:** `inline` (a frame under the tool call) and `fullscreen`,
which is `AppPanel`, the side panel `apps-in-the-conversation.md` built. The
panel's own **full width** works too. That is what you click in Claude, and
Octopus already has the panel. `pip` is not offered. A view that declares only
`fullscreen` draws as a card that opens the panel.

**The transcript is virtualized,** and chat-scroll promises that nothing
changes height under a reader. A live iframe per tool call breaks both unless:

- **The height is known before mount.** A view's last reported height is
  stored with its record and is the placeholder's height when the row next
  renders. A first render uses a default (240 px). Inline height is capped at
  480 px. Claude also clips inline views, and asks them to fit without nested
  scrolling.
- **A growth the reader didn't cause is held.** A `size-changed` while the row
  is above the viewport is applied only when it scrolls into view, or kept for
  the next mount. At the bottom, stick-to-bottom follows it, as it follows any
  row.
- **It mounts lazily.** The iframe exists while its row is within about one
  screen of the viewport (IntersectionObserver), and is torn down
  (`ui/resource-teardown`) when it leaves. A remount replays `tool-input`
  and `tool-result` from the record, which is what Claude does when it
  lazy-mounts a stored conversation. A view keeps no state of its own across
  mounts; the spec says to keep state on the server, and Claude says the same.
- **Instances:** one per call. When the panel shows a view, a new view from
  the same connector replaces it, and the old one returns inline, as in Claude.

**Text fallback:** the tool's `content` is always in the transcript as the
call's result. A view that never loads (sandbox unreachable, permission
declined, the record lost) leaves that result readable, so nothing is lost
that the model saw.

## 8. Octopus Applications as MCP Apps

Designed in [`plugins.md`](plugins.md) §3: a tool in `octopus.json` names a page
of the app's own, which speaks this protocol and runs in this sandbox. The card
of `app-tools-and-cards.md` stays for what a card can say.

## 9. Trust, stated plainly

- A view is third-party code. It runs on another origin, under the CSP its
  server declared, with no Octopus cookie or bearer in reach, and it can act
  only through the messages in §6.
- What a view can do without asking: call its own server's app-visible tools,
  and resize. What it can't do without the user: post a message (first time per
  connector), open a link, go fullscreen without a gesture, or use a device.
- The remote server's token never leaves Octopus (§4).

## 10. Tests

- **Hermetic:**
  - a fake remote MCP server with a view: one stateless test server, run
    in-process;
  - the proxy's list filtering, call recording and token isolation;
  - the auth discovery chain against fakes;
  - the per-account connector rows, and tenant isolation of `/mcp/remote/*`.
- **Frontend unit:** the host protocol module, message by message; the
  context mapping; the height and lazy-mount rules. And the host against the
  library pages are built with (`mcpAppsHost.conformance.test.ts`): the
  library's own `App` connects to `AppBridge`, takes its input and result, hears
  a change of context, asks for each thing a page may ask, and is torn down;
  and the context `PluginView` builds passes the library's
  `McpUiHostContextSchema` at a desk, full screen and on a phone. The library
  is pinned (`2.0.4`), so moving it is a change that runs these tests.
- **E2E:** a fixture MCP App built on that library (its self-contained bundle,
  carried in the page and imported from a blob) rendered inline:
  - handshake, input and result;
  - a `tools/call` from the view;
  - expanding to the panel;
  - a remount replaying;
  - CSP blocking an undeclared fetch;
  - the sandbox origin unable to read Octopus's cookie.
- **Real tier:** every CLI calls a tool through the proxy, and the record
  links to their tool-use ids.
- **Real connector:** one public MCP Apps server, end to end. Which one is the
  user's choice (Higgsfield needs their account).

## 11. Order of work

1. Prove call ↔ tool-use linking through a proxy on every CLI (§4); write the
   result into this plan. **Done** (2026-12-10).
2. Custom Connectors with discovery-based OAuth, in place of the old kind, and
   the two icons exchanged (§3), with the proxy their tools go through (§4).
   **Built** (2026-12-11). A connection out is held per session, so a server that
   keeps state keeps it for one conversation, and let go after five idle minutes.
   A turn starts on the list of tools kept from the last ten minutes, and a
   server that is down does not take its tools away: the call says what is wrong.
   What is left of §4, for step 4, is the record of each call's whole result.
3. The sandbox origin and its outer frame. **Built** (2026-12-11, §5).
4. The host protocol, inline views, lazy mount and heights. **Built**: each call
   with a page is kept (`plugin_views`) and placed under its call in the
   browser (Claude Code's id, else in order), which the real tier checks on
   every CLI.
5. Display modes through `AppPanel`; consent and permissions. **Built**.
6. `ui/update-model-context`. **Built**: it rides in the next turn's prompt,
   which every harness reads the same way, and never in the message its person
   sees.
7. Every tier; docs. **Built**; a real Agent's call and its page in a browser
   is `web/e2e/plugin-pages.spec.ts`.

## 12. What this defers

- `pip` display mode and app-provided tools (`tools/list` from a view into the
  agent's tool set, Claude's "app tools"). Both are optional in the spec. They
  can come once a real connector uses them.
- Octopus Applications serving MCP themselves (§8), until a real app needs a
  view a card can't be.

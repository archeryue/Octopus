# Plugins: what enriches the Octopus session interface

> **Status:** shipped — A custom Connector is an MCP server you add by its address; when it or one of your Applications brings an interactive page (MCP Apps), the session shows it, in the same frame and with the same actions as App Cards.

**A Plugin enriches the Octopus session interface. A Channel connects something
outside to Octopus Agents** ([`channels.md`](channels.md)). Settled with Archer
on 2026-12-09, with the demand Channels has too: **no provider may bring its
own implementation.**

## 1. The words

**There is nothing called a Plugin to add.** You add a Connector. If it brings
pages of its own, they appear in the session (Archer, 2026-12-10: "why not just
make the MCP Apps as the custom Connectors?").

| | Is | Comes from |
|---|---|---|
| **Connector** | A service your Agents can use: its tools, and its pages if it has any | Built in (GitHub, Gmail, EndlexAPI), or **custom**: an MCP server's address |
| **Application** | A program with pages of its own, which you open | Your Agents build it |
| **App Card** | A small fixed summary in a session. Octopus draws it from data | An Application |
| **Plugin** | An interactive page in a session: a picker, a chart, an editor | A Connector or an Application |

A Connector is a Channel seen from the other side. Through a **Channel** an
outside app reaches your Agents; through a **Connector** your Agents reach an
outside service. One app is one Channel, one server is one Connector, and each
is connected by an address and a sign-in. Claude uses the same words: Octopus
is a custom connector there.

An earlier draft had an MCP server as a connector underneath and a Plugins page
on top, with its own *Add*. That was one thing under two names, and a person
would have had to know which of them a server was before adding it. Most servers
have tools only, some have pages too, and one may gain them later. The Connector
is the same either way.

**Cards and Plugins both stay.** App Cards are not replaced by Plugins and not
turned into them: every card that works today goes on working, unchanged
([`app-tools-and-cards.md`](app-tools-and-cards.md)). A card *shows* something;
a Plugin is for *doing* something a card cannot hold. The Application chooses,
and most will need only cards. What the two share is underneath (§5).

**One standard for every Plugin: MCP Apps**
([`mcp-apps-host.md`](mcp-apps-host.md)), whoever wrote it. That is what
connects Octopus to the ecosystem, and it works both ways. A page built for
Claude runs here unchanged, and a page an Application brings is one other hosts
could show.

## 2. Custom Connectors

Until now a custom connector was an OAuth client and an API base, filled in by
hand: six or more values from a provider's developer console, for one `request`
tool that leaves the Agent to know the API. Nobody has one (checked 2026-12-10:
no definitions in production). **It is replaced, not kept beside the new one.**

**Adding one** is an address and a sign-in. *Add custom Connector* on the
Connectors page asks for the server's URL, opens its sign-in if it has one, and
shows what it brings: its name, its tools, and whether it has pages. The name is
the server's own and can be changed, as a Channel's can. Then it is turned on
for the Agents that should have it, like any Connector.

- **One kind, `mcp`,** beside `github`, `gmail` and `endlexapi`. Its address and
  its registered client belong to the installation, so each person adds their own
  and no admin defines a kind first. The same server can be added twice, for two
  accounts on it. How the sign-in is discovered is `mcp-apps-host.md` §3.
- **Its tools reach Agents through Octopus** (`mcp-apps-host.md` §4), on every
  engine. Until now such a server had to be configured by hand inside one CLI,
  and an Octopus turn did not see it: EspHub is one, and is the first to move.
- **A tool can be switched off** on the Connector's card, for a server that
  brings more than its person wants an Agent to have.
- **Which addresses.** `https` and a public host. A private or loopback address
  is for an admin only: the request is made by Octopus's own machine, so anyone
  else could use it to look around inside. The check is on the address actually
  connected to, at every connection, not only on the name typed.
- **What the server says is data.** Its tool descriptions go where every tool's
  do. Its `instructions` and its name do not go into the Agent's system prompt
  as ours: the prompt says only that the Connector is there and lists its tools.
- **What goes.** `CustomConnector`, `GenericOAuthProvider`, the generic
  `request` namespace, the form, and `/api/connectors/custom`. The
  `custom_connectors` table stays, empty and unread, so the previous release
  still starts after a rollback.

## 3. Two providers, one path

```
 a Connector    ──┐   tools/call, ui:// resource
                  ├──▶  Plugin host  ──▶  sandboxed page in the session
 an Application ──┘   its backend, its own file
```

A provider answers three questions, and nothing after that knows which it was:

```python
class PluginProvider(Protocol):
    async def views(self) -> list[ViewSpec]: ...       # which tools have an interface
    async def resource(self, uri: str) -> Resource: ... # the page, its CSP and permissions
    async def call(self, tool: str, args: dict) -> ToolResult: ...
```

**A Connector** is a provider when its server's tools name a `ui://` resource.
Nothing is set for that: the host reads it from the server's own list. The
built-in kinds could bring pages through the same path and need none today.

**An Application** names a page on a tool it already declares in
`octopus.json`:

```json
{
  "name": "pick_note",
  "description": "Let the person choose notes from the vault.",
  "input_schema": { "type": "object", "properties": { "query": { "type": "string" } } },
  "endpoint": "api/octopus/pick",
  "view": { "page": "plugins/pick.html" }
}
```

- `page` is a file of the app's own, served to the host as
  `ui://<app>/plugins/pick.html`. It speaks the same `ui/*` protocol as any MCP
  App, so the page's author follows public documentation, not ours.
- Its `tools/call` reaches that app's declared tools and no others, through
  the route `octox apps call` uses.
- The app has its Agents, its backend and its data already; nothing is
  installed or signed in to, so an Application is not turned into a Connector.
  Archiving the app takes its Plugins with it.
- The build brief teaches a building Agent when to choose which: a card to
  *show* something, a Plugin when the person has to *do* something a card
  cannot hold.

A tool may have both. The Plugin is shown, and the card is what stands in its
place wherever a Plugin cannot be drawn (§7).

## 4. Where a Plugin runs

Always on the sandbox origin, under the CSP its resource declares, with no
Octopus cookie or token in reach: `mcp-apps-host.md` §5, §6. An Application's
Plugin runs there too. One place to run means one thing to get right, and a
page that behaves in the sandbox behaves in other hosts.

What differs is trust, and it is a value on the provider, not a second path:
a Connector's pages ask the person before the first one loads (once or
always), and your own Application's do not.

## 5. What Plugins and App Cards share

Built once, used by both. Today most of it is inside `DataCard`, `AppLinkCard`,
`ArtifactCard` and `AppPanel`; step 4 takes it out.

**The frame.** `SessionFrame` holds everything that appears in a session beside
the words:

- **Its height is known before anything loads.** A card's is computed from its
  first version and never changes. A Plugin's is the last it reported, 240 px
  the first time, at most 480. One that grows while it is above the reader waits
  until it is seen (`chat-scroll.md` §5).
- **Four states:** waiting, shown, failed, and *provider gone* (an archived
  app, a disconnected Connector), which keeps its place and says so.
- **Who it is from** is drawn by Octopus, outside the content, so no Plugin
  can pass for another.
- **Larger is the side panel**, the same one an Application's page opens in, and
  the same sheet on a phone.
- **Mounted when near.** For a card that costs nothing; for a Plugin it keeps a
  long session from holding forty live pages.

**The way out.** Whatever a click or a page can cause goes through one
function with one policy:

| Action | App Card | Plugin | What happens |
|---|---|---|---|
| `open` | `open`, `full`, an item's `target` | `ui/request-display-mode` | Beside the chat |
| `send` | `send` | `ui/message` | The person's next message |
| `call` | — | `tools/call` | A tool of the same provider |
| `link` | — | `ui/open-link` | A new tab, after naming the site |
| `tell` | — | `ui/update-model-context` | Goes to the Agent with the next turn, labelled as the Plugin's |

A card's click is the person's, on a button Octopus drew, so it acts at once. A
Plugin's message is a program's: `open` needs a recent click inside it, and
`send` asks the first time for each provider. A `call` whose tool needs the
person's Confirm still asks for it.

**What stays apart**, because it is different: `app_cards` keeps a card's
versions, which the app's backend moves on; `plugin_views` keeps a Plugin's
resource, the call's input and result, its last height and what it last told
the model, from which it is replayed after a reload. Neither table is a copy of
the other.

## 6. Rules, each a test

1. Nothing outside a provider asks which provider it is.
2. Nothing outside `SessionFrame` sets a height or opens the panel for
   something in a session.
3. A card body and the Plugin host reach the app only through the one action
   function.
4. Both providers pass one conformance suite, with the same page:

   - the page gets its input and its result, and again after a reload;
   - its frame moves nothing below it, before, during or after loading;
   - it can call its provider's tools, and no one else's;
   - `send` makes exactly one message, and queues behind a running turn;
   - without a click it cannot open, and without consent it cannot send;
   - an undeclared host is blocked; Octopus's cookie cannot be read;
   - a message from any other frame is dropped;
   - provider gone: the place stays, and nothing in it acts;
   - the Agent's text is the same whether or not it ever draws;
   - another account, or another provider, gets a 404.

   App Cards run the cases that apply to them.

Then e2e with the reference MCP App from `ext-apps`, served by a test MCP server
and by a fixture Application; and on the real tier, each CLI calling one of
each.

## 7. Where there is no Octopus page

A conversation that comes through a Channel may be read in Slack. There, a
card is written out: title, status, rows, a link, and its `send` actions as
buttons if the Channel has them. A Plugin becomes its card if the tool has
one, else its tool's text, and the link.

## 8. The Connectors page

There is no page for Plugins. Connectors, built in and custom, are listed on the
one page they have today. A card says what its Connector brings, *tools* or
*tools and pages*, which tools are switched off, and what its pages were allowed:
to load without asking, to send a message, to use the camera. Each can be taken
back there. Connectors takes the plug icon and Channels the bolt
(`mcp-apps-host.md` §3). An Application's page says the same about the Plugins it brings.

## 9. What this defers

- **Your Plugins inside Claude.** The Channel's MCP server could offer an
  Application's tool with its page, and Claude would draw it. Written to the
  same standard, the page is ready for that; it waits for Channels. One cost is
  known: Claude's chats give no MCP Task to a tool that has a view.
- **`pip`**, and tools a page offers the Agent: both optional in the standard.
- **A directory of Connectors.** An address is enough to start.
- **An API that has no MCP server.** An Agent can call one itself, or build an
  Application whose backend does. The old custom connector was meant for this.

## 10. Order of work

1. **The `mcp` SDK from 1.26 to 2.x** (done 2026-12-11). Nothing looks different: the built-in
   Connectors and the Channel's server answer every client as before. 1.x stops
   at revision 2025-11-25, and 2.x brings client-id metadata and the MCP Apps
   extension.
2. **Custom Connectors** (§2; `mcp-apps-host.md` §3, §4), in place of the old
   kind, with the two icons exchanged. Useful with no page at all.
   *Done when* EspHub is added by its address alone, and an Agent on each of the
   three engines uses a tool of it. Built 2026-12-11, and true of a test server
   with a sign-in of its own; EspHub reads Octopus's public page to know it, so it
   is tried once this is deployed.
3. **The sandbox origin** (§4). Built 2026-12-11 (`server/pages.py`).
4. **Take out what is shared**: `SessionFrame` and the action function, with
   the cards and the panel moved onto them. Nothing looks different, which is
   how it is judged.
   **Built 2026-12-12.** `web/src/components/SessionFrame.tsx` is the frame (a
   height set on its own element before paint and held while it is above the
   reader, `onNear` for mounting, the Octopus-drawn from line);
   `web/src/lib/sessionAction.ts` is `act()`, the one way out with the policy
   of §5. An app's card, an app link, an artifact and a page draw in it and go
   out through it; `SessionFrame.test.tsx` holds the four files to rules 2 and 3.
5. **The Plugin host**, with Connectors as its first provider.
   *Done when* a published MCP App works in a session after adding its address.
   Built 2026-12-11 against a page written to the standard; Higgsfield's are
   tried once `octo-pages.endlex.ai` is live. What cards and pages share (step 4)
   is taken out with step 6, when the second provider makes both shapes real.
6. **Applications as the second provider.** *Done when* it passes the suite with
   no change to the host, and Sapphire has a Plugin that earns its place.
   **Built 2026-12-12.** `server/plugin_views.py` asks a provider for a view's
   `Source` (`ConnectorPages`, `ApplicationPages`) and nothing after that asks
   which it was; `plugin_views.provider` / `provider_id` say whose, and
   `installation_id` stays the column the release before reads ('' for an
   app's, which that release keeps as a place). A tool names its page in
   `octopus.json` (`"view": {"page": …, "csp": …}`); `octox apps call` answers
   with the view's id, and the conversation places the page under the shell
   call whose result names it. An app's own pages show without asking; `send`
   still asks, kept per app (`applications.page_trust`). The browser sets trust
   through the view (`PUT /api/views/{id}/trust`) and never names a provider.
   **Live 2026-12-13** in production (`b1dcf67`), with Sapphire's `pick_notes`
   installed on the live app and its page working in the conversation, and
   Higgsfield's pages working from its custom Connector (Archer, 2026-12-13).
   Sapphire's Plugin is `pick_notes`: every note of the vault, by folder, with
   search and checkboxes, sent back as the person's next message — what a card
   of five rows cannot hold. It is an install of its own
   (`pick_notes` in `octopus.json`, its backend function, `plugins/pick.html`
   with the MCP Apps library inlined), applied to the live app with the release
   that can show it, since an app's files are live the moment they change.
7. Every tier; docs; the A2A announcement to every Agent.

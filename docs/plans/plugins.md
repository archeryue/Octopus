# Plugins: what enriches the Octopus session interface

> **Status:** in-progress — A Plugin is an interactive interface inside a session, written to the MCP Apps standard; a third party's MCP server or one of your own Applications can provide one, and it shares its frame, actions and panel with App Cards.

**A Plugin enriches the Octopus session interface. A Channel connects something
outside to Octopus Agents** ([`channels.md`](channels.md)). Settled with Archer
on 2026-12-09, with the demand Channels has too: **no provider may bring its
own implementation.**

## 1. The words

| | Is | Made by |
|---|---|---|
| **Plugin** | An interactive page inside a session: a picker, a chart, an editor | A third party, or one of your Applications |
| **App Card** | A small fixed summary an Application shows in a session. Octopus draws it from data | An Application |
| **Application** | A program with pages of its own, which you open | Your Agents |
| **Connector** | An account an Agent can act on | Octopus, or an MCP server you add |

An Application can therefore show itself in three ways, from light to rich: a
**card**, a **Plugin**, and its own **pages** beside the chat.

**Both stay.** App Cards are not replaced by Plugins and not turned into them:
every card that works today goes on working, unchanged
([`app-tools-and-cards.md`](app-tools-and-cards.md)). A card *shows* something;
a Plugin is for *doing* something a card cannot hold. The Application chooses,
and most will need only cards. What the two share is underneath (§4).

**One standard for every Plugin: MCP Apps**
([`mcp-apps-host.md`](mcp-apps-host.md)), whoever wrote it. That is what
connects Octopus to the ecosystem, and it works both ways. A Plugin built for
Claude runs here unchanged, and a Plugin an Application brings is one other
hosts could show.

## 2. Two providers, one path

```
 an MCP server  ──┐   tools/call, ui:// resource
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

**An MCP server** is added by URL, once, with one sign-in. If its tools name a
`ui://` resource it appears under Plugins; its tools reach Agents as a
connector's do, whether or not it has one. `mcp-apps-host.md` §3 and §4 are
that connector and the proxy in front of it.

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
  installed or signed in to. Archiving the app takes its Plugins with it.
- The build brief teaches a building Agent when to choose which: a card to
  *show* something, a Plugin when the person has to *do* something a card
  cannot hold.

A tool may have both. The Plugin is shown, and the card is what stands in its
place wherever a Plugin cannot be drawn (§6).

## 3. Where a Plugin runs

Always on the sandbox origin, under the CSP its resource declares, with no
Octopus cookie or token in reach: `mcp-apps-host.md` §5, §6. An Application's
Plugin runs there too. One place to run means one thing to get right, and a
page that behaves in the sandbox behaves in other hosts.

What differs is trust, and it is a value on the provider, not a second path:
a third party's Plugins ask the person before the first one loads (once or
always), and your own Application's do not.

## 4. What Plugins and App Cards share

Built once, used by both. Today most of it is inside `DataCard`, `AppLinkCard`,
`ArtifactCard` and `AppPanel`; step 1 takes it out.

**The frame.** `SessionFrame` holds everything that appears in a session beside
the words:

- **Its height is known before anything loads.** A card's is computed from its
  first version and never changes. A Plugin's is the last it reported, 240 px
  the first time, at most 480. One that grows while it is above the reader waits
  until it is seen (`chat-scroll.md` §5).
- **Four states:** waiting, shown, failed, and *provider gone* (an archived
  app, a disconnected server), which keeps its place and says so.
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

## 5. Rules, each a test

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

## 6. Where there is no Octopus page

A conversation that comes through a Channel may be read in Telegram. There, a
card is written out: title, status, rows, a link, and its `send` actions as
buttons if the Channel has them. A Plugin becomes its card if the tool has
one, else its tool's text, and the link.

## 7. The Plugins page

Lists every Plugin, grouped by provider: what it shows, which tools, whether it
may load without asking, what it was allowed. *Add* takes an MCP server's URL.
An Application's Plugins are listed with a link to the app and cannot be added
or removed there, since they come and go with it. Connectors keeps its page.

## 8. What this defers

- **Your Plugins inside Claude.** The Channel's MCP server could offer an
  Application's tool with its page, and Claude would draw it. Written to the
  same standard, the page is ready for that; it waits for Channels. One cost is
  known: Claude's chats give no MCP Task to a tool that has a view.
- **`pip`**, and tools a page offers the Agent: both optional in the standard.
- **A directory of Plugins.** A URL is enough to start.

## 9. Order of work

1. **Take out what is shared**: `SessionFrame` and the action function, with
   the cards and the panel moved onto them. Nothing looks different, which is
   how it is judged.
2. **An MCP server as a connector**, by URL (`mcp-apps-host.md` §3, §4). Useful
   with no Plugin at all. It wants the `mcp` SDK moved from 1.26 to 2.x, since
   1.x stops at revision 2025-11-25.
3. **The sandbox origin** (§3).
4. **The Plugin host** and the MCP server as its first provider.
   *Done when* a published MCP App works in a session.
5. **Applications as the second provider.** *Done when* it passes the suite with
   no change to the host, and Sapphire has a Plugin that earns its place.
6. Every tier; docs; the A2A announcement to every Agent.

# Plugins: what enriches the Octopus session interface

> **Status:** in-progress — An Application's card and an MCP App become two forms of one Plugin: one record, one frame, one set of actions and one way to stay current, inside the session.

**A Plugin is what enriches the Octopus session interface. A Channel is what
connects something outside to Octopus Agents** ([`channels.md`](channels.md)).
That is the whole of the two ideas, in Archer's words (2026-12-09). Today's
Plugins are an Application's card and an MCP App, and the demand is the same as
for Channels: **no form may be its own implementation.**

## 1. What a Plugin is, and is not

A Plugin is something interactive an Agent's work puts *into the session*,
beside the words: a list of notes you can click, a build that
fills its bar, a third party's picker or chart.

| | Is | Is it a Plugin? |
|---|---|---|
| **Application** | A program with pages that you open | No. It *provides* Plugins |
| **Connector** | An account an Agent can act on: Gmail, GitHub, an MCP server | No. An MCP server *provides* Plugins |
| **Application card** | What Sapphire shows in the chat | **Yes** |
| **MCP App** | What an MCP server shows in the chat | **Yes** |
| **Channel** | How a conversation is reached from elsewhere | No |

So nothing about connectors or Applications changes here: not how they are
installed, signed in to, given to an Agent or called. A connector gives an
Agent *tools*. A Plugin is what the person *sees and touches* because a tool
was called.

There are two **forms**, and the difference between them is who draws:

- **Card.** The provider sends data in a closed vocabulary, Octopus draws it
  ([`app-tools-and-cards.md`](app-tools-and-cards.md), shipped). Light, native,
  safe by construction.
- **View.** The provider sends a web page, and Octopus shows it in a sandbox on
  another origin ([`mcp-apps-host.md`](mcp-apps-host.md), an open standard).
  It can be anything, and is a stranger's code.

## 2. What exists, and what would go wrong

Cards ship today and are built around Applications: `app_cards` has an
`app_id`, `DataCard` takes an app, updates arrive as `app_card_updated`, the
panel holds an app. The MCP Apps plan, written before this one, would add its
own record of each call, its own frame with its own heights, its own messages
and its own consent. Beside them, `AppLinkCard` and `ArtifactCard` each carry
a frame of their own already.

Five questions, then, with a separate answer per form: how tall am I, am I
current, what may a click do, what is left when my provider is gone, and how
do I open larger. They should have one answer each.

## 3. The shape

```
 a tool call ─▶ provider ─▶ text ────────────▶ the model
               (an Application,  └─ a Plugin ─▶ the person
                an MCP server)         │
                          ┌────────────┴──────── one copy ───────────────┐
                          │ record · frame · height · updates · actions  │
                          │ · consent · panel · what is left without it  │
                          └──────┬────────────────────────────┬──────────┘
                              Card body                   View body
                           Octopus draws data        sandboxed page (MCP Apps)
```

The **provider** decides the form; either provider may use either. An
Application shows a card by default and can name a view when a card cannot
express it. An MCP server that names a `ui://` resource shows a view.

### The record

`plugins` replaces `app_cards`, one row per thing shown:

```
plugins (id, session_id, user_id, tool_use_id,
         provider_kind 'app'|'connector', provider_id, tool,
         form 'card'|'view',
         state 'pending'|'ready'|'error', version,
         height,          -- fixed by the first version (card) or last reported (view)
         data,            -- card: its JSON. view: the resource, the call's input and result
         model_context,   -- what it last told the model, if anything
         created_at, updated_at)
```

It is the only truth about what is on screen. A reload, a second browser or a
row scrolled back into view draws from it. The migration copies `app_cards`
across and keeps its ids, so an Application's backend goes on updating
`$OCTOPUS_CARDS_API/<card_id>` without a change.

### The contract

On the server a form is a value:

```python
@dataclass(frozen=True)
class PluginForm:
    form: Literal["card", "view"]
    validate: Callable[[dict], dict]          # what may be stored
    fits: Callable[[Plugin, dict], bool]      # may this version replace that one
    as_text: Callable[[Plugin], str]          # for a place that cannot draw it (§6)
```

On the client it is a body: a component given `{plugin, act, size}`, where
`act` is the only way out (§4). A body never fetches, never opens a window,
never posts a message and never sets its own height.

As for Channels, each rule is a test: a body imports only the contract;
nothing outside a form compares a form; both forms pass one conformance suite.

## 4. Actions: one way out

Everything a Plugin can cause goes through one function, `act`, with one
policy. A card's button and a view's `postMessage` are two ways to write the
same five things:

| Action | Card | View (MCP Apps) | Octopus |
|---|---|---|---|
| `open` | `open`, `full`, an item's `target` | `ui/request-display-mode` | Beside the chat, in the panel |
| `send` | `send` | `ui/message` | The text becomes the person's next message |
| `call` | — | `tools/call` | The same provider's tool, never another's |
| `link` | — | `ui/open-link` | A new tab, after naming the site |
| `tell` | — | `ui/update-model-context` | Goes with the next turn, marked as the Plugin's words |

- **A card's click is the person's click**, on a button Octopus drew with
  words they can read, so `open` and `send` run at once, as today.
- **A view's message is a program's.** It needs a recent click inside the view
  to `open`, and consent the first time each provider wants to `send`.
- **`call` is a view's only.** A card holds no state and calls nothing. Its row
  sends a message and the Agent does the work, which is how Sapphire's
  checklist works, and it stays so.
- A `call` whose tool needs the person's Confirm still asks for it. A Plugin
  gets no right its provider does not have.

## 5. The frame

One component, `PluginFrame`, is in the transcript for every Plugin:

- **Height is known before anything loads**, from the record. A card's is
  computed from its first version and never changes. A view's is the last it
  reported, 240 px the first time, at most 480. A view that grows while it is
  above the reader waits until it is seen (`chat-scroll.md` §5).
- **States are the same for both:** waiting for the call, shown, failed, and
  *provider gone*: an archived app, a disconnected server. The last keeps its
  place and says so.
- **Provenance is always visible:** the provider's icon and name, drawn by
  Octopus outside the body, so a view cannot pass for another.
- **Larger is the side panel**, one panel for an Application's page, a card
  opened and a view expanded. `panelStore`'s entry gains the Plugin kind beside
  the app. On a phone it is the sheet it already is.
- **Bodies are mounted when near.** For a card that costs nothing. For a view
  it is what keeps a long transcript from holding forty iframes; a remount
  replays from the record.

`DataCard` becomes the card body and keeps its four layouts. `AppLinkCard` and
`ArtifactCard` move into the same frame, keeping their own bodies, as the cards
Octopus's own apps show. A background task's chip, a delegation and a question
form are not Plugins: they are the conversation's own machinery.

**Updates.** A new version is written to the record and broadcast as
`plugin_updated`; on load the client takes `GET /api/sessions/{sid}/plugins`.
Both replace today's card-only pair. A version is the last plus one, or 409.

## 6. Where there is no Octopus page

A conversation that arrives through a Channel may be read in Telegram. A
Plugin still has to mean something there:

- A **card** is data, so `as_text` writes it out: the title, its status, its
  rows, and a link to it in Octopus. Where the Channel has buttons, its `send`
  actions are buttons.
- A **view** becomes its tool's text and the link.

In the other direction, Claude draws MCP Apps itself, so an Octopus card could
appear inside a Claude chat. That is worth having and is not free (§9).

## 7. Trust

- A card cannot run code, load from outside its app or act without a click.
- A view runs on another origin, under the CSP its server declared, with no
  cookie or token of Octopus in reach. The person allows a provider's views
  once or always, before the first one loads.
- What a Plugin `tell`s the model is data from that provider, labelled so,
  latest only, at most 4 KB.
- A provider touches its own Plugins only. Another's is a 404.

## 8. Conformance

`web/src/plugins/conformance.tsx` runs every body, and
`tests/test_plugins.py` every form, through the same cases:

1. The frame's height is the same before, during and after loading.
2. An update changes what it says and moves nothing below it.
3. A reload and a second browser show the same version.
4. A failed call shows the failure, in place.
5. A provider gone shows that, in place, and nothing can be clicked.
6. The model's text is the same whether or not the Plugin ever draws.
7. `open` puts it in the panel, and closing returns to the same spot.
8. `send` makes exactly one message, and queues behind a running turn.
9. An action the form does not have is refused, not ignored.
10. A message from any frame but its own is dropped.
11. One provider's Plugin is a 404 to another, and one account's to another.
12. `as_text` gives something a person can use without the page.

Then e2e: a fixture app's card, and the reference MCP App from `ext-apps`,
through the same spec file. Real tier: each CLI makes one of each.

## 9. What this defers

- **Octopus cards inside Claude**, as MCP Apps on the Channel's MCP server. A
  tool with a view also loses MCP Tasks in Claude's chats, so it wants a
  tool of its own, and Channels working first.
- **`pip`** and tools a view offers the Agent: both optional in the standard.
- **A gallery of Plugins.** One is seen when its provider is used; there is
  nothing to install.

## 10. Order of work

1. **One Plugin for what exists.** The record, the frame, `act`, the suite;
   cards, app links and artifact cards moved onto them. Nothing looks
   different, which is how it is judged.
2. **An MCP server as a connector** (`mcp-apps-host.md` §3, §4): add by URL, sign
   in, the proxy that records each call. This is Connectors' work, and useful
   with no view at all. It wants the `mcp` SDK moved from 1.26 to 2.x, since
   1.x stops at revision 2025-11-25.
3. **The sandbox origin** (`mcp-apps-host.md` §5).
4. **The view form** (`mcp-apps-host.md` §6, §7), on the record and frame of
   step 1. *Done when* it passes the suite with no change to either.
5. An Application naming a view of its own.
6. Every tier; docs; the A2A announcement to every Agent.

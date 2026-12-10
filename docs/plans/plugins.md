# Plugins: one way to give an Agent something to use

> **Status:** in-progress — Connectors, Applications, remote MCP servers and skills become sources of one Plugin: one contract, one installation record, one path for every tool call, one permission rule and one way to show a result.

Asked for by Archer on 2026-12-09, with the same demand as
[`channels.md`](channels.md): **no plugin kind may be its own implementation.**
A Channel is how a person reaches an Agent; a Plugin is what the Agent can use.

## 1. What exists, and what is wrong with it

| | Built-in connector | Custom connector | EndlexAPI-style connector | Application |
|---|---|---|---|---|
| Tools come from | a Python MCP module per kind | one generic `request` | host actions | `octopus.json` + its backend |
| The Agent calls | its own MCP namespace | its own | a third | `octox apps call` |
| Given to an Agent | per installation | per installation | per installation | all of them, with the `apps` capability |
| "Ask me first" | a sentence in the prompt | nothing | enforced by the host | nothing |
| Shows | text | text | text | a card |
| Arguments checked | by the SDK | by the SDK | by the host | by the host |
| Turned on for an app | — | — | `app_connectors` | — |

Four answers to each question, and the next two kinds (a remote MCP server, a
skill) would each have added a fifth. One row is already a safety matter:
Gmail's `send_draft` *sends mail*, and all that stands before it is a line in
the prompt asking the model to check first. The host enforces a Confirm for
EndlexAPI's `switch`, with machinery the other kinds cannot reach.

Outside, the formats have settled, which is what makes this the moment:

- **MCP** for tools, with **MCP Apps** (`io.modelcontextprotocol/ui`, stable)
  for a tool's own interface. Claude hosts both; Google is adding the second.
- **Agent Skills** (`SKILL.md`) for instructions.
- **Agent Plugins 1.0** (August 2026; maintainers from Amazon, Cursor, Google
  DeepMind, Microsoft, OpenAI and Vercel) for shipping the two together: a
  folder with `plugin.json`, `skills/` and `mcp.json`. Anthropic is not among
  them and Claude Code keeps its own layout. The skills inside are the same.

So Octopus invents no format. It reads these.

## 2. What a Plugin is

**Something an account installs that gives its Agents abilities.** It
contributes any of three things:

- **Tools** the Agent calls.
- **Skills** the Agent reads when a task needs them.
- **Views**: what a result looks like to the person, a card or an MCP App.

It comes from one **source**:

| Source | Is | Contributes |
|---|---|---|
| `builtin` | GitHub, Gmail, EndlexAPI: Python in this repo | tools |
| `http` | today's custom connector: an OAuth API and `request` | one tool |
| `app` | an Octopus Application with a backend | tools, cards, later views |
| `remote` | somebody's MCP server, by URL | tools, views |
| `package` | an Agent Plugins folder, from a git URL or a zip | skills, and the `remote` servers it names |

An Application stays what it is: a thing with pages, a build session and a
place in the sidebar. Being a Plugin is a side of it, the side Agents use. An
app with no tools is not a Plugin.

## 3. The contract

`server/plugins/contract.py`:

```python
@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict
    effect: Literal["read", "write", "confirm"]      # §5
    confirm_text: ConfirmText | None = None
    view: str | None = None                          # a ui:// resource (§6)
    model_visible: bool = True

@dataclass(frozen=True)
class Contribution:
    tools: tuple[ToolSpec, ...] = ()
    skills: tuple[SkillRef, ...] = ()
    intro: str = ""                                  # one line for the prompt

@dataclass(frozen=True)
class ToolResult:
    text: str                                        # what the model reads
    structured: dict | None = None
    card: AppCard | None = None                      # Octopus draws it
    meta: dict | None = None                         # for the view, never the model
    is_error: bool = False

class PluginSource(Protocol):
    kind: SourceKind               # a value: display, sign_in, fields, traits
    async def describe(self, plugin, auth) -> Contribution: ...
    async def call(self, plugin, auth, tool, args, ctx) -> ToolResult: ...
    async def read_resource(self, plugin, auth, uri) -> Resource: ...
```

A source answers two questions, what do you offer and please run this. It
never sees a session, a CLI, a permission or a pixel. The same four rules as
Channels, each a test: a source imports only the contract and its client;
nothing outside a source compares a kind; every source passes one conformance
suite; the UI draws every plugin from data.

## 4. One path for a tool call

```
 CLI ──MCP──▶ /mcp/plugin            ┐
 CLI ──────▶ octox plugins call      ├─▶ ToolHost ─▶ source.call ─▶ ToolResult
 a Channel's client, an app's page ──┘      │
                  on? · arguments · effect · credentials · timeout · record
```

`ToolHost` is the only caller of `source.call`. In order it checks that the
plugin is on for this caller, validates the arguments against the schema,
applies the effect (§5), fetches or refreshes the credential, calls, caps and
records the result, and turns a dead credential into `needs_reconnect`. This is
`ConnectorActions.run` and `app_tools.call` made one; both go.

**The door is delivery, not implementation.** Every plugin can be reached
through both:

- **Native:** the CLI lists its tools at the start of a turn and calls them as
  its own, through one gateway. The config key and so each tool's name
  (`mcp__gmail_e255c1__search`) stay as they are.
- **On demand:** `octox plugins tools <name>` and `octox plugins call`. The
  schemas cost nothing until they are wanted. `octox apps tools` and `call`
  remain, as the same commands narrowed to apps.

The default is by source: `app` on demand, as decided on 2026-12-08, the
others native. A plugin with more than 20 tools goes on demand, whatever its
source, because its schemas would be in every turn. The person can switch it.

The gateway is one in-process MCP server that answers `tools/list` from
`describe` and `tools/call` from `ToolHost`, per installation, from the
bearer's scope. It replaces the four namespace modules under
`mcp_servers/connectors/`. The GitHub and Gmail tool bodies become `builtin`
sources and no longer call back into Octopus over HTTP for a token.

## 5. Permission

**Effect** is a property of the tool, and the host enforces it:

- `read`: runs.
- `write`: runs, and is recorded. Where the caller is a Channel it needs the
  connection's write grant.
- `confirm`: the host asks the person in the session, with words it composed
  from the arguments, and runs only on yes. One yes is one call.

Where it comes from: declared in code for `builtin`; a new `effect` field in
`octopus.json` for `app` (absent means `write`); for `remote`, `readOnlyHint`
gives `read`, `destructiveHint` gives `confirm`, and a tool that says nothing
is `write`. A server's hints are claims by a stranger, so the plugin's page
lists every tool with its effect and the person can change any of them.

On day one `gmail.send_draft` becomes `confirm`, in the host.

**Which Agents.** One table, `agent_plugins`, and one setting on the plugin:
on for *every Agent* or for *chosen ones*. Applications start as every Agent,
which is today's behaviour; the rest start as chosen. `app_connectors` (an
Application using a plugin) becomes the same table with an app as the user.

**Tools that change.** A `remote` server can alter a tool after it was
approved. `describe` is cached with a digest per tool; a tool whose
description, schema or hints changed is held back until the person has seen
the difference. Official registries verify a name, not what a server does.

## 6. What the person sees

One component, `PluginResult`, for every call:

- a **card** when the result has one: data in Octopus's vocabulary, Octopus
  draws it (`app-tools-and-cards.md`). Light, fixed height, always current;
- a **view** when the tool names one: the server's HTML in a sandboxed origin,
  as [`mcp-apps-host.md`](mcp-apps-host.md) §5–§7 designs it;
- else the call's ordinary row.

A card is an app's, a view is usually a remote server's, but neither belongs
to a source: an app can name a view in its manifest when a card is not
enough, with `ui://` resources from its own directory and the same sandbox.
One thing to know when choosing: a tool with a view loses MCP Tasks in
Claude's chats, so a slow tool should not have one.

**The Plugins page** takes the place of Connectors. It lists every plugin with
its source, its account, its tools and their effects, its Agents and its
health. *Add* offers three things: one of the built-ins, a URL, a package. The
Agent form has one Plugins list. The Applications page stays, for building and
opening apps; an app's plugin side links across.

## 7. Skills

A skill is a folder with a `SKILL.md`. The three CLIs load them differently:
Claude Code takes a directory per invocation (`--plugin-dir`), Codex documents
only fixed places and no flag, and agy's way is not established. Three ways in
would be three implementations, so Octopus uses none of them.

Installed skills live in the account's storage, written through the runtime,
and the turn's prompt carries each enabled skill's name, description and path,
as it carries the memory directory for Codex. The Agent reads `SKILL.md` when
a task calls for it, and its scripts and references from beside it. That is
the format's own progressive loading, done the same on every harness. A test
on each real CLI shows the Agent picking the right one of three.

A skill is instructions, and may carry scripts, from whoever wrote it. Adding
one shows its whole text first. Updates are never automatic: a package
remembers its source and revision, *Update* shows the difference.

## 8. Sources, where each needs a word

- **`remote`.** Streamable HTTP, and the sign-in of `mcp-apps-host.md` §3
  (discovery, then a client-id document or DCR, PKCE). The token never leaves
  Octopus; a CLI talks to the gateway. `stdio` servers are §11.
- **`package`.** Reads Agent Plugins 1.0 strictly: `plugin.json` at the root,
  `skills/*/SKILL.md`, `mcp.json`'s `streamable-http` entries. Each entry it
  cannot use is listed with the reason, as the standard asks. The format has
  no way to say "this needs a key" or to configure OAuth, so a server's
  sign-in is found by asking the server, exactly as for `remote`. A package
  is a bundle: its servers are `remote` plugins that came together.
- **`http`.** Unchanged for the person. `GET` is `read`, anything else `write`.
- **`app`.** Its manifest, backend and cards are untouched. `octopus.json`
  gains `effect`, and later `view`.

**Discovery** is a URL, plus a short list shipped with Octopus. The official
MCP Registry is in preview and says host applications should not read it
directly; a directory is §11.

## 9. Data and moving what is there

```
plugins          (id, user_id, source, key, label, config, audience, delivery, needs_reconnect, …)
plugin_secrets   (plugin_id, secret_encrypted)
plugin_tools     (plugin_id, name, spec, digest, effect, effect_override, held)
agent_plugins    (plugin_id, user_kind 'agent'|'app', user_id)
plugin_calls     (session_id, tool_use_id, plugin_id, tool, result, at)
```

- A connector installation becomes a plugin **with the same id and key**, so
  its tool names, its Agents and its stored sign-in all stay. Nobody signs in
  again.
- An Application with tools gets a plugin row under its own id.
- `/api/connectors` answers from the new tables until the new page ships, then
  goes. The old tables are kept, unread, for one release as the way back.
- The migration is rehearsed on a copy of production before it is released.

```
server/plugins/contract.py  host.py  gateway.py  skills.py  conformance.py
server/plugins/sources/     builtin/…  http.py  app.py  remote.py  package.py
```

`server/connectors/`, `connector_manager.py`, `connector_actions.py`,
`app_tools.py` and `mcp_servers/connectors/` are emptied into it and deleted.

## 10. Conformance

`server/plugins/conformance.py`, run against every source with a fake of what
is behind it:

1. `describe` gives valid specs, with names within the CLIs' 64 characters.
2. A call returns text, and the model never sees `meta`.
3. Bad arguments come back as words and never reach the source.
4. `read` runs, `confirm` waits, a no refuses, and one yes is one call.
5. A changed argument needs a new yes.
6. A plugin off for an Agent is not listed and cannot be called by name.
7. A dead sign-in marks the plugin and says so; a new one clears it.
8. A slow tool ends at its limit, in words.
9. An oversized result is capped, and says it was.
10. The same call through either door gives the same result and one record.
11. A tool that changed is held until seen.
12. No secret appears in a result, a log, a CLI's arguments or its environment.
13. One account's plugin does not exist for another.

A source without tools (`package`) runs 6, 12 and 13 and the skills cases.

The real tier calls one tool of each source on all three CLIs, through both
doors where that differs.

## 11. What this defers

- **`stdio` servers.** Many published servers are programs to run, not
  addresses. Running one is running a stranger's code in the tenant's runtime.
  `app_backends.py` already supervises processes there, so it fits, but it
  wants the runtime's isolation first.
- **A directory** to search, through a registry meant for hosts to read.
- **Publishing.** An Octopus Application or skill exported as an Agent Plugins
  folder. Easy once the format has been read in earnest.
- **Hooks**, which the standard's 1.1 draft adds. Octopus has no place for a
  stranger's code in a turn.
- **Claude Code's own plugin layout**, beyond the skills inside it.

## 12. Order of work

1. **The contract, `ToolHost`, the gateway and the conformance suite**, with
   the four connector sources moved onto them, then `app`. Nothing new for the
   person except the Confirm before mail is sent. The migration is here.
2. **The Plugins page** and the Agent form's one list; Connectors goes.
3. **`remote`**: move the `mcp` SDK from 1.26 to 2.x first, since current
   servers speak revision 2026-07-28 and 1.x stops at 2025-11-25. Then sign-in,
   held tools. *Done when* a real published server works on all three CLIs.
4. **Skills and `package`.**
5. **Views**: `mcp-apps-host.md` §5 onwards, on `ToolHost`'s record of calls.
6. Every tier; docs; the A2A announcement to every Agent.

Step 1 is the refactor, and it is most of the risk. It ships alone, so that if
something about Gmail or GitHub changes, there is one place to look.

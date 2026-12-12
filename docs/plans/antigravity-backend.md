# Antigravity as a third harness backend

> **Status:** shipped — Google's Antigravity CLI (`agy`) as a third harness backend beside Claude Code and Codex, driven over ACP, signed in with each person's own Google subscription.

> Octopus runs every turn through one harness contract
> ([`harness-layer.md`](harness-layer.md)): a `RuntimeProfile` value per backend
> and one engine. Claude Code and Codex are the two today. This plan adds the
> third, Antigravity, and keeps every fact about it inside `server/harness/`.
> Unlike the other two it is not driven by a one-shot `-p` process: it speaks
> the Agent Client Protocol (ACP), JSON-RPC over stdio, because only ACP gives
> Octopus steering, permissions, per-session MCP servers, a system-prompt
> append and resume. Every claim below about `agy` was observed on a real
> signed-in turn (agy 1.5.26 and 1.5.27, 2026-12-08/09), unless it says
> otherwise, and the real tier (`pytest -m real_agy`) re-proves them.

---

## 1. What is established

Six probes ran real turns on the user's own subscription through a stdlib
ACP client. The frames of five are the hermetic suite's fixtures
(`tests/_fixtures/agy/run*.jsonl`, local paths made neutral):

| Question | Answer |
|---|---|
| Sign-in | `agy acp --login` prints a Google OAuth URL (PKCE, redirect `https://antigravity.google/oauth-callback`) and reads the code — or the whole landing URL — from stdin, then prints `Logged in as <email>`. Any browser works; nothing listens on localhost. |
| Where the sign-in lives | `<gemini-dir>/antigravity-cli/antigravity-oauth-token`, mode 0600. `--gemini-dir <abs>` moves *all* of agy's state, and with no D-Bus the token is a file there. `HOME`, `~/.gemini` and `XDG_CONFIG_HOME` are untouched. One directory per credential is the whole isolation — Codex's `CODEX_HOME`, again. |
| Transport | `agy acp` (protocol 1) advertises `loadSession`, session `resume` / `load` / `list` / `close` / `fork`, `mcpCapabilities.http`, `promptCapabilities.image`, and `_meta.antigravity.systemPrompt.append`. |
| Models | `session/new` (and `session/fork`) return `models.availableModels`: Gemini 4 Neon / Carbon / Hydrogen at several efforts, three Orchestrators, and Claude Opus / Sonnet 5.5 — the list belongs to the subscription, so it is read, not hard-coded. `session/set_model {sessionId, modelId}` answers `{}` and emits `config_option_update`; the next turn runs on the new model. An unknown id answers `-32602 Unknown model ID: <id>`. |
| System prompt | `_meta.antigravity.systemPrompt.append` on `session/new` / `session/load` is obeyed, including after a load in a new process. |
| MCP | An `http` server's `headers` reach it verbatim (`Authorization: Bearer …` and a custom header). Its client opens with `server/discover` (protocol 2026-07-28) and falls back to `initialize` (2025-11-25). |
| Events | `session/update` kinds: `agent_message_chunk`, `agent_thought_chunk`, `tool_call`, `tool_call_update` (`pending` → `in_progress` → `completed`, carrying `name`, `args`, `rawInput`, and on completion `rawOutput` + `content`), `usage_update` (`used` / `size` = 1,048,576), `session_info_update` (`title`), `available_commands_update`, and on load `user_message_chunk`. `session/prompt` answers `{stopReason, usage}` with input, output, cached-read, thought and total tokens. |
| Shell | Tool `run_command` (`kind: execute`, title = the command), the command in `args.CommandLine`. Its output is `rawOutput.output`, prefixed `Command exited with code N.\n\nCommand output:\n`, with CRLF line ends; `rawOutput.exit_code` carries N. A failing command is still `status: completed` — failure is the exit code, not the status. |
| File tools | `write_file` (`args.Path`, `Content`, `Overwrite`) and `edit_file` (`args.Path`, `Target`, `Replacement`), both `kind: edit` with `locations[].path` (absolute). Their completion carries a `diff` content block (`path`, `newText`, and `oldText` for an edit). Each asks permission first. |
| Read | `read_file` (`args.Path`, `kind: read`); output `Showing lines a-b of n` then numbered lines. Before an MCP call agy reads the tool's schema from `<gemini-dir>/antigravity-cli/mcp/<server>/<tool>.json` the same way. |
| MCP calls | `call_mcp_tool` with `args.ServerName`, `ToolName`, `Arguments`; title `MCP Tool <tool>`; result text in `content`. The server sees `server/discover`, then `initialize` (2025-11-25), `notifications/initialized`, `tools/list` at `session/new`, and `tools/call` carrying `_meta` with agy's conversation id. |
| Failures | A tool that fails ends `status: failed` with the message as text content: an edit whose `Target` is absent, a call whose permission was denied (`user denied permission for write_file(...)`, and the model is told not to work around it), a command killed by a cancel (`exit_code: -1`). |
| Fork | `session/fork {sessionId, cwd, mcpServers}` answers a new `sessionId` in the same process; the fork knows the parent's history. |
| Sub-agents | `/teamwork` runs `invoke_subagent` (`args.TypeName`, `Role`, `Prompt`, `kind: other`). The sub-agent's own steps are **not** streamed: the client sees the call start and complete, nothing under a second session id. `/teamwork` then interviewed the person through `ask_question` (several questions in one call, `is_multi_select`, options). |
| Not signed in | `initialize` still succeeds and lists `authMethods` (`oauth-personal`, `oauth-business`, `gemini-api-key`, `agent-platform`); `session/new` answers `-32000 Authentication required`. |
| Quota | Not provoked. The binary's own messages are `You have exhausted your quota on this model.` and the `RESOURCE_EXHAUSTED` / 429 family. |
| Web search | Tool `search_web` (`kind: search`, title `"<query>" on Web`). |
| Permissions | Without `--dangerously-skip-permissions`, a tool call that needs one arrives as a `session/request_permission` request carrying the whole tool call and two options, `allow` (`allow_once`) and `deny` (`reject_once`). |
| Its own question tool | `ask_question` never reaches the client. The call stays `pending`, the turn ends `end_turn`, and the **next** `session/prompt` is taken as the answer. |
| Steering | A `session/prompt` sent during a turn joins it: the first call returns `end_turn` at once, and the model sees the new text — it finished what it was doing, then answered it. |
| Interrupt | `session/cancel` ends the turn with `stopReason: cancelled`, killing a running command; the session takes the next prompt normally. |
| Stale session | `session/load` of an id agy does not have answers `-32002 Session not found: <id>` (probe 6). |
| Exit | agy exits on stdin EOF, in 0.06 s; nothing needs a signal in the normal case. |
| Read permission | `read_file` asks no permission; `write_file`, `edit_file`, `run_command` and `call_mcp_tool` do. |
| Sub-agent result | `invoke_subagent`'s completion carries no content: what the sub-agent returned goes to the model, and reaches the person in its answer. |
| Print mode | `agy -p <prompt> --output-format json` prints `{"conversation_id", "status": "SUCCESS", "response", …}`. It has no `--gemini-dir`: it reads `$HOME/.gemini`, so a credential is a *home* holding `.gemini/`, given to print mode as `HOME` and to ACP as `--gemini-dir <home>/.gemini`. Signed out, it waits 60 s and answers `status: ERROR` with exit 0. |
| Self-update | agy updates itself by **rewriting its own executable** (a print-mode run replaced 1.5.26 with 1.5.27 between two probes). Only `AGY_CLI_DISABLE_AUTO_UPDATE=true` — exactly lowercase `true`; `1`, `TRUE`, `yes` are ignored — switches it off. The current build is named by Google's manifest (`…/manifests/linux_amd64.json`: `version`, `url`, `sha512`). |
| Resume | `session/load` in a new process replays the whole history as updates (messages and every tool call) **before** it answers, then continues; the session remembered a word told to it in the first process. An invalid or expired token answers `session/new` with the same `-32000 Authentication required` as none at all, and agy leaves the token file as it was. |
| Its own commands | `available_commands_update` lists `/goal`, `/schedule`, `/teamwork`, `/browser`, `/plan`, `/compact` and more. |

Terms (Google's FAQ): wrapping the unmodified CLI headless or over ACP is
permitted; pooling one entitlement across users is not. Octopus credentials
are per account already, so every account signs in with its own Google login
and nothing here shares one.

## 2. The transport: ACP in the engine

`HarnessRun` today knows two stdin modes
([`inline-steering.md`](inline-steering.md) §6): the prompt in argv with stdin
closed (Codex), or JSON lines on an open stdin (Claude). ACP is a third:
**`StdinMode.ACP`**, a request/response conversation on stdin and stdout in
both directions.

- **`server/harness/acp.py`** — the protocol and nothing about any one agent:
  `AcpConnection` (JSON-RPC framing, our numeric request ids, the agent's own
  string ids answered verbatim, every waiting request failed with
  `CONNECTION_CLOSED` when stdout closes), `ToolPolicy` and
  `permission_answer` (§4), and three synthetic notifications the engine hands
  the parser — `octopus/session_opened`, `octopus/turn_end`,
  `octopus/turn_failed` — named outside ACP's namespace so nothing an agent
  sends can be taken for them. Octopus offers the agent no files and no
  terminal (`clientCapabilities.fs`/`terminal` false), so the only agent
  request it answers is permission; anything else is `-32601`, never left
  hanging. A second ACP agent reuses it unchanged.
- **The turn**: spawn `agy acp --process-per-session --disable-telemetry
  --gemini-dir <home>/.gemini` through `get_runtime().exec` with
  `AGY_CLI_DISABLE_AUTO_UPDATE=true`, `initialize`, then `session/load` (when
  the Octopus session has a resume id) or `session/new`, then
  `session/set_model` if the model asked for is not the one the session has,
  then `session/prompt`. `session/load`'s replay of history arrives before
  its answer and is dropped: the transcript already has it.
  The ACP `sessionId` is the resume id Octopus stores, as Claude's session id
  and Codex's thread id are. The turn ends when `session/prompt` answers.
- **The process is held** between turns of the same session, as Claude's is,
  keyed by the same signature (`run.py`): a reused process skips `initialize`
  and the load. A changed signature — credential, connectors, system prompt,
  model — spawns afresh and loads.
- **Steering** is a second `session/prompt` on the held process (§1); its
  answer is not the turn's end — the first call's is not either. The turn ends
  when the *last* outstanding `session/prompt` answers.
  Two edges, both found by the real tier on 2026-12-12 and each now a hermetic
  test against the fake agy:
  - agy **refuses** a prompt that arrives while the running one waits on an
    answer of the client's — "the running prompt is waiting for a permission or
    question answer; answer it or send session/cancel, then send this prompt
    again" (-32603). A steer landing while Octopus answers a permission got it
    (1 run in 20) and was lost. It now stays counted, waits until every request
    of agy's is answered, and is sent again (`AcpBinding.busy_refusal` says
    which refusal is this one; up to 50 tries, 0.1 s apart).
  - A steer arriving after the last answer but before the turn's end was
    handled went to agy as a turn nobody read. The turn is settled the moment
    its last answer is in, and a steer after that is refused, so the session
    runs it as the next turn.
- **Interrupt** is `session/cancel`, given 3 s to settle the turn as
  `cancelled` — agy then records the cancel in its own history, so the next
  `session/load` resumes a conversation that says so — and then the process
  is stopped as every backend's is.
- **A failed open** (not signed in, a stale id, an unknown model) ends the
  turn with the agent's own error and releases any steer waiting on it; a
  process that exits mid-turn ends it with `the agent exited: <its last
  stderr>`.
- **`acp_exchange`** is a short conversation outside any turn — what a native
  fork is — that refuses every permission and stops the process afterwards,
  whatever happened.

## 3. The `antigravity` profile

One `RuntimeProfile` value in `server/harness/antigravity.py`, registered
beside the other two; nothing outside `server/harness/` names it.

- **Assembly.** `TurnContext.system_prompt` (persona, `octox` guide,
  connectors blurb, memory blurb, fork note — `assembly.compose_system_prompt`
  unchanged) goes in `_meta.antigravity.systemPrompt.append`.
  `injects_memory_prompt = True`: agy has no memory path override, so it gets
  the memory blurb Codex gets.
- **Connectors** are `http` MCP servers with an `Authorization` header — the
  per-session bearer goes in the header, not the URL, since agy passes headers
  (§1). (Until 2026-12-11: the SDK answers it itself since 2.x.) The MCP SDK predates `server/discover` and, to it, any request before
  `initialize` lacks a session: it answered 400 "Missing session ID".
  `server/mcp_http.py` answers a sessionless `server/discover` itself, as
  JSON-RPC says an unknown method is (`-32601`, status 200), and hands every
  other request on with its body replayed; `test_mcp_http.py` pins both.
- **Events → `HarnessEvent`.** `agent_message_chunk` → a `text_delta` each,
  settled into one `text` when anything else happens (Claude's shape);
  `agent_thought_chunk` → `thinking`; the first sight of a tool call → one
  `tool_use` (id = `toolCallId`), its `completed` / `failed` → one
  `tool_result` (a command's output; a file tool's diff, as a unified diff;
  otherwise the text content). agy's tools take Octopus's names — `Bash`,
  `Write`, `Edit`, `Read`, `WebSearch`, `mcp__<server>__<tool>`, `Task` — so
  the transcript, the Ledger and the `octox` cards learn no third vocabulary.
  The prompt's answer is the `result` (its `usage` on `raw`); a `stopReason`
  other than `end_turn` / `cancelled` is an error result saying why.
  `usage_update`, `session_info_update`, `available_commands_update`,
  `config_option_update`, `plan` and load's `user_message_chunk` are agy's
  own UI state, and Octopus titles its sessions itself, so they are dropped.
- **`shell_command`** recognises `run_command` and returns `args.CommandLine`,
  so `octox` cards work. The tool result a card reads is normalised by the
  profile: the `Command exited with code N … Command output:` header stripped
  and CRLF made LF — `octo_call` and the web half read what they read today.
- **`written_paths`** from `write_file` / `edit_file`'s `args.Path`, absolute
  as the Ledger wants (live and from stored rows).
- **Models** come from `session/new`; `RuntimeProfile.models` is the shortlist
  for `/model`. The model is set with `session/set_model` after `session/new`
  or `session/load` whenever the session's model differs from the one asked
  for; an unknown id is a turn error naming the id.
- **Errors.** A JSON-RPC error on `session/new` / `session/load` /
  `session/set_model` / `session/prompt` is the turn's error, in agy's words,
  and that is what the patterns read: auth — `Authentication required`,
  `authentication expired`, `please sign in again`; stale — `Session not
  found`; permanent — `Unknown model ID`; transient — the provider's and the
  network's own failures (overloaded, unavailable, deadline, 5xx, connection
  reset/refused). Quota is deliberately none of them: it is the person's
  limit, never retried, and reaches them as agy said it.
- **Sub-agents.** `invoke_subagent` maps onto `SubagentUpdate`
  (`native-subagents.md`), keyed on the tool call id, description from `Role`
  and `Prompt`; started and finished, with no inner steps because agy streams
  none.
- **Fork.** `/fork` is agy's own `session/fork`, in an `acp_exchange` that
  loads the parent first (a fork is of a session the process has open); agy
  names the new session, so there is nothing under the caller's hint for a
  failed saga to sweep (`fork_cleanup = None`). A parent agy no longer has, or
  one that never ran, falls back to replay. `/rewind` is replay
  (HISTORY_REPLAY), as on Codex: agy can fork a conversation but not cut it at
  an earlier message.
- **One-shot** (`/schedule` parsing): print mode, the credential's home as
  `HOME`, the answer the `response` of a `SUCCESS`.
- **`cli_env`** — `AGY_CLI_DISABLE_AUTO_UPDATE=true` — is on every agy spawn:
  turns, one-shots, forks, sign-in, and the health check's `--version`.

## 4. Permissions and tool policy

Octopus agents run without per-tool prompts today: Claude with
`--dangerously-skip-permissions` and `--disallowedTools`, Codex with its own
equivalent. agy gets the same *outcome* by answering the requests instead of
skipping them: `session/request_permission` is answered `allow` unless the
tool is in the agent's `tool_deny` (or outside a non-empty `tool_allow`), then
`deny`. That is the same policy, and it holds even for a tool agy adds later,
because the answer is computed per call rather than baked into flags.

The policy reads Octopus's names (`Bash`, `Edit`, `mcp__github__get_issue`),
so one agent means one thing on every CLI; an entry may name a namespace
(`mcp__github`), a command prefix (`Bash(git push:*)`) or an exact argument
(`Edit(/etc/hosts)`). Only `allow_once` / `reject_once` are ever chosen — an
"always" would take later calls out of the policy's hands — and a request
offering neither is answered `cancelled`, which no agent takes as consent.

## 5. Questions, and agy's own features

- **Asking the person** is `octox ask`, as on the other CLIs; the guide
  already says so. agy's own `ask_question` cannot be switched off, and it ends
  the turn with the call pending (§1). The profile maps that to Octopus's
  question: the form shows `args.questions`, and the person's choice is sent
  as the next `session/prompt` — exactly the answer-as-turn path `octox ask`
  uses, so nothing new is built for it.
- **`/goal`, `/schedule`, `/teamwork` and the rest** run only when a prompt
  starts with them. A message Octopus sends starts with whatever the person
  typed, and Octopus's own slash commands are handled before a turn starts,
  so only a command Octopus does not know reaches agy. Its `/schedule` is
  session-local and dies with the process; the guide's schedule section is
  what an agent is told to use.

## 6. Credentials and sign-in

- **`credential_style = "home_dir"`**: a credential is a home directory,
  `<paths(owner).antigravity_home>/<credential id>/`, holding agy's `.gemini/`
  — created and removed through the runtime's file ops, moved to its owner at
  bootstrap and provisioned with the account, like a Codex home
  (`UserPaths.antigravity_home`, setting `antigravity_home_dir`). Where a
  directory credential lives and which file marks a finished sign-in are the
  profile's (`credential_home`, `credential_marker`), so the resolver names no
  backend; and it refuses a credential of another backend's, which handed to
  agy would be at best useless and at worst a secret sent where it was never
  meant to go.
- **`LoginDriver`, `LoginMethod.oauth_redirect`**, process-backed:
  `start` runs `agy acp --login --gemini-dir <new dir>` through
  `get_runtime().exec`, reads the URL from its output and returns it;
  `submit_code` writes the pasted code (or landing URL) to its stdin and waits
  for agy to exit; it succeeded when it exited 0 *and* the token file is
  there. The person names the credential, as for Claude. `cancel` stops the
  process and removes the directory; an abandoned login is collected after
  20 minutes; `cleanup_credential` removes it on delete. Re-auth runs the
  same login into the existing directory, which a failed or cancelled renewal
  leaves as it was. An error carries agy's last words, never its link (the
  link carries the PKCE challenge).
- **The routes.** `oauth/start`, `complete` and `cancel` serve every
  redirect sign-in: `complete` and `cancel` find the driver that holds the
  login id (only for the account that started it), and `complete` keeps the
  result in the shape the backend keeps one — an encrypted secret, or a row
  naming the directory. `start` takes `reauth_credential_id`, since a
  directory sign-in is redone *in* the credential's home and must know it
  before it starts; it must be this account's credential of this backend.
  `BackendKind` gains `antigravity`.
- **The interface names no backend.** `GET /api/backends` says, per
  registered backend, its name (`display`) and how it signs in (`login`:
  `method`, whose account, and whether it `keeps` a secret or a directory).
  The Harness page's chooser, its sign-in steps and wording, the agent form's
  picker and the CLI status all read that (`web/src/lib/backends.ts`), so a
  fourth backend needs no frontend change.
- **The binary** is installed in the Docker image from Google's release
  tarball at a pinned build (`AGY_VERSION`, `AGY_BUILD`, `AGY_SHA512` from the
  manifest), checked against the sha512, linked as `/usr/local/bin/agy`, and
  made read-only, so a self-update that got past
  `AGY_CLI_DISABLE_AUTO_UPDATE` (set in the image too) still cannot rewrite
  it. `health.py` checks it against the manifest's version
  (`release_manifest`), as it checks the npm CLIs against npm.

## 7. Order of work

Every step is done, and live in production since 2026-12-09 (`5895a19`).

1. **Capture what is not yet seen** — done (probe 3, §1): file tools, a
   failing command, `set_model`, fork, `/teamwork`, not signed in, an expired
   token. A quota error cannot be provoked on demand; its patterns come from
   the binary's own messages.
2. **`acp.py` and `StdinMode.ACP`** in the engine, with the held process,
   steering, interrupt and the request dispatcher; hermetic tests against a
   scripted ACP peer built from the recorded frames.
3. **The `antigravity` profile**: assembly, event mapping, `shell_command`
   and result normalisation, `written_paths`, models, errors, fork, the
   `ask_question` mapping, the permission policy.
4. **Credentials and sign-in**: the login driver, per-credential directories,
   the image install, the Harness page.
5. **Every tier**: hermetic (the scripted peer, the conformance of the event
   mapping, `octox` cards from `run_command`, policy answers), a `real_agy`
   marker with real-CLI cases beside `real_claude` / `real_codex` (a turn,
   resume, steering, `octox` from the shell, a connector call, sign-in state),
   and `@llm` e2e for a chat turn and the sign-in form. The real tier signs in
   with the sandbox credential through a `with-agy-home` wrapper, as
   `with-codex-home` does for Codex.

## 8. Tests

Hermetic first. `test_harness_antigravity.py` runs the mapping over the
recorded frames, and the engine against `_fixtures/fake_agy.py` — a scripted
agent end of ACP the profile's binary is pointed at — through every path,
including the ones a real turn rarely shows: a permission denied by policy, an
agent request that is not permission, a steer, a stale load, an unknown model,
not signed in, a cancel, the agent dying mid-turn, a question, a fork and a
wedged fork. `test_antigravity_login.py` runs sign-in against
`_fixtures/fake_agy_login.py`, routes included. conftest refuses a hermetic
test that starts anything named `agy` or `antigravity`.

The real tier (`-m real_agy`, `tests/test_backend_antigravity_real.py` plus an
Antigravity case in the `octox`, Ledger and connector suites) runs signed in
through a credential home named by `AGY_TEST_HOME`; the sandbox's
`with-agy-home` copies the sandbox sign-in's state into one and writes a
refreshed token back.

## 9. Security

- The token never leaves its directory: no route returns it, and the login
  driver reads only the URL and the `Logged in as` line from the process.
- The per-session connector bearer travels in a header to `127.0.0.1`, as
  Claude's does.
- A permission request agy sends for a tool the agent's policy denies is
  denied, whatever agy's own defaults say.

## 10. What this defers

- **Remote agents** (`--remote-agent`, Google-hosted execution). They run
  outside the tenant's runtime, which every Octopus turn is defined by
  ([`runtime-providers.md`](runtime-providers.md)); using them is a separate
  decision about where work may run.
- **API-key and Application Default Credentials sign-in.** The subscription
  login is the one asked for; a key is a second credential style, added when
  someone needs it.

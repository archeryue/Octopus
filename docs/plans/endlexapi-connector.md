# EndlexAPI as a connector — releases from inside Octopus

> **Status:** shipped — EndlexAPI as a connector: typed credentials, host-executed actions, a host-worded confirmation for switch and rollback, and applications using it.

Shipped 2026-12-05. Decisions in §11 are the user's; §12 records what the
implementation settled that this plan did not.

EndlexAPI is the deploy and rollback console for the Endlex sites (`octopus`,
`octopus-staging`, `endlexwdb`, …) on this workstation. Its API has exactly six
operations: `GET /apps`, `GET /apps/{name}/versions`,
`POST /apps/{name}/deploy|switch|rollback` and `GET /apps/{name}/logs`. Its own
repo holds the design (`EndlexAPI/docs/design.md`) and the runbook.

Today that API is reachable only from a browser behind Cloudflare Access, or from a
host shell with `cloudflared access curl`. This plan makes it a connector, so that:

1. **an agent** can list sites, deploy a branch, read a run's log and, after the user
   confirms, switch or roll back;
2. **an application** the user builds in Octopus (a "Endlex services" dashboard, say)
   can do the same through the connector, without holding a credential of its own.

The deploy pipeline's plan (`deploy-pipeline.md` §9–§10) deferred agent-triggered
deploys until the user decided two things: where they enter, and who confirms. §11
records those answers.

## 1. What is missing today

- **Every connector is OAuth.** `POST /api/connectors/oauth/start` is the only way to
  install one (`routers/connectors.py`), and every tool sends
  `Authorization: Bearer <access_token>`. EndlexAPI has no OAuth server. A Cloudflare
  Access *service token* is what a machine presents instead: two headers,
  `CF-Access-Client-Id` and `CF-Access-Client-Secret`, which Cloudflare's edge
  exchanges for the same `Cf-Access-Jwt-Assertion` EndlexAPI already verifies.
  The column `connector_installations.auth_type` already allows `'api_key'`
  (`db/schema.py`). Nothing writes it.
- **Nothing asks before a dangerous call.** Agents run with permissions skipped, and
  `mcp__ask__user` is something the *model* decides to call. Its answer reaches the
  tool as formatted text. An auto-answer (nobody replied within the timeout) reads
  "proceed autonomously", which is the opposite of what a confirmation should mean.
- **Applications cannot use connectors.** An app backend gets `OCTOPUS_APP_TOKEN`,
  which opens only `/apps/<id>/…`. No link exists between apps and connector
  installations.
- **Octopus releasing itself.** A switch drains Octopus first, which means waiting
  until no turn is in flight (`/api/admin/activity`). The turn that asked for the
  switch is one of those turns.

## 2. The shape

```
agent turn ──mcp__endlexapi_<id6>__switch──▶ /mcp/actions ──▶ host: POST /api/connectors/{iid}/actions/switch
                                                                  │  policy: confirm? (§5)
app page / app backend ──/apps/{app}/connectors/{iid}/actions/…──▶┘
                                                                  ▼
                                    ConnectorBase.actions["switch"](credentials, args)
                                                                  ▼
                       https://api.endlex.ai/apps/octopus/switch  (CF-Access-Client-Id/Secret)
```

The new idea is the **host-executed action**. A connector kind may declare
`actions`: named operations with a JSON input schema, a `confirm` flag and an async
handler. The handler runs *in the host*, with the installation's decrypted
credentials. The handler is written once, and both callers reach it:

- agents, through one generic MCP namespace, `actions` (§4);
- applications, through the app's own surface (§6).

The confirmation policy (§5) and the ownership check therefore live in one place,
the host route, where neither a model nor an app's code can step around them.
GitHub, Gmail and custom connectors keep their MCP modules and their OAuth. Nothing
about them changes.

## 3. Credentials that are not OAuth

A kind declares how it authenticates:

```python
class EndlexAPIConnector(ConnectorBase):
    kind = "endlexapi"
    auth = "fields"
    credential_fields = (
        Field("base_url", "Console URL", secret=False, default="https://api.endlex.ai"),
        Field("client_id", "Access service token: Client ID", secret=False),
        Field("client_secret", "Access service token: Client Secret", secret=True),
    )
```

- `POST /api/connectors/install {kind, label?, fields}`. It is authenticated and
  scoped like every other installation route, and it is refused for an OAuth kind.
  It validates the fields (required, a URL is `https://` or a loopback `http://`),
  then calls the kind's `verify_credentials(fields)`. For EndlexAPI that is
  `GET {base}/apps`. A 403 means the service token is not admitted by the Access
  policy, and the message says so. If the check passes, the fields are stored as one
  JSON blob, encrypted with the **owner's data key**, exactly where an OAuth token
  set goes (`connector_installation_secrets`), with `auth_type='api_key'` (the
  value the column already allowed).
  `external_account_id` is `<host>/<client_id>`, so installing the same token again
  updates the existing installation rather than adding a second one.
- `PUT /api/connectors/{iid}/fields` replaces the stored fields after the same
  verification. It is how a rotated service token goes in.
- The catalog entry gains `auth` and `credential_fields` (name, label, secret,
  default). A secret's value never comes back. The UI's "Connect" opens a form
  instead of a popup for a `fields` kind.
- `available` is always true for a `fields` kind: there is no install-wide OAuth
  client to configure.
- `/token` is unchanged and refuses `fields` installations. Fields are never handed to
  a tool or an app; only an action handler sees them, in the host.

## 4. Actions for agents: the `actions` namespace

One in-process FastMCP mount, `/mcp/actions`, serves every kind that declares
actions. It does what `mcp_servers/apps.py` does: `list_tools` is built per call
from the installation in the call's verified scope, and `call_tool` POSTs to the
host route with the scope bearer.

- The tool names stay `mcp__<kind>_<id6>__<action>`. The config key is
  `connector.mcp_key(inst)` as before, and only the URL changes.
  `assembly._connector_namespace` sends a kind that has actions to `actions`, which
  replaces the `("github", "gmail")` literal with a property of the kind.
- `tools` (the verb tuple the blurb and the 60-character test read) is derived from
  `actions`.
- Every result is text and capped as connector results are (`_shared.truncate`).

EndlexAPI's actions:

| action | EndlexAPI call | confirm |
|---|---|---|
| `list_apps` | `GET /apps` | no |
| `versions(app)` | `GET /apps/{app}/versions` | no |
| `logs(app, source?, tail?)` | `GET /apps/{app}/logs` | no |
| `deploy(app, git_ref?)` | `POST /apps/{app}/deploy` | no: it builds and runs preflight on a snapshot, and no traffic moves |
| `switch(app)` | `POST /apps/{app}/switch` | **yes** |
| `rollback(app, to?, restore_db?)` | `POST /apps/{app}/rollback` | **yes**, and the question names the snapshot when `restore_db` is set |

The blurb tells the model three things:

- a POST answers with a `run_id` at once;
- `logs(app, source="run")` is how to follow a run;
- a deploy is only a build, and it is followed by a switch.

## 5. Confirmation

An action marked `confirm` runs only on an explicit "yes" from a person, given for
*that* call. The host asks; the model does not.

1. The MCP tool `POST`s `…/actions/{name}/confirmations {args}`. The host renders
   the question itself from the action and its arguments, for example
   "Switch **octopus** to the verified candidate on api.endlex.ai?". The options are
   **Confirm** / **Cancel**. The host creates it through `create_pending_question`
   in the scope's session, so it looks like any other question, and records a
   confirmation `{question_id, session_id, installation_id, action, args_digest,
   used: false}`. Confirmations are held in memory, so a restart voids pending ones,
   which is correct.
2. The tool long-polls the existing answer route, as `ask.py` does. Only `408`
   ("no answer yet") is polled again. The question can also end without an answer,
   and each way says so at once rather than at the end of the poll: `410` when it is
   **withdrawn** (the turn that asked ended, an interrupt, the session closed — the
   detail says which), `404` for a question this process never had, and `503` while
   the server is stopping. The tool then reports that nothing was done.

   A confirmation is withdrawn when the turn that asked for it ends. A CLI can give
   up on a tool call while the host still waits (Claude Code's MCP timeout is 300 s),
   and on 2026-12-08 two such `switch` calls kept polling for up to 35 minutes with
   their forms live: pressing either would have run a switch the model had already
   been told failed. Withdrawn, the form leaves the page (`question_withdrawn`, kept
   in the transcript with its reason), a late answer finds no question, and step 3
   has no confirmation to accept.
3. The tool calls `POST …/actions/{name} {args, confirmation: question_id}`. The host
   runs the action only if the question was answered **by a person** (not the
   auto-answer), the person **selected** "Confirm" (free text, even "Confirm", does
   not count), the session, installation, action and argument digest all match, and
   the confirmation has not been used. Anything else answers 403, and the tool reports
   "not confirmed; nothing was done".

To make step 3 decidable, `_deliver_question_answer` records the structured answer
(`selected` labels per question, and `auto`) beside the text. Until now only the
text existed.

A scheduled run has nobody to answer. Its question times out, the auto-answer is
not a yes, and nothing is switched. That is the intended behaviour.

**Self-release.** When a confirmed `switch` or `rollback` starts, the action's
answer says that if the app is the Octopus this agent runs in, the switch waits for
this turn to end and Octopus then restarts: finish the turn now and do not follow the
run in it. EndlexAPI's POST is asynchronous and its drain waits up to its own
timeout, so a turn that ends promptly lets the switch proceed. A turn that keeps
polling holds the drain until EndlexAPI abandons the switch, with nothing changed
(EndlexAPI `drain.go`).

## 6. Actions for applications

Mirrors per-agent enablement: an app may use an installation only after its owner
enables it for that app.

- Table `app_connectors(app_id, installation_id)`, plus
  `GET/PUT /api/applications/{id}/connectors`, plus a "Connectors" section in the
  app's settings with the same picker an agent's form has. An installation the app's
  owner does not own cannot be enabled.
- The app reaches its connectors under its own path, so no base URL or CORS is
  needed:
  - `GET /apps/{app}/connectors` lists the enabled installations: id, kind, label,
    and the actions with their schemas and `confirm` flags.
  - `POST /apps/{app}/connectors/{iid}/actions/{name} {args}` runs one.
- Who may run a `confirm` action:
  - **The app's page** (the owner's cookie) may. Applications run as their owner
    (`apps-in-the-conversation.md` §8), and the page is where the person is. It is
    the app's job to put a button and a "are you sure" in front of it, as the
    EndlexAPI console does.
  - **The app's backend** (`OCTOPUS_APP_TOKEN`) may not: 403, "this action needs the
    owner; run it from the app's page". A backend is also what an agent reaches
    through the app's tools (`app-tools-and-cards.md`). Without this rule an agent
    could switch a site without a question by calling an app tool that does it.
- The build brief for applications gains a short paragraph on connector actions,
  so the user's agent knows how to use them when building the services app.

## 7. EndlexAPI side

- Access: a service token named for Octopus, and a **Service Auth** policy on the
  "EndlexAPI" application that admits exactly that token. The user creates both in
  the Zero Trust dashboard. The steps go into EndlexAPI's `docs/operations.md`.
- No change to the verifier: a service-token JWT has the same issuer and audience,
  with `common_name` (the client id) instead of `email`.
- Each run log's first line records who asked: the email, or `service token <client
  id>`. With two ways in, "who switched octopus" should be answerable from the log.
- The API stays the six operations.

## 8. Failure modes

- **A token is revoked or the policy is removed.** EndlexAPI, or Access in front of
  it, answers 403, and the action says the service token is no longer admitted. The
  installation is marked `needs_reconnect`, and the UI offers to replace the fields.
- **EndlexAPI is down.** The action reports a 502/connect error. Octopus is
  unaffected, because the console is independent of it.
- **Octopus is down.** Nothing here can help, by design. The console at
  api.endlex.ai keeps working and remains the way to roll Octopus back
  (EndlexAPI `design.md` requirement 1).
- **A run is already going.** EndlexAPI answers 409 with the busy app, and that text
  reaches the model or the app unchanged.

## 9. Tests

- **Backend:**
  - the `fields` install, verify and update routes, and their scoping;
  - the catalog shape;
  - `/token` refusing a fields installation;
  - action routing in `assembly`;
  - the `actions` MCP mount's `list_tools` and `call_tool` against a fake kind;
  - every confirmation path: confirmed, cancelled, free text, auto-answer, wrong
    session, changed args, reuse, restart;
  - app enablement and its scoping;
  - page vs backend on a confirm action;
  - EndlexAPI's handlers against a local fake EndlexAPI (an `httpx` mock transport),
    including 403, 409 and connect errors.
- **Frontend:** the fields form (secret inputs, defaults, error display), the app
  settings' connector picker.
- **E2E:**
  - install a fields connector against a fake EndlexAPI the test starts;
  - enable it on an agent;
  - a real turn that deploys, then asks to switch and is confirmed in the UI.
- **EndlexAPI:** the actor line, for an email identity and a service-token identity.

## 10. What this defers

- **Porting GitHub, Gmail and custom kinds to actions**, which would let apps use
  them too. It waits for a second app that needs one: their MCP modules work, and the
  port is mechanical once there is a reason.
- **Per-action enablement** (say, an agent that may deploy but never switch). An
  agent either has the connector or does not, and switch and rollback ask every time.
  This waits until a second set of actions makes the distinction matter.

## 11. Decisions (user, 2026-12-05)

- Switch and rollback from an agent **require a person's confirmation**. Reads and
  deploy do not.
- Octopus authenticates with a **Cloudflare Access service token**. EndlexAPI stays
  loopback-only behind Access.
- **Applications use the connector itself** (§6), not a credential of their own.

## 12. Settled in the implementation

- **`auth_type` is `api_key`**, the value the column and `AuthType` already
  had, rather than a new `fields`. `auth = "fields"` is the kind's attribute
  (how the UI collects it); `api_key` is what the row records.
- **Who answered is recorded, not inferred.** `answer_question` takes
  `by_person`. Only the two routes a person's bearer reaches set it: REST, when
  the bearer is not an MCP scope, and the socket, which only a person's bearer
  opens. A parent agent answering its delegate's question
  (`delegations.answer`) and an agent posting to the answer route with its own
  scope bearer do not count as a confirmation.
- **An agent's bearer opens only its own installation.** The action, listing
  and confirmation routes refuse a scope minted for another installation, so an
  agent cannot use an installation id it learned elsewhere. On `/apps/<id>/
  connectors/…` an MCP scope bearer is refused outright: it would otherwise be
  read as the owner's page and skip the confirmation. Granting an app a
  connector (`PUT /api/applications/{id}/connectors`) and installing or
  reading credentials are the person's, never an agent's.
- **A refused confirmation is spent.** A Cancel, a free-text answer or the
  auto-answer uses the confirmation up, so it cannot be retried into a yes. A
  call whose arguments, action or session do not match is refused *without*
  spending it.
- **A passive copy runs no action** (`settings.passive`, the bak.endlex.ai
  mirror): its data is real, and so would the console it calls be.
- **Kinds named `install` and `actions` are reserved** for custom connectors,
  beside `oauth`, `catalog` and `custom`.
- **`OCTOPUS_CONNECTORS_API`** joins the backend's environment
  (`application-backends.md` §4), next to `OCTOPUS_AGENT_API`.
- The app picker is a header popover (the plug button) beside the backend
  panel, and lists only installations whose kind has actions.

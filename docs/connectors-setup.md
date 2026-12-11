# Connectors — setup

Connectors let an agent call third-party accounts (GitHub, Gmail, EndlexAPI,
or any OAuth2 API you define) as tools. Everything here is doable **from the browser**
— no server shell, env, or filesystem access required — so it works when you
reach Octopus remotely (e.g. via a tunnel).

The one unavoidable step is registering an OAuth app with the provider to get a
**client id + secret** — but that's done in your browser too. (A hosted SaaS
hides this by pre-registering one shared app centrally; self-hosted, you're the
operator, so you register your own.)

## The flow, in the UI

1. Sidebar → **Connectors → +** opens the catalog.
2. A connector with no OAuth client shows **Set up** → paste its client id and
   secret (stored **encrypted** in the DB; no env edit, no restart). It then
   shows **Connect**.
3. **Connect** opens the provider's consent screen in a new tab; approve it and
   the installation appears in the sidebar.
4. Enable it per agent in **Agent settings → Connectors**. That agent gets the
   connector's tools on its next turn.

The **Set up** dialog shows the exact **Redirect URI** to register with the
provider — derived from the URL you're hitting (so behind a tunnel it's your
public host, not localhost). Copy it from there.

## GitHub

In the Set up dialog, follow the steps (link goes to GitHub Developer settings):

1. GitHub → Settings → Developer settings → **OAuth Apps → New OAuth App**.
2. **Authorization callback URL** = the redirect URI shown in the dialog.
3. Register, then **Generate a new client secret**.
4. Paste the Client ID + secret into Set up → **Save** → **Connect**.

Scopes (`repo`, `read:org`) are requested at sign-in. Classic OAuth-App tokens
don't expire, so there's nothing to refresh.

## Gmail (Google Cloud)

Gmail is fussier — three things trip people up, in order:

1. **Enable the Gmail API** for your project:
   `console.cloud.google.com/apis/library/gmail.googleapis.com` → **Enable**.
   *Without this, sign-in succeeds but the profile lookup fails with `403`.*
2. **Add yourself as a Test user**: Google Auth Platform → **Audience**
   (`console.cloud.google.com/auth/audience`) → **Test users → Add users** →
   your Gmail address. *While the app is in "Testing", anyone not listed is
   blocked with `Error 403: access_denied`.*
3. **Create the OAuth client**: APIs & Services → Credentials → Create
   credentials → **OAuth client ID → Web application** → add the redirect URI
   under **Authorized redirect URIs**. Paste the Client ID + secret into Set up.

Scope is `gmail.modify` (read, label, draft, send). **Caveat:** while the app
stays in "Testing", Google expires the refresh token after ~7 days, so Gmail
will periodically show **needs reconnect** — click reconnect to re-authorize.
Removing that requires publishing the app and passing Google's verification
review (heavy; only worth it beyond personal use).

## Custom Connectors (any MCP server)

Connectors → **New Connector** → **Add custom Connector**, and paste the
server's address, such as `https://api.esphub.ai/mcp`. If it has a sign-in,
Octopus opens it in a new tab and comes back by itself. Then choose which Agents
have it, and switch off any tool you would rather they did not.

What the server may ask for first:

- **A key.** For one with no sign-in of its own. *Use a key instead of signing
  in* gives one to a server that takes either.
- **A client ID.** Only where the service neither reads Octopus's own page
  (`<your address>/oauth/client.json`, which needs an `https` address) nor lets an
  app register itself. Register an app there with the redirect URI shown.

Octopus keeps the credential and puts it on each request itself. An Agent's CLI
reaches the server only through Octopus and never holds it. An address on a
private network, or one without `https`, can be added only by an admin. Servers
that speak only the older SSE transport are not supported.

## EndlexAPI (a service token, not OAuth)

EndlexAPI — the deploy and rollback console for the Endlex sites — is a
connector whose installation is typed into a form rather than signed into
(design: [`plans/endlexapi-connector.md`](plans/endlexapi-connector.md)). It
sits behind Cloudflare Access, so Octopus presents an Access **service token**:

1. Cloudflare Zero Trust → Access → Service Auth → **Create service token**.
   Copy the Client ID and Client Secret (the secret is shown once).
2. On the Access application that protects the console, add a policy with the
   action **Service Auth** whose rule includes exactly that token.
3. Catalog → EndlexAPI → **Connect**: the console URL (default
   `https://api.endlex.ai`), the Client ID and the Client Secret. Octopus calls
   `GET /apps` with them before saving; a 403 means the policy does not admit
   the token yet. The values are stored encrypted for your account; the secret
   is never shown again.
4. Enable it on an agent (Agent settings → Connectors) and/or on an
   application (the plug button in the app's header).

What an agent gets: `list_apps`, `versions`, `logs`, `deploy`, `switch`,
`rollback` (as `mcp__endlexapi_<id>__<action>`). They run **in Octopus**, not
in the tool: the credentials never reach a tool or an app. `switch` and
`rollback` ask you first, in the conversation, in words Octopus writes from
the arguments — only your click on **Confirm** runs them; Cancel, typing
"Confirm", the auto-answer, or another agent answering does nothing. A
scheduled run therefore never switches anything.

An application uses the same actions at `connectors/…` relative to its page
(or `$OCTOPUS_CONNECTORS_API` from its backend). Its page may run `switch` and
`rollback`; its backend may not, because an agent can reach a backend through
the app's tools.

To rotate the token, hover the installation and use the key button (or
**Reconnect** once it is refused): enter the new values; an empty secret keeps
the stored one.

## Env-var fallback (operators with server access)

If you run the server yourself, you can pre-seed client creds via env instead
of the Set up dialog (the in-app config takes precedence when both exist):

```bash
OCTOPUS_GITHUB_OAUTH_CLIENT_ID=...     OCTOPUS_GITHUB_OAUTH_CLIENT_SECRET=...
OCTOPUS_GMAIL_OAUTH_CLIENT_ID=...      OCTOPUS_GMAIL_OAUTH_CLIENT_SECRET=...
# Only needed if the request-derived address is ever wrong for your setup; it is
# also the one outside apps and Channel links are given:
OCTOPUS_PUBLIC_BASE_URL=https://your-stable-host
```

Secrets (client secrets and connector tokens) are encrypted at rest with
Fernet under your account's own key (a master-wrapped per-account data key;
install-era secrets use `OCTOPUS_AUTH_TOKEN`); tokens are only ever read by the
connector's in-process MCP namespace at tool-call time.

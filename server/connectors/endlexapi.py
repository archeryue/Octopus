"""EndlexAPI — the deploy and rollback console for the Endlex sites, as a
connector (docs/plans/endlexapi-connector.md).

EndlexAPI sits behind Cloudflare Access, so a machine reaches it with an Access
*service token*: `CF-Access-Client-Id` / `CF-Access-Client-Secret` on every
request. Cloudflare's edge exchanges those for the same signed assertion a
person's browser carries, and EndlexAPI verifies that. Nothing here is OAuth:
the installation is three typed values (`auth = "fields"`), checked with
`GET /apps` before they are stored.

Its API is six operations, and each is one host-executed action. `switch` and
`rollback` move live traffic, so they run only on a person's confirmation
(§5); a `deploy` builds and runs preflight on a snapshot, and moves nothing.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .base import ActionError, ConnectorAction, ConnectorBase, CredentialField
from .registry import register

_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
# A run log or a container log can be long; the action result is capped again
# by the caller (`_shared.truncate`), this only bounds what is fetched.
_MAX_TAIL = 2000

_APP = {
    "type": "string",
    "description": "The site's name in EndlexAPI, as list_apps shows it (e.g. 'octopus').",
}

SELF_RELEASE_NOTE = (
    "If this app is the Octopus you are running in, the switch waits for this "
    "turn to end (EndlexAPI drains Octopus first) and Octopus then restarts. "
    "Finish your turn now and do not follow the run in this turn; check it with "
    "logs(app, source='run') in a later turn."
)


def _base(fields: dict[str, str]) -> str:
    return (fields.get("base_url") or "").rstrip("/")


def _headers(fields: dict[str, str]) -> dict[str, str]:
    return {
        "CF-Access-Client-Id": fields.get("client_id", ""),
        "CF-Access-Client-Secret": fields.get("client_secret", ""),
        "Accept": "application/json",
    }


def _app_path(app: Any) -> str:
    if not isinstance(app, str) or not app.strip():
        raise ActionError("`app` is required: a site name from list_apps.", status=422)
    return quote(app.strip(), safe="")


class EndlexAPIConnector(ConnectorBase):
    kind = "endlexapi"
    display_name = "EndlexAPI"
    category = "developer"
    allows_multiple = True
    auth = "fields"
    credential_fields = (
        CredentialField(
            "base_url", "Console URL", default="https://api.endlex.ai", url=True,
        ),
        CredentialField(
            "client_id", "Access service token: Client ID",
            help="Cloudflare Zero Trust → Access → Service Auth → Service Tokens.",
        ),
        CredentialField("client_secret", "Access service token: Client Secret", secret=True),
    )
    setup_steps = (
        "In Cloudflare Zero Trust, create a service token (Access → Service Auth).",
        "On the Access application for the console, add a policy with the action "
        "Service Auth that includes exactly that token.",
        "Paste the console URL and the token's Client ID and Client Secret here.",
    )
    blurb_intro = (
        "EndlexAPI: deploy and roll back the Endlex sites. A deploy builds the "
        "image and runs preflight on a snapshot — no traffic moves; switch then "
        "puts the verified candidate live. deploy, switch and rollback answer "
        "with a run_id at once; follow a run with logs(app, source='run'). "
        "switch and rollback ask the user to confirm before they run."
    )

    # Tests swap in an `httpx.MockTransport`; production leaves it None.
    transport: httpx.AsyncBaseTransport | None = None

    def __init__(self) -> None:
        self.actions = (
            ConnectorAction(
                "list_apps",
                "Every site EndlexAPI manages: its mode, the live version and its "
                "health, the candidate, the mirror, and whether a run is going.",
                {"type": "object", "properties": {}},
                self._list_apps,
            ),
            ConnectorAction(
                "versions",
                "The image tags a site can be rolled back to, and its database "
                "snapshots.",
                {"type": "object", "properties": {"app": _APP}, "required": ["app"]},
                self._versions,
            ),
            ConnectorAction(
                "logs",
                "Logs of a site: `live` (default), `idle` or `mirror` container "
                "logs, or `run` — the latest deploy/switch/rollback run's log.",
                {
                    "type": "object",
                    "properties": {
                        "app": _APP,
                        "source": {"type": "string", "enum": ["live", "idle", "mirror", "run"]},
                        "tail": {"type": "integer", "minimum": 1, "maximum": _MAX_TAIL},
                    },
                    "required": ["app"],
                },
                self._logs,
            ),
            ConnectorAction(
                "deploy",
                "Build a site from a git ref (default: its configured branch) and "
                "verify it — preflight on a snapshot for an exclusive site, the idle "
                "slot for a bluegreen one. No traffic moves. Answers with a run_id.",
                {
                    "type": "object",
                    "properties": {
                        "app": _APP,
                        "git_ref": {"type": "string", "description": "Branch, tag or commit."},
                    },
                    "required": ["app"],
                },
                self._deploy,
            ),
            ConnectorAction(
                "switch",
                "Put a site's verified candidate live. Asks the user to confirm. "
                "Answers with a run_id.",
                {"type": "object", "properties": {"app": _APP}, "required": ["app"]},
                self._switch,
                confirm=True,
                confirm_text=self._confirm_switch,
            ),
            ConnectorAction(
                "rollback",
                "Put a site's previous version back live (or `to`, an image tag "
                "from versions). `restore_db` also restores a database snapshot, "
                "which loses every write made after it. Asks the user to confirm. "
                "Answers with a run_id.",
                {
                    "type": "object",
                    "properties": {
                        "app": _APP,
                        "to": {"type": "string", "description": "An image tag from versions."},
                        "restore_db": {
                            "type": "string",
                            "description": "A snapshot name from versions. Omit to keep the data.",
                        },
                    },
                    "required": ["app"],
                },
                self._rollback,
                confirm=True,
                confirm_text=self._confirm_rollback,
            ),
        )
        self.tools = tuple(a.name for a in self.actions)

    # --- credentials ------------------------------------------------------

    async def verify_credentials(self, fields: dict[str, str]) -> tuple[str, str]:
        await self._request(fields, "GET", "/apps")
        host = urlsplit(_base(fields)).hostname or _base(fields)
        return f"{host}/{fields.get('client_id', '')}", host

    # --- HTTP -------------------------------------------------------------

    async def _request(
        self,
        fields: dict[str, str],
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        base = _base(fields)
        try:
            async with httpx.AsyncClient(
                timeout=_TIMEOUT, transport=self.transport, follow_redirects=False
            ) as client:
                r = await client.request(
                    method, f"{base}{path}", headers=_headers(fields),
                    params=params, json=body,
                )
        except httpx.HTTPError as e:
            raise ActionError(
                f"EndlexAPI at {base} could not be reached ({type(e).__name__}). "
                "Nothing was done."
            ) from e
        if r.status_code in (401, 403) or (
            300 <= r.status_code < 400 and "cloudflareaccess.com" in r.headers.get("location", "")
        ):
            # Access redirects or refuses a request whose service token it does
            # not admit; EndlexAPI answers 403 to an assertion it cannot verify.
            raise ActionError(
                f"{base} did not admit this connector's service token (HTTP "
                f"{r.status_code}). It was revoked, expired, or is not in the Access "
                "application's Service Auth policy — replace it in Octopus's Connectors.",
                status=403,
                needs_reconnect=True,
            )
        if r.status_code >= 400:
            raise ActionError(
                f"EndlexAPI answered {r.status_code}: {_error_text(r)}",
                status=409 if r.status_code == 409 else (404 if r.status_code == 404 else 502),
            )
        return r

    # --- actions ----------------------------------------------------------

    async def _list_apps(self, fields: dict[str, str], args: dict[str, Any]) -> str:
        return _json_text(await self._request(fields, "GET", "/apps"))

    async def _versions(self, fields: dict[str, str], args: dict[str, Any]) -> str:
        path = f"/apps/{_app_path(args.get('app'))}/versions"
        return _json_text(await self._request(fields, "GET", path))

    async def _logs(self, fields: dict[str, str], args: dict[str, Any]) -> str:
        params: dict[str, Any] = {}
        if args.get("source"):
            params["source"] = str(args["source"])
        if args.get("tail"):
            params["tail"] = max(1, min(int(args["tail"]), _MAX_TAIL))
        r = await self._request(
            fields, "GET", f"/apps/{_app_path(args.get('app'))}/logs", params=params
        )
        return r.text or "(no output)"

    async def _deploy(self, fields: dict[str, str], args: dict[str, Any]) -> str:
        body = {"git_ref": str(args["git_ref"])} if args.get("git_ref") else {}
        r = await self._request(
            fields, "POST", f"/apps/{_app_path(args.get('app'))}/deploy", body=body
        )
        return _started(r, "Deploy started; it builds and verifies, and moves no "
                           "traffic. Follow it with logs(app, source='run'); when it "
                           "says the candidate passed, switch puts it live.")

    async def _switch(self, fields: dict[str, str], args: dict[str, Any]) -> str:
        r = await self._request(
            fields, "POST", f"/apps/{_app_path(args.get('app'))}/switch", body={}
        )
        return _started(r, f"Switch started. {SELF_RELEASE_NOTE}")

    async def _rollback(self, fields: dict[str, str], args: dict[str, Any]) -> str:
        body: dict[str, Any] = {}
        if args.get("to"):
            body["to"] = str(args["to"])
        if args.get("restore_db"):
            body["restore_db"] = str(args["restore_db"])
        r = await self._request(
            fields, "POST", f"/apps/{_app_path(args.get('app'))}/rollback", body=body
        )
        return _started(r, f"Rollback started. {SELF_RELEASE_NOTE}")

    # --- confirmation wording (the host's, never the model's) -------------

    def _confirm_switch(self, fields: dict[str, str], args: dict[str, Any]) -> str:
        return (
            f"Switch {args.get('app')} to its verified candidate on "
            f"{urlsplit(_base(fields)).hostname}? This moves live traffic."
        )

    def _confirm_rollback(self, fields: dict[str, str], args: dict[str, Any]) -> str:
        to = f" to {args['to']}" if args.get("to") else " to its previous version"
        text = (
            f"Roll {args.get('app')} back{to} on {urlsplit(_base(fields)).hostname}? "
            "This moves live traffic."
        )
        if args.get("restore_db"):
            text += (
                f" It also restores database snapshot {args['restore_db']}: every "
                "write made after it is lost."
            )
        return text


def _error_text(r: httpx.Response) -> str:
    try:
        body = r.json()
        if isinstance(body, dict) and body.get("error"):
            return str(body["error"])
    except ValueError:
        pass
    return r.text[:300].strip() or r.reason_phrase


def _json_text(r: httpx.Response) -> str:
    try:
        return json.dumps(r.json(), indent=2, ensure_ascii=False)
    except ValueError:
        return r.text


def _started(r: httpx.Response, note: str) -> str:
    try:
        body = r.json()
    except ValueError:
        body = {}
    run = body.get("run_id", "?") if isinstance(body, dict) else "?"
    app = body.get("app", "") if isinstance(body, dict) else ""
    op = body.get("op", "") if isinstance(body, dict) else ""
    return f"{op or 'run'} of {app or 'the app'} started: run_id {run}. {note}"


register(EndlexAPIConnector())

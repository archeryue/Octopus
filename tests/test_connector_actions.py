"""Connectors with typed credentials and host-executed actions
(docs/plans/endlexapi-connector.md): the `fields` install, the EndlexAPI kind
against a fake console, the confirmation every agent's `confirm` action needs,
and the application bridge.

The console is an `httpx.MockTransport` on the registered EndlexAPI connector:
nothing here reaches a real network.
"""

from __future__ import annotations

import json

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from server.applications import ApplicationManager, app_scope_token
from server.config import settings
from server.connector_actions import (
    CANCEL,
    CONFIRM,
    ConnectorActions,
    args_digest,
    set_actions,
)
from server.connector_manager import ConnectorManager
from server.connectors.registry import get_connector
from server.database import Database
from server.main import app
from server.mcp_identity import mint
from server.routers import applications as applications_mod
from server.routers import connectors as connectors_mod
from server.session_manager import session_manager

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "s3cr3t-value-never-echoed"
FIELDS = {
    "base_url": "https://console.example.test",
    "client_id": "cid-1.access",
    "client_secret": SECRET,
}


class FakeConsole:
    """EndlexAPI's six operations, recording what it was asked."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.admitted = {("cid-1.access", SECRET), ("cid-2.access", "other")}
        self.busy = False
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        self.requests.append(request)
        pair = (
            request.headers.get("cf-access-client-id"),
            request.headers.get("cf-access-client-secret"),
        )
        if pair not in self.admitted:
            return httpx.Response(
                302, headers={"location": "https://team.cloudflareaccess.com/cdn-cgi/access/login"}
            )
        path, method = request.url.path, request.method
        if path == "/apps" and method == "GET":
            return httpx.Response(200, json={"apps": [{"name": "octopus", "busy": False}]})
        if path.endswith("/versions"):
            if not path.startswith("/apps/octopus/"):
                return httpx.Response(404, json={"error": "unknown app"})
            return httpx.Response(200, json={"images": ["octopus:2026-11-30-cb3ebd4"]})
        if path.endswith("/logs"):
            return httpx.Response(200, text=f"log of {path} {request.url.query.decode()}\n")
        if method == "POST":
            if self.busy:
                return httpx.Response(409, json={"error": "octopus is busy: a deploy is running"})
            op = path.rsplit("/", 1)[1]
            return httpx.Response(
                202, json={"run_id": f"20261206T000000.000-{op}", "app": "octopus", "op": op}
            )
        return httpx.Response(404, json={"error": "no such route"})

    def last_body(self) -> dict:
        return json.loads(self.requests[-1].content or b"{}")


@pytest.fixture
async def env(monkeypatch, tmp_path):
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    mgr = ConnectorManager(db)
    connectors_mod.set_manager(mgr)
    actions = ConnectorActions(mgr, session_manager)
    set_actions(actions)
    am = ApplicationManager()
    am.bind(session_mgr=session_manager, db=db)
    applications_mod.set_manager(am)
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "applications"))

    console = FakeConsole()
    connector = get_connector("endlexapi")
    monkeypatch.setattr(connector, "transport", httpx.MockTransport(console))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, db, console, actions
    am.shutdown()
    await db.close()


async def _install(client, fields=FIELDS, **extra):
    r = await client.post(
        "/api/connectors/install",
        json={"kind": "endlexapi", "fields": fields, **extra},
        headers=HEADERS,
    )
    return r


async def _installed(client) -> dict:
    r = await _install(client)
    assert r.status_code == 201, r.text
    return r.json()


async def _session(client) -> str:
    r = await client.post("/api/sessions", headers=HEADERS, json={"name": "Releaser"})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _agent(session_id: str, installation_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {mint(session_id, installation_id, None)}"}


# --- catalog + install ------------------------------------------------------


async def test_catalog_describes_the_fields_and_actions(env):
    client, *_ = env
    cat = (await client.get("/api/connectors/catalog", headers=HEADERS)).json()
    entry = next(c for c in cat if c["kind"] == "endlexapi")
    assert entry["auth"] == "fields"
    assert entry["available"] is True  # nothing install-wide to configure
    names = [f["name"] for f in entry["credential_fields"]]
    assert names == ["base_url", "client_id", "client_secret"]
    secret = next(f for f in entry["credential_fields"] if f["name"] == "client_secret")
    assert secret["secret"] is True
    acts = {a["name"]: a["confirm"] for a in entry["actions"]}
    assert acts == {
        "list_apps": False, "versions": False, "logs": False,
        "deploy": False, "switch": True, "rollback": True,
    }
    github = next(c for c in cat if c["kind"] == "github")
    assert github["auth"] == "oauth" and github["credential_fields"] == []


async def test_install_verifies_then_stores_encrypted(env):
    client, db, console, _ = env
    r = await _install(client)
    assert r.status_code == 201, r.text
    info = r.json()
    assert info["auth_type"] == "api_key"
    assert info["label"] == "console.example.test"
    assert info["external_account_id"] == "console.example.test/cid-1.access"
    # Verified with GET /apps and the service-token headers.
    req = console.requests[-1]
    assert (req.method, req.url.path) == ("GET", "/apps")
    assert req.headers["cf-access-client-id"] == "cid-1.access"
    assert req.headers["cf-access-client-secret"] == SECRET
    # Stored encrypted; no response carries the secret.
    blob = await db.get_connector_secret(info["id"])
    assert SECRET not in blob
    listing = await client.get("/api/connectors", headers=HEADERS)
    assert SECRET not in listing.text
    fields = await client.get(f"/api/connectors/{info['id']}/fields", headers=HEADERS)
    assert fields.json() == {
        "fields": {"base_url": "https://console.example.test", "client_id": "cid-1.access"}
    }


async def test_install_again_updates_the_same_installation(env):
    client, *_ = env
    first = await _installed(client)
    again = await _install(client, label="Endlex")
    assert again.status_code == 201
    assert again.json()["id"] == first["id"]
    assert again.json()["label"] == "Endlex"
    assert len((await client.get("/api/connectors", headers=HEADERS)).json()) == 1


@pytest.mark.parametrize(
    ("fields", "needle"),
    [
        ({**FIELDS, "client_secret": "wrong"}, "did not admit"),
        ({**FIELDS, "base_url": "http://console.example.test"}, "https://"),
        ({**FIELDS, "base_url": "https://user:pw@console.example.test"}, "https://"),
        ({k: v for k, v in FIELDS.items() if k != "client_id"}, "Client ID is required"),
        ({**FIELDS, "extra": "x"}, "unexpected field"),
    ],
)
async def test_install_refusals(env, fields, needle):
    client, *_ = env
    r = await _install(client, fields=fields)
    assert r.status_code == 400
    assert needle in r.json()["detail"]
    assert (await client.get("/api/connectors", headers=HEADERS)).json() == []


async def test_loopback_http_is_allowed_and_default_url_applies(env):
    client, _db, console, _ = env
    r = await _install(client, fields={**FIELDS, "base_url": "http://127.0.0.1:8099/"})
    assert r.status_code == 201, r.text
    assert str(console.requests[-1].url) == "http://127.0.0.1:8099/apps"
    r = await _install(
        client, fields={"client_id": "cid-2.access", "client_secret": "other"}
    )
    assert r.status_code == 201, r.text
    assert console.requests[-1].url.host == "api.endlex.ai"  # the default, mocked


async def test_an_oauth_kind_cannot_install_with_fields_nor_a_fields_kind_sign_in(env):
    client, *_ = env
    r = await client.post(
        "/api/connectors/install",
        json={"kind": "github", "fields": {}},
        headers=HEADERS,
    )
    assert r.status_code == 400
    r = await client.post(
        "/api/connectors/oauth/start", json={"kind": "endlexapi"}, headers=HEADERS
    )
    assert r.status_code == 400
    r = await client.put(
        "/api/connectors/endlexapi/oauth-client",
        json={"client_id": "a", "client_secret": "b"},
        headers=HEADERS,
    )
    assert r.status_code == 400


async def test_update_fields_keeps_an_omitted_secret(env):
    client, _db, console, _ = env
    inst = await _installed(client)
    r = await client.put(
        f"/api/connectors/{inst['id']}/fields",
        json={"fields": {"base_url": "https://console.example.test", "client_id": "cid-1.access",
                         "client_secret": ""}},
        headers=HEADERS,
    )
    assert r.status_code == 200, r.text
    assert console.requests[-1].headers["cf-access-client-secret"] == SECRET
    # Replacing with a token the console does not admit is refused, and the
    # stored one is untouched.
    r = await client.put(
        f"/api/connectors/{inst['id']}/fields",
        json={"fields": {"client_secret": "nope"}},
        headers=HEADERS,
    )
    assert r.status_code == 400
    r = await client.post(
        f"/api/connectors/{inst['id']}/actions/list_apps", json={}, headers=HEADERS
    )
    assert r.status_code == 200


async def test_typed_credentials_never_leave_through_the_token_route(env):
    client, *_ = env
    inst = await _installed(client)
    sid = await _session(client)
    r = await client.get(
        f"/api/connectors/{inst['id']}/token", headers=_agent(sid, inst["id"])
    )
    assert r.status_code == 400
    assert SECRET not in r.text


async def test_an_agent_cannot_install_or_read_fields(env):
    client, *_ = env
    inst = await _installed(client)
    sid = await _session(client)
    hdrs = _agent(sid, inst["id"])
    assert (await client.post(
        "/api/connectors/install", json={"kind": "endlexapi", "fields": FIELDS}, headers=hdrs
    )).status_code == 403
    assert (await client.get(f"/api/connectors/{inst['id']}/fields", headers=hdrs)).status_code == 403
    assert (await client.put(
        f"/api/connectors/{inst['id']}/fields", json={"fields": {}}, headers=hdrs
    )).status_code == 403


# --- actions: a person ------------------------------------------------------


async def test_a_person_runs_every_action_without_a_question(env):
    client, _db, console, _ = env
    inst = await _installed(client)
    run = f"/api/connectors/{inst['id']}/actions"

    r = await client.post(f"{run}/list_apps", json={}, headers=HEADERS)
    assert r.status_code == 200 and '"octopus"' in r.json()["text"]

    r = await client.post(f"{run}/logs", json={"args": {"app": "octopus", "source": "run",
                                                         "tail": 50}}, headers=HEADERS)
    assert "source=run" in r.json()["text"] and "tail=50" in r.json()["text"]

    r = await client.post(f"{run}/deploy", json={"args": {"app": "octopus", "git_ref": "main"}},
                          headers=HEADERS)
    assert r.status_code == 200
    assert "run_id 20261206T000000.000-deploy" in r.json()["text"]
    assert console.last_body() == {"git_ref": "main"}

    r = await client.post(f"{run}/switch", json={"args": {"app": "octopus"}}, headers=HEADERS)
    assert r.status_code == 200
    assert "finish your turn now" in r.json()["text"].lower()

    r = await client.post(f"{run}/rollback", json={"args": {"app": "octopus", "to": "octopus:x",
                                                            "restore_db": "snap1"}},
                          headers=HEADERS)
    assert r.status_code == 200
    assert console.last_body() == {"to": "octopus:x", "restore_db": "snap1"}


async def test_arguments_are_checked_against_the_schema(env):
    client, *_ = env
    inst = await _installed(client)
    r = await client.post(
        f"/api/connectors/{inst['id']}/actions/versions", json={"args": {}}, headers=HEADERS
    )
    assert r.status_code == 422 and "app" in r.json()["detail"]
    r = await client.post(
        f"/api/connectors/{inst['id']}/actions/logs",
        json={"args": {"app": "octopus", "source": "everything"}},
        headers=HEADERS,
    )
    assert r.status_code == 422
    r = await client.post(
        f"/api/connectors/{inst['id']}/actions/nope", json={}, headers=HEADERS
    )
    assert r.status_code == 404


async def test_the_console_s_answers_reach_the_caller_readably(env):
    client, db, console, _ = env
    inst = await _installed(client)
    run = f"/api/connectors/{inst['id']}/actions"
    r = await client.post(f"{run}/versions", json={"args": {"app": "nosuch"}}, headers=HEADERS)
    assert r.status_code == 404 and "unknown app" in r.json()["detail"]

    console.busy = True
    r = await client.post(f"{run}/deploy", json={"args": {"app": "octopus"}}, headers=HEADERS)
    assert r.status_code == 409 and "busy" in r.json()["detail"]

    console.down = True
    r = await client.post(f"{run}/list_apps", json={}, headers=HEADERS)
    assert r.status_code == 502 and "could not be reached" in r.json()["detail"]

    # A token Access stops admitting marks the installation for new credentials.
    console.down = False
    console.admitted.clear()
    r = await client.post(f"{run}/list_apps", json={}, headers=HEADERS)
    assert r.status_code == 403 and "did not admit" in r.json()["detail"]
    row = await db.get_connector_installation(inst["id"], None)
    assert row["needs_reconnect"] is True
    assert SECRET not in r.text


async def test_a_passive_copy_runs_no_action(env, monkeypatch):
    client, _db, console, _ = env
    inst = await _installed(client)
    before = len(console.requests)
    monkeypatch.setattr(settings, "passive", True)
    r = await client.post(
        f"/api/connectors/{inst['id']}/actions/list_apps", json={}, headers=HEADERS
    )
    assert r.status_code == 503
    assert len(console.requests) == before


# --- actions: an agent, and the confirmation --------------------------------


async def test_an_agent_lists_and_runs_the_unconfirmed_actions(env):
    client, _db, console, _ = env
    inst = await _installed(client)
    sid = await _session(client)
    hdrs = _agent(sid, inst["id"])
    specs = (await client.get(f"/api/connectors/{inst['id']}/actions", headers=hdrs)).json()
    assert [s["name"] for s in specs] == [
        "list_apps", "versions", "logs", "deploy", "switch", "rollback",
    ]
    assert specs[3]["input_schema"]["required"] == ["app"]
    r = await client.post(
        f"/api/connectors/{inst['id']}/actions/deploy",
        json={"args": {"app": "octopus"}},
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    assert console.requests[-1].url.path == "/apps/octopus/deploy"


async def test_an_agent_s_bearer_opens_only_its_own_installation(env):
    client, *_ = env
    inst = await _installed(client)
    other = (await _install(client, fields={**FIELDS, "client_id": "cid-2.access",
                                             "client_secret": "other"})).json()
    sid = await _session(client)
    hdrs = _agent(sid, inst["id"])
    r = await client.post(
        f"/api/connectors/{other['id']}/actions/list_apps", json={}, headers=hdrs
    )
    assert r.status_code == 403
    r = await client.get(f"/api/connectors/{other['id']}/actions", headers=hdrs)
    assert r.status_code == 403


async def _confirm(client, inst, sid, args, action="switch"):
    r = await client.post(
        f"/api/connectors/{inst['id']}/actions/{action}/confirmations",
        json={"args": args},
        headers=_agent(sid, inst["id"]),
    )
    assert r.status_code == 201, r.text
    return r.json()["question_id"]


async def _answer(client, sid, qid, answer, headers=HEADERS):
    r = await client.post(
        f"/api/sessions/{sid}/questions/{qid}/answer",
        json={"answers": [answer]},
        headers=headers,
    )
    assert r.status_code == 200, r.text


async def _run(client, inst, sid, args, confirmation, action="switch"):
    return await client.post(
        f"/api/connectors/{inst['id']}/actions/{action}",
        json={"args": args, "confirmation": confirmation},
        headers=_agent(sid, inst["id"]),
    )


async def test_a_confirmed_switch_runs_once(env):
    client, _db, console, _ = env
    inst = await _installed(client)
    sid = await _session(client)
    args = {"app": "octopus"}

    r = await _run(client, inst, sid, args, None)
    assert r.status_code == 403 and "confirmation" in r.json()["detail"]

    qid = await _confirm(client, inst, sid, args)
    pending = session_manager.sessions[sid]._pending_questions[qid]
    q = pending.questions[0]
    # Worded by the host, from the arguments.
    assert q["question"].startswith("Switch octopus to its verified candidate on console.example.test?")
    assert [o["label"] for o in q["options"]] == [CONFIRM, CANCEL]

    r = await _run(client, inst, sid, args, qid)
    assert r.status_code == 409  # not answered yet; still usable after

    await _answer(client, sid, qid, {"selected": [CONFIRM]})
    switches = lambda: [x for x in console.requests if x.url.path.endswith("/switch")]  # noqa: E731
    r = await _run(client, inst, sid, args, qid)
    assert r.status_code == 200, r.text
    assert len(switches()) == 1

    r = await _run(client, inst, sid, args, qid)
    assert r.status_code == 403
    assert len(switches()) == 1


@pytest.mark.parametrize(
    "answer",
    [
        {"selected": [CANCEL]},
        {"text": "Confirm"},  # free text reads the same, but is not the click
        {"selected": []},
    ],
)
async def test_anything_but_a_click_on_confirm_does_nothing(env, answer):
    client, _db, console, _ = env
    inst = await _installed(client)
    sid = await _session(client)
    qid = await _confirm(client, inst, sid, {"app": "octopus"})
    await _answer(client, sid, qid, answer)
    r = await _run(client, inst, sid, {"app": "octopus"}, qid)
    assert r.status_code == 403 and "Nothing was done" in r.json()["detail"]
    assert not [x for x in console.requests if x.method == "POST"]
    # Spent: a Cancel cannot be retried into a yes.
    r = await _run(client, inst, sid, {"app": "octopus"}, qid)
    assert r.status_code == 403


async def test_the_auto_answer_is_not_a_yes(env):
    client, *_ = env
    inst = await _installed(client)
    sid = await _session(client)
    qid = await _confirm(client, inst, sid, {"app": "octopus"})
    session = session_manager.sessions[sid]
    await session_manager._deliver_question_answer(
        session, qid, session_manager.AUTO_ANSWER_TEXT, auto=True
    )
    r = await _run(client, inst, sid, {"app": "octopus"}, qid)
    assert r.status_code == 403 and "nobody answered" in r.json()["detail"]


async def test_an_agent_answering_its_own_confirmation_does_not_count(env):
    """Refused at the door now: answering is the person's own
    (`person_routes.PERSON_ONLY`), for a connector's bearer and a turn's alike."""
    client, _db, console, _ = env
    inst = await _installed(client)
    sid = await _session(client)
    qid = await _confirm(client, inst, sid, {"app": "octopus"})
    for bearer in (_agent(sid, inst["id"]), _agent(sid, None)):
        r = await client.post(
            f"/api/sessions/{sid}/questions/{qid}/answer",
            json={"answers": [{"selected": [CONFIRM]}]},
            headers=bearer,
        )
        assert r.status_code == 403, r.text
    # Still waiting for the person: nothing has answered it.
    r = await _run(client, inst, sid, {"app": "octopus"}, qid)
    assert r.status_code == 409, r.text
    assert not [x for x in console.requests if x.method == "POST"]


async def test_a_parent_agent_answering_a_delegate_does_not_count(env):
    """`answer_question` without `by_person` — the delegation path."""
    client, *_ = env
    inst = await _installed(client)
    sid = await _session(client)
    qid = await _confirm(client, inst, sid, {"app": "octopus"})
    assert await session_manager.answer_question(sid, qid, [{"selected": [CONFIRM]}])
    r = await _run(client, inst, sid, {"app": "octopus"}, qid)
    assert r.status_code == 403


async def test_a_confirmation_is_for_its_own_call(env):
    client, *_ = env
    inst = await _installed(client)
    sid = await _session(client)
    other_sid = await _session(client)
    qid = await _confirm(client, inst, sid, {"app": "octopus"})
    await _answer(client, sid, qid, {"selected": [CONFIRM]})
    # Other arguments, another action, another session: none of them.
    assert (await _run(client, inst, sid, {"app": "octopus-staging"}, qid)).status_code == 403
    assert (await _run(client, inst, sid, {"app": "octopus"}, qid, action="rollback")).status_code == 403
    assert (await _run(client, inst, other_sid, {"app": "octopus"}, qid)).status_code == 403
    # The refusals above did not spend it; the right call still runs.
    assert (await _run(client, inst, sid, {"app": "octopus"}, qid)).status_code == 200


async def test_a_restart_voids_pending_confirmations(env):
    client, _db, _console, actions = env
    inst = await _installed(client)
    sid = await _session(client)
    qid = await _confirm(client, inst, sid, {"app": "octopus"})
    await _answer(client, sid, qid, {"selected": [CONFIRM]})
    set_actions(ConnectorActions(actions.manager, session_manager))  # a new process
    try:
        r = await _run(client, inst, sid, {"app": "octopus"}, qid)
        assert r.status_code == 403
    finally:
        set_actions(actions)


async def test_rollback_s_question_names_the_snapshot(env):
    client, *_ = env
    inst = await _installed(client)
    sid = await _session(client)
    qid = await _confirm(
        client, inst, sid, {"app": "octopus", "restore_db": "snap-7"}, action="rollback"
    )
    text = session_manager.sessions[sid]._pending_questions[qid].questions[0]["question"]
    assert "Roll octopus back to its previous version" in text
    assert "snap-7" in text and "lost" in text


async def test_only_an_agent_asks_for_a_confirmation(env):
    client, *_ = env
    inst = await _installed(client)
    r = await client.post(
        f"/api/connectors/{inst['id']}/actions/switch/confirmations",
        json={"args": {"app": "octopus"}},
        headers=HEADERS,
    )
    assert r.status_code == 400
    sid = await _session(client)
    r = await client.post(
        f"/api/connectors/{inst['id']}/actions/deploy/confirmations",
        json={"args": {"app": "octopus"}},
        headers=_agent(sid, inst["id"]),
    )
    assert r.status_code == 400  # deploy needs none


def test_args_digest_ignores_key_order():
    assert args_digest({"a": 1, "b": 2}) == args_digest({"b": 2, "a": 1})
    assert args_digest({"a": 1}) != args_digest({"a": 2})


# --- applications -------------------------------------------------------------


async def _app(db, tmp_path) -> str:
    app_dir = tmp_path / "applications" / "services"
    app_dir.mkdir(parents=True)
    (app_dir / "index.html").write_text("<h1>Services</h1>")
    await db.save_application(
        app_id="svc1", name="Services", app_dir=str(app_dir),
        created_at="2026-12-05T00:00:00Z", updated_at="2026-12-05T00:00:00Z",
        user_id=None, status="ready",
    )
    return "svc1"


async def test_an_app_uses_only_what_its_owner_enabled(env, tmp_path):
    client, db, console, _ = env
    inst = await _installed(client)
    app_id = await _app(db, tmp_path)
    page = {"Cookie": f"{applications_mod.APP_TOKEN_COOKIE}={TOKEN}"}

    assert (await client.get(f"/apps/{app_id}/connectors", headers=page)).json() == []
    r = await client.post(
        f"/apps/{app_id}/connectors/{inst['id']}/actions/list_apps", json={}, headers=page
    )
    assert r.status_code == 404

    r = await client.put(
        f"/api/applications/{app_id}/connectors",
        json={"installation_ids": [inst["id"]]},
        headers=HEADERS,
    )
    assert r.status_code == 200 and r.json()["installation_ids"] == [inst["id"]]
    got = (await client.get(f"/api/applications/{app_id}/connectors", headers=HEADERS)).json()
    assert got == {"installation_ids": [inst["id"]]}

    listed = (await client.get(f"/apps/{app_id}/connectors", headers=page)).json()
    assert listed[0]["kind"] == "endlexapi"
    assert {a["name"]: a["confirm"] for a in listed[0]["actions"]}["switch"] is True
    assert SECRET not in json.dumps(listed)

    # The page is its owner: it may switch, no question asked.
    r = await client.post(
        f"/apps/{app_id}/connectors/{inst['id']}/actions/switch",
        json={"args": {"app": "octopus"}},
        headers=page,
    )
    assert r.status_code == 200, r.text


async def test_an_app_backend_cannot_run_a_confirm_action(env, tmp_path):
    client, db, console, _ = env
    inst = await _installed(client)
    app_id = await _app(db, tmp_path)
    await db.set_app_connector_ids(app_id, [inst["id"]])
    backend = {"X-Octopus-App-Token": app_scope_token(app_id)}

    r = await client.post(
        f"/apps/{app_id}/connectors/{inst['id']}/actions/deploy",
        json={"args": {"app": "octopus"}},
        headers=backend,
    )
    assert r.status_code == 200, r.text
    for action in ("switch", "rollback"):
        r = await client.post(
            f"/apps/{app_id}/connectors/{inst['id']}/actions/{action}",
            json={"args": {"app": "octopus"}},
            headers=backend,
        )
        assert r.status_code == 403 and "app's page" in r.json()["detail"]
    assert not [x for x in console.requests if x.url.path.endswith(("/switch", "/rollback"))]


async def test_an_agent_s_bearer_is_not_an_app_page(env, tmp_path):
    client, db, console, _ = env
    inst = await _installed(client)
    app_id = await _app(db, tmp_path)
    await db.set_app_connector_ids(app_id, [inst["id"]])
    sid = await _session(client)
    r = await client.post(
        f"/apps/{app_id}/connectors/{inst['id']}/actions/switch",
        json={"args": {"app": "octopus"}},
        headers={"Authorization": f"Bearer {mint(sid, None, None)}"},
    )
    assert r.status_code == 403
    # Nor may an agent grant an app a connector.
    r = await client.put(
        f"/api/applications/{app_id}/connectors",
        json={"installation_ids": [inst["id"]]},
        headers={"Authorization": f"Bearer {mint(sid, None, None)}"},
    )
    assert r.status_code == 403
    assert not [x for x in console.requests if x.method == "POST"]


async def test_enabling_refuses_unknown_and_action_less_installations(env, tmp_path):
    client, db, *_ = env
    app_id = await _app(db, tmp_path)
    r = await client.put(
        f"/api/applications/{app_id}/connectors",
        json={"installation_ids": ["nope"]},
        headers=HEADERS,
    )
    assert r.status_code == 404
    await db.save_connector_installation(
        installation_id="gh0000000001", kind="github", label="me", auth_type="oauth",
        secret_encrypted="x", created_at="2026-12-05T00:00:00Z", user_id=None,
    )
    r = await client.put(
        f"/api/applications/{app_id}/connectors",
        json={"installation_ids": ["gh0000000001"]},
        headers=HEADERS,
    )
    assert r.status_code == 400 and "no actions" in r.json()["detail"]


async def test_disconnecting_drops_the_app_link(env, tmp_path):
    client, db, *_ = env
    inst = await _installed(client)
    app_id = await _app(db, tmp_path)
    await db.set_app_connector_ids(app_id, [inst["id"]])
    r = await client.delete(f"/api/connectors/{inst['id']}", headers=HEADERS)
    assert r.status_code == 200
    assert await db.get_app_connector_ids(app_id) == []


def test_a_backend_is_told_where_its_connectors_are():
    from server.app_backends import script_env

    env = script_env("app-a", "/apps/demo", port=4100)
    assert env["OCTOPUS_CONNECTORS_API"].endswith("/apps/app-a/connectors")


def test_the_build_brief_explains_connector_actions():
    brief = ApplicationManager.compose_build_prompt(
        name="Services", description="Endlex services", app_dir="/x"
    )
    assert "GET connectors" in brief and "$OCTOPUS_CONNECTORS_API" in brief
    assert "`connectors/` is a reserved prefix" in brief

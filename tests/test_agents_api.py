"""Tests for the /api/agents routes (agent-refactor.md §5.4 / §8)."""

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.database import Database
from server.main import app
from server.routers import agents as agents_mod
from server.routers import schedules as schedules_mod
from server.scheduler import ScheduleRunner
from server.session_manager import session_manager

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
async def client():
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)

    agents_mod.set_manager(AgentManager(db))
    runner = ScheduleRunner(session_manager, db)
    await runner.initialize()
    schedules_mod._db = db
    schedules_mod._runner = runner

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

    await runner.shutdown()
    await db.close()


async def _create_agent(client, name="Researcher", **extra):
    body = {"name": name, **extra}
    resp = await client.post("/api/agents", json=body, headers=HEADERS)
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- Default Agent ---


@pytest.mark.asyncio
async def test_default_agent_present(client):
    resp = await client.get("/api/agents", headers=HEADERS)
    assert resp.status_code == 200
    agents = resp.json()
    system = [a for a in agents if a["is_system"]]
    assert len(system) == 1
    assert system[0]["name"] == "Octo"
    # Every capability: what it may do through `octox` (octo-cli.md §8.2).
    # Octo has every capability, writing skills included (skills.md §2.2).
    assert system[0]["capabilities"] == [
        "bg", "schedule", "delegate", "ask", "artifacts", "apps", "skills", "create_agents", "create_apps", "act_for_you"
    ]
    assert "mcp_servers" not in system[0]


def test_the_api_type_names_every_capability_and_nothing_else():
    """`models.Capability` is what the API accepts; `capabilities.CAPABILITIES`
    is what the server grants scopes for. One without the other is a
    checkbox that does nothing or a capability nobody can turn on."""
    import typing

    from server.capabilities import CAPABILITIES
    from server.models import Capability

    assert typing.get_args(Capability) == CAPABILITIES


@pytest.mark.asyncio
async def test_capabilities_are_set_kept_in_order_and_refused_when_unknown(client):
    made = await _create_agent(client, "Narrow", capabilities=["apps", "bg"])
    assert made["capabilities"] == ["bg", "apps"]
    got = await client.patch(
        f"/api/agents/{made['id']}", json={"capabilities": []}, headers=HEADERS
    )
    assert got.status_code == 200 and got.json()["capabilities"] == []
    bad = await client.patch(
        f"/api/agents/{made['id']}", json={"capabilities": ["research"]}, headers=HEADERS
    )
    assert bad.status_code == 422
    # Omitted on create: every one (octo-cli.md §8.14).
    from server.capabilities import CAPABILITIES

    assert (await _create_agent(client, "Wide"))["capabilities"] == list(CAPABILITIES)


@pytest.mark.asyncio
async def test_auth_required(client):
    resp = await client.get("/api/agents")
    assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_default_agent_backend_is_claude(client):
    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    system = next(a for a in agents if a["is_system"])
    assert system["backend"] == "claude-code"


@pytest.mark.asyncio
async def test_agent_backend_create_and_update(client):
    a = await _create_agent(client, name="Codex Agent", backend="codex")
    assert a["backend"] == "codex"
    # round-trips through GET
    got = (await client.get(f"/api/agents/{a['id']}", headers=HEADERS)).json()
    assert got["backend"] == "codex"
    # PATCH switches it back
    patched = await client.patch(
        f"/api/agents/{a['id']}", json={"backend": "claude-code"}, headers=HEADERS
    )
    assert patched.status_code == 200
    assert patched.json()["backend"] == "claude-code"


@pytest.mark.asyncio
async def test_session_inherits_agent_backend(client):
    """A session created without an explicit backend inherits the agent's
    default; an explicit per-session backend still wins."""
    a = await _create_agent(client, name="Codex Default", backend="codex")

    inherited = await client.post(
        f"/api/agents/{a['id']}/sessions", json={"name": "inherit"}, headers=HEADERS
    )
    assert inherited.status_code == 201, inherited.text
    assert inherited.json()["backend"] == "codex"

    overridden = await client.post(
        f"/api/agents/{a['id']}/sessions",
        json={"name": "override", "backend": "claude-code"},
        headers=HEADERS,
    )
    assert overridden.status_code == 201, overridden.text
    assert overridden.json()["backend"] == "claude-code"


# --- CRUD ---


@pytest.mark.asyncio
async def test_create_and_get_agent(client):
    agent = await _create_agent(
        client,
        name="Inbox Bot",
        system_prompt="You triage email.",
        model="claude-opus-4-7",
        tool_allow="Read\nGrep",
        tool_deny="Bash",
    )
    assert agent["name"] == "Inbox Bot"
    assert agent["system_prompt"] == "You triage email."
    assert agent["model"] == "claude-opus-4-7"
    assert agent["tool_allow"] == "Read\nGrep"
    assert agent["tool_deny"] == "Bash"
    assert agent["is_system"] is False
    assert agent["active_session_count"] == 0

    got = await client.get(f"/api/agents/{agent['id']}", headers=HEADERS)
    assert got.status_code == 200
    assert got.json()["id"] == agent["id"]


@pytest.mark.asyncio
async def test_get_unknown_agent_404(client):
    resp = await client.get("/api/agents/nope", headers=HEADERS)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_create_duplicate_name_rejected(client):
    await _create_agent(client, name="Dup")
    resp = await client.post("/api/agents", json={"name": "Dup"}, headers=HEADERS)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_patch_agent(client):
    agent = await _create_agent(client, name="Patchable", model="claude-opus-4-7")
    resp = await client.patch(
        f"/api/agents/{agent['id']}",
        json={"system_prompt": "new prompt", "model": None},
        headers=HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["system_prompt"] == "new prompt"
    # Explicit null clears the nullable model field.
    assert data["model"] is None


@pytest.mark.asyncio
async def test_patch_duplicate_name_rejected(client):
    await _create_agent(client, name="First")
    second = await _create_agent(client, name="Second")
    resp = await client.patch(
        f"/api/agents/{second['id']}", json={"name": "First"}, headers=HEADERS
    )
    assert resp.status_code == 400


# --- is_system protection ---


@pytest.mark.asyncio
async def test_default_agent_cannot_be_archived_or_deleted(client):
    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    default = next(a for a in agents if a["is_system"])
    arch = await client.post(f"/api/agents/{default['id']}/archive", headers=HEADERS)
    assert arch.status_code == 400
    dele = await client.delete(f"/api/agents/{default['id']}", headers=HEADERS)
    assert dele.status_code == 400


# --- delete / archive ---


@pytest.mark.asyncio
async def test_delete_empty_agent(client):
    agent = await _create_agent(client, name="Throwaway")
    resp = await client.delete(f"/api/agents/{agent['id']}", headers=HEADERS)
    assert resp.status_code == 204
    assert (await client.get(f"/api/agents/{agent['id']}", headers=HEADERS)).status_code == 404


@pytest.mark.asyncio
async def test_delete_agent_with_sessions_refused(client):
    agent = await _create_agent(client, name="Busy")
    await client.post(
        f"/api/agents/{agent['id']}/sessions", json={"name": "s"}, headers=HEADERS
    )
    resp = await client.delete(f"/api/agents/{agent['id']}", headers=HEADERS)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_archive_agent_cascades_sessions(client):
    agent = await _create_agent(client, name="Archivable")
    sess = (
        await client.post(
            f"/api/agents/{agent['id']}/sessions", json={"name": "s"}, headers=HEADERS
        )
    ).json()
    resp = await client.post(f"/api/agents/{agent['id']}/archive", headers=HEADERS)
    assert resp.status_code == 200

    # Its session is no longer in the live list.
    live = (await client.get("/api/sessions", headers=HEADERS)).json()
    assert sess["id"] not in [s["id"] for s in live]
    # But it's there as archived.
    arch = (
        await client.get("/api/sessions?include_archived=true", headers=HEADERS)
    ).json()
    assert sess["id"] in [s["id"] for s in arch]


# --- agent-scoped sessions & schedules ---


@pytest.mark.asyncio
async def test_create_session_under_agent_inherits_agent_id(client):
    agent = await _create_agent(client, name="Owner")
    resp = await client.post(
        f"/api/agents/{agent['id']}/sessions", json={"name": "thread"}, headers=HEADERS
    )
    assert resp.status_code == 201
    session = resp.json()
    assert session["agent_id"] == agent["id"]
    assert session["origin"] == "user"

    listed = await client.get(f"/api/agents/{agent['id']}/sessions", headers=HEADERS)
    assert [s["id"] for s in listed.json()] == [session["id"]]


@pytest.mark.asyncio
async def test_session_create_defaults_to_default_agent(client):
    """POST /api/sessions without agent_id falls back to the Default Agent
    (one-release compat)."""
    resp = await client.post("/api/sessions", json={"name": "x"}, headers=HEADERS)
    assert resp.status_code == 201
    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    default = next(a for a in agents if a["is_system"])
    assert resp.json()["agent_id"] == default["id"]


@pytest.mark.asyncio
async def test_session_create_unknown_agent_404(client):
    """404, not the 400 this used to answer.

    A session takes its owner from its agent, so the route now resolves the
    agent *within the caller's account* — and an agent belonging to somebody
    else has to be indistinguishable from one that does not exist
    (multi-tenancy.md §5). Two different statuses for the two cases is an id
    oracle, so both are 404, which is also what `/api/agents/{id}` answers.
    """
    resp = await client.post(
        "/api/sessions", json={"name": "x", "agent_id": "ghost"}, headers=HEADERS
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_agent_scoped_schedule_crud(client):
    agent = await _create_agent(client, name="Scheduled")
    resp = await client.post(
        f"/api/agents/{agent['id']}/schedules",
        json={"name": "daily", "prompt": "summarize", "interval_seconds": 60},
        headers=HEADERS,
    )
    assert resp.status_code == 201
    sched = resp.json()
    assert sched["agent_id"] == agent["id"]

    listed = await client.get(f"/api/agents/{agent['id']}/schedules", headers=HEADERS)
    assert [s["id"] for s in listed.json()] == [sched["id"]]


# --- natural-language /schedule (from_text) ---


@pytest.mark.asyncio
async def test_schedule_from_text_rigid(client):
    """Explicit "<interval> <prompt>" needs no AI — the rigid fast path runs."""
    agent = await _create_agent(client, name="Rigid Sched")
    resp = await client.post(
        f"/api/agents/{agent['id']}/schedules/from_text",
        json={"text": "30m check the build"},
        headers=HEADERS,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["interval_seconds"] == 1800
    assert data["cron"] is None
    assert data["prompt"] == "check the build"
    assert data["recurrence_label"] == "Every 30m"


@pytest.mark.asyncio
async def test_schedule_from_text_ai_cron(client, monkeypatch):
    """Natural language → AI parse → cron schedule (the harness one-shot mocked)."""
    from server.harness import get_harness

    async def fake_oneshot(ctx):
        assert "America/Los_Angeles" in ctx.prompt
        return (
            '{"name":"Gmail summary","prompt":"summarize my unread email",'
            '"recurrence":{"kind":"cron","cron":"0 9 * * *"},'
            '"recurrence_label":"Every day at 9:00 AM"}'
        )

    monkeypatch.setattr(get_harness("claude-code"), "run_oneshot", fake_oneshot)

    agent = await _create_agent(client, name="NL Sched")
    # A real conversation of this agent's: the origin is checked now, and an
    # id that names no such session is refused (multi-tenancy-gaps.md S1).
    chat = await client.post(
        f"/api/agents/{agent['id']}/sessions", json={"name": "chat"}, headers=HEADERS
    )
    assert chat.status_code == 201, chat.text
    chat_id = chat.json()["id"]
    resp = await client.post(
        f"/api/agents/{agent['id']}/schedules/from_text",
        json={
            "text": "summarize my unread email every morning at 9am",
            "timezone": "America/Los_Angeles",
            "session_id": chat_id,
        },
        headers=HEADERS,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["cron"] == "0 9 * * *"
    assert data["timezone"] == "America/Los_Angeles"
    assert data["interval_seconds"] is None
    assert data["recurrence_label"] == "Every day at 9:00 AM"
    assert data["prompt"] == "summarize my unread email"
    # The session the command was issued from is remembered so each fire
    # appends the summary into that same conversation.
    assert data["origin_session_id"] == chat_id


@pytest.mark.asyncio
async def test_schedule_from_text_parse_error_is_422(client, monkeypatch):
    from server.harness import get_harness

    async def fake_oneshot(ctx):
        return "I'm not sure what you mean."

    monkeypatch.setattr(get_harness("claude-code"), "run_oneshot", fake_oneshot)

    agent = await _create_agent(client, name="Bad Sched")
    resp = await client.post(
        f"/api/agents/{agent['id']}/schedules/from_text",
        json={"text": "do something clever at some point"},
        headers=HEADERS,
    )
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str)


@pytest.mark.asyncio
async def test_schedule_from_text_codex_agent_parses_on_codex(client, monkeypatch):
    """A Codex agent's NL /schedule parses on the CODEX harness, not Claude
    (D2: Codex supports one-shot). No backend-kind nulling — the agent's own
    model is passed, and the one-shot runs on `codex`."""
    from server.harness import get_harness

    agent = await _create_agent(
        client, name="Codex Sched", backend="codex", model="gpt-5.5"
    )

    seen: dict = {}

    async def fake_oneshot(ctx):
        seen["model"] = ctx.model
        return (
            '{"name":"Daily","prompt":"do it","recurrence":'
            '{"kind":"cron","cron":"0 9 * * *"},"recurrence_label":"Daily 9am"}'
        )

    # Patch the CODEX harness's one-shot — proving the parse ran on codex.
    monkeypatch.setattr(get_harness("codex"), "run_oneshot", fake_oneshot)

    r = await client.post(
        f"/api/agents/{agent['id']}/schedules/from_text",
        json={"text": "do it every morning at 9am", "timezone": "UTC"},
        headers=HEADERS,
    )
    assert r.status_code == 201, r.text
    assert seen["model"] == "gpt-5.5"  # the agent's own model, on its own harness


@pytest.mark.asyncio
async def test_schedule_from_text_unknown_agent(client):
    resp = await client.post(
        "/api/agents/nope/schedules/from_text",
        json={"text": "30m check the build"},
        headers=HEADERS,
    )
    assert resp.status_code == 404


# --- Archive / restore ---


@pytest.mark.asyncio
async def test_unarchive_restores_an_agent(client):
    a = await _create_agent(client, name="Retired")
    assert (
        await client.post(f"/api/agents/{a['id']}/archive", headers=HEADERS)
    ).status_code == 200
    assert [x["id"] for x in (await client.get("/api/agents", headers=HEADERS)).json()
            if x["id"] == a["id"]] == []

    # The Archived tab lists it...
    archived = (
        await client.get(
            "/api/agents", params={"include_archived": "true"}, headers=HEADERS
        )
    ).json()
    assert any(x["id"] == a["id"] and x["archived"] for x in archived)

    # ...and restores it.
    resp = await client.post(f"/api/agents/{a['id']}/unarchive", headers=HEADERS)
    assert resp.status_code == 200
    assert resp.json()["archived"] is False
    live = (await client.get("/api/agents", headers=HEADERS)).json()
    assert any(x["id"] == a["id"] for x in live)


@pytest.mark.asyncio
async def test_unarchive_refuses_when_the_name_was_taken(client):
    a = await _create_agent(client, name="Scout")
    await client.post(f"/api/agents/{a['id']}/archive", headers=HEADERS)
    # The live-only unique index frees the name while it's archived.
    await _create_agent(client, name="Scout")

    resp = await client.post(f"/api/agents/{a['id']}/unarchive", headers=HEADERS)
    assert resp.status_code == 400
    assert "already exists" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_unarchive_unknown_agent_is_404(client):
    resp = await client.post("/api/agents/ghost/unarchive", headers=HEADERS)
    assert resp.status_code == 404


# --- Sidebar pins (sidebar-pins.md) ---


async def _live(client) -> list[dict]:
    return (await client.get("/api/agents", headers=HEADERS)).json()


def _pinned_ids(agents: list[dict]) -> list[str]:
    """The sidebar as the client draws it: pinned, in pin order."""
    return [a["id"] for a in sorted(
        (a for a in agents if a["pinned"]), key=lambda a: a["pin_order"]
    )]


@pytest.mark.asyncio
async def test_new_agents_are_pinned_at_the_bottom(client):
    default = next(a for a in await _live(client) if a["is_system"])
    first = await _create_agent(client, name="First")
    second = await _create_agent(client, name="Second")
    assert first["pinned"] and second["pinned"]
    assert _pinned_ids(await _live(client)) == [default["id"], first["id"], second["id"]]


@pytest.mark.asyncio
async def test_unpinned_agent_stays_live_and_listed(client):
    a = await _create_agent(client, name="Quiet")
    resp = await client.post(f"/api/agents/{a['id']}/unpin", headers=HEADERS)
    assert resp.status_code == 200
    assert resp.json()["pinned"] is False

    live = await _live(client)
    # Still a live agent — the page lists it, sessions can be made under it —
    # just not one of the sidebar's shortcuts.
    assert any(x["id"] == a["id"] and not x["archived"] for x in live)
    assert a["id"] not in _pinned_ids(live)
    resp = await client.post(
        f"/api/agents/{a['id']}/sessions", json={}, headers=HEADERS
    )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_repinning_appends_to_the_bottom(client):
    a = await _create_agent(client, name="A")
    b = await _create_agent(client, name="B")
    await client.post(f"/api/agents/{a['id']}/unpin", headers=HEADERS)
    resp = await client.post(f"/api/agents/{a['id']}/pin", headers=HEADERS)
    assert resp.status_code == 200
    assert _pinned_ids(await _live(client))[-2:] == [b["id"], a["id"]]
    # Pinning something already pinned leaves its place alone.
    await client.post(f"/api/agents/{b['id']}/pin", headers=HEADERS)
    assert _pinned_ids(await _live(client))[-2:] == [b["id"], a["id"]]


@pytest.mark.asyncio
async def test_default_agent_cannot_be_unpinned(client):
    default = next(a for a in await _live(client) if a["is_system"])
    resp = await client.post(f"/api/agents/{default['id']}/unpin", headers=HEADERS)
    assert resp.status_code == 400
    assert "always pinned" in resp.json()["detail"]
    assert next(a for a in await _live(client) if a["is_system"])["pinned"] is True


@pytest.mark.asyncio
async def test_pin_refuses_archived_and_unknown_agents(client):
    a = await _create_agent(client, name="Shelved")
    await client.post(f"/api/agents/{a['id']}/archive", headers=HEADERS)
    resp = await client.post(f"/api/agents/{a['id']}/pin", headers=HEADERS)
    assert resp.status_code == 400
    assert "Restore" in resp.json()["detail"]
    assert (
        await client.post("/api/agents/ghost/pin", headers=HEADERS)
    ).status_code == 404


@pytest.mark.asyncio
async def test_restoring_an_agent_pins_it(client):
    a = await _create_agent(client, name="Returning")
    await client.post(f"/api/agents/{a['id']}/unpin", headers=HEADERS)
    await client.post(f"/api/agents/{a['id']}/archive", headers=HEADERS)
    resp = await client.post(f"/api/agents/{a['id']}/unarchive", headers=HEADERS)
    assert resp.json()["pinned"] is True
    assert _pinned_ids(await _live(client))[-1] == a["id"]


@pytest.mark.asyncio
async def test_reorder_pins(client):
    default = next(a for a in await _live(client) if a["is_system"])
    a = await _create_agent(client, name="A")
    b = await _create_agent(client, name="B")
    c = await _create_agent(client, name="C")

    resp = await client.put(
        "/api/agents/pin-order",
        json={"ids": [c["id"], default["id"], a["id"], b["id"]]},
        headers=HEADERS,
    )
    assert resp.status_code == 200
    # The response is the whole live list, already in the new order.
    assert _pinned_ids(resp.json()) == [c["id"], default["id"], a["id"], b["id"]]
    assert _pinned_ids(await _live(client)) == [c["id"], default["id"], a["id"], b["id"]]


@pytest.mark.asyncio
async def test_reorder_keeps_pins_the_list_did_not_name(client):
    """A tab that last looked before another tab pinned something must not
    drop that pin when it reorders: the unnamed ones follow, in order."""
    default = next(a for a in await _live(client) if a["is_system"])
    a = await _create_agent(client, name="A")
    b = await _create_agent(client, name="B")
    resp = await client.put(
        "/api/agents/pin-order", json={"ids": [b["id"]]}, headers=HEADERS
    )
    assert resp.status_code == 200
    assert _pinned_ids(resp.json()) == [b["id"], default["id"], a["id"]]


@pytest.mark.asyncio
async def test_reorder_rejects_unpinned_unknown_and_repeated_ids(client):
    a = await _create_agent(client, name="A")
    b = await _create_agent(client, name="B")
    await client.post(f"/api/agents/{b['id']}/unpin", headers=HEADERS)

    for ids in ([a["id"], b["id"]], [a["id"], "ghost"], [a["id"], a["id"]]):
        resp = await client.put(
            "/api/agents/pin-order", json={"ids": ids}, headers=HEADERS
        )
        assert resp.status_code == 400, ids


@pytest.mark.asyncio
async def test_agent_changes_are_broadcast(client, monkeypatch):
    """Every open client mirrors the agent list from these events, so a pin
    made in one tab shows in the others (sidebar-pins.md §7)."""
    events: list[dict] = []

    # `**_` so the double keeps matching `_broadcast`, which now takes the
    # frame's owner as a keyword (multi-tenancy.md §7). A stub that does not
    # accept what the real thing is called with is how the Telegram
    # Allow/Deny bug shipped green.
    async def capture(msg, **_):
        events.append(msg)

    monkeypatch.setattr(session_manager, "_broadcast", capture)

    a = await _create_agent(client, name="Loud")
    await client.post(f"/api/agents/{a['id']}/unpin", headers=HEADERS)
    await client.patch(
        f"/api/agents/{a['id']}", json={"description": "d"}, headers=HEADERS
    )
    await client.post(f"/api/agents/{a['id']}/pin", headers=HEADERS)
    await client.post(f"/api/agents/{a['id']}/archive", headers=HEADERS)
    await client.post(f"/api/agents/{a['id']}/unarchive", headers=HEADERS)

    mine = [(e["type"], e["agent"]["pinned"]) for e in events
            if "agent" in e and e["agent_id"] == a["id"]]
    assert mine == [
        ("agent_created", True),
        ("agent_updated", False),
        ("agent_updated", False),
        ("agent_updated", True),
        ("agent_archived", True),
        ("agent_updated", True),
    ]
    # A failed request broadcasts nothing.
    events.clear()
    default = next(x for x in await _live(client) if x["is_system"])
    await client.post(f"/api/agents/{default['id']}/unpin", headers=HEADERS)
    assert [e for e in events if "agent" in e] == []

    b = await _create_agent(client, name="Deletable")
    events.clear()
    assert (
        await client.delete(f"/api/agents/{b['id']}", headers=HEADERS)
    ).status_code == 204
    assert [e["type"] for e in events if "agent" in e] == ["agent_deleted"]

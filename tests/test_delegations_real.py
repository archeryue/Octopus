"""Real-CLI agent-to-agent delegation tests (agent-collaboration.md §8,
octo-cli.md §8).

Auto-skipped when the relevant binary (`claude` or `codex`) isn't on
PATH. Each test sets up an in-memory DB, two or more freshly-created
agents (Octo / Vera / Pete), boots SessionManager + DelegationManager,
then exercises a real delegation chain end-to-end.

The parent's `start_message` is wrapped so that the
``[agent-reply:…]`` / ``[agent-question:…]`` / ``[agent-error:…]``
turn injection into the parent is *captured* rather than triggering
a fresh LLM turn — we're testing the chain primitive, not the
parent's reply. This keeps each test to one real LLM call per real
agent in the chain.

A real FastAPI **is** served for each test, on an ephemeral port that
`settings.port` is pointed at, carrying `/api/v1`: an agent delegates,
asks and schedules with `octox` in its shell (`octox agents ask`, `octox
ask`, `octox schedule create`), which calls those routes at
`OCTO_API_BASE`. Without it every `octox` call fails "server unreachable",
which reads like the model declining to do what it was asked. The routes
take the session manager as a dependency, overridden with this test's own,
and the v1 delegations module's `delegation_manager` is re-pointed at this
test's instance (monkeypatch, so it's undone per test) — the managers stay
per-test-isolated while the HTTP path and the test's direct calls act on
the same objects.
"""

from __future__ import annotations

import asyncio
import glob
import os

import httpx
import pytest

from server import deps
from server.agent_manager import AgentManager
from server.config import settings
from server.database import Database
from server.delegations import DelegationManager
from server.deps import get_session_manager
from server.mcp_identity import mint
from server.scheduler import ScheduleRunner
from server.session_manager import SessionManager
from tests.callback_api import start_callback_api

# Widen PATH so shutil.which finds binaries in nvm + ~/.local/bin in
# non-interactive pytest invocations.
for _d in [
    os.path.expanduser("~/.local/bin"),
    "/usr/local/bin",
    *sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin"))),
]:
    if _d and _d not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")



# Gate on the CLI being installed AND signed in — a logged-out binary would
# otherwise fail these with a confusing 401 instead of skipping.
pytestmark = pytest.mark.real


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------


async def _bootstrap(tmp_path, monkeypatch):
    """Common per-test setup: per-test agents dir, in-memory DB, a
    SessionManager + DelegationManager bound to it, a schedule runner, an
    AgentManager, a working_dir for the child sessions to inherit, and a live
    callback API carrying `/api/v1` pointed at all of them.

    Returns `(db, mgr, dm, am, wd, teardown)`; call `await teardown()` in the
    test's `finally`. The API's port is `settings.port`.
    """
    # A turn learns who it is from what Octopus injects, never from a token
    # the test runner happens to carry.
    monkeypatch.delenv("OCTO_TOKEN", raising=False)
    monkeypatch.delenv("OCTO_API_BASE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    deps.forget_accounts_exist()
    db = Database(":memory:")
    await db.initialize()

    mgr = SessionManager()
    await mgr.initialize(db)
    dm = DelegationManager()
    dm.bind(session_mgr=mgr, db=db)
    runner = ScheduleRunner(mgr, db)
    await runner.initialize()
    am = AgentManager(db)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)

    from server import api_v1
    from server.api_v1 import delegations as v1_delegations
    from server.routers import agents as agents_routes
    from server.routers import schedules as schedules_routes

    monkeypatch.setattr(v1_delegations, "delegation_manager", dm)
    # `/api/v1` resolves an agent named in a request through it.
    monkeypatch.setattr(agents_routes, "_manager", am)
    monkeypatch.setattr(schedules_routes, "_db", db)
    monkeypatch.setattr(schedules_routes, "_runner", runner)

    api = await start_callback_api(
        api_v1.router,
        overrides={get_session_manager: lambda: mgr},
    )
    monkeypatch.setattr(settings, "port", api.port)

    async def teardown() -> None:
        await api.stop()
        dm.shutdown()
        await runner.shutdown()
        # Release any CLI process a finished turn is holding. Without this each
        # test leaves ~255MB of live `claude` behind for the rest of the run,
        # which is enough to get the suite OOM-killed (inline-steering.md §7).
        await mgr.stop_all_held_processes()
        await db.close()
        deps.forget_accounts_exist()

    return db, mgr, dm, am, wd, teardown


async def _octo_calls(db, session_id: str) -> list[tuple[str, str | None]]:
    """The `octox` calls a session's turns made, as the harness read its shell
    calls — the same `message.octo` the conversation's cards key on."""
    return [
        (m["octo"]["noun"], m["octo"]["verb"])
        for m in await db.load_messages(session_id)
        if m.get("type") == "tool_use" and m.get("octo")
    ]


def _intercept_parent_injections(
    mgr: SessionManager, parent_session_id: str
) -> list[tuple[str, str]]:
    """Wrap ``mgr.start_message`` so calls targeting ``parent_session_id``
    are captured (no LLM turn fired) while calls targeting any other
    session id pass through to the real implementation. Returns the
    capture list."""
    captured: list[tuple[str, str]] = []
    real = mgr.start_message

    async def wrapped(sid, prompt, attachment_ids=None, **kwargs):
        # **kwargs: start_message grows keywords (`unblocks`, `interactive`);
        # a wrapper that names only today's turns the next one into a
        # TypeError the injection path logs and swallows, and the child waits
        # 35 minutes for an answer that was never delivered.
        if sid == parent_session_id:
            captured.append((sid, prompt))
            return None
        return await real(sid, prompt, attachment_ids, **kwargs)

    mgr.start_message = wrapped  # type: ignore[assignment]
    return captured


async def _wait_for(
    predicate, *, timeout: float = 180.0, interval: float = 0.5
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"timed out waiting for: {predicate}")


# ---------------------------------------------------------------------------
# 2-hop: claude → claude
# ---------------------------------------------------------------------------


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_two_hop_claude_to_claude(tmp_path, monkeypatch):
    """Octo (claude-code) delegates to Vera (claude-code). Vera's
    reply ends up injected into Octo's session as
    `[agent-reply:Vera delegation=… ]` carrying her assistant text."""
    db, mgr, dm, am, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        # The system Default Agent is "Octo" — created by the
        # migration. Reuse it as the parent rather than colliding on
        # the unique name index.
        octo = await db.get_system_agent(user_id=None)
        assert octo is not None
        await am.create_agent(name="Vera", model="haiku", backend="claude-code", user_id=None)
        octo_sess = await mgr.create_session(
            agent_id=octo["id"], name="octo", working_dir=wd
        )

        captured = _intercept_parent_injections(mgr, octo_sess.id)

        await dm.start_delegation(
            parent_session_id=octo_sess.id,
            agent_name="Vera",
            request=(
                "Reply with exactly the four characters: PONG. "
                "Do not call any tools. Do not say anything else."
            ), user_id=None,
        )

        await _wait_for(lambda: bool(captured), timeout=180.0)
        sid, prompt = captured[0]
        assert sid == octo_sess.id
        assert prompt.startswith("[agent-reply:Vera ")
        assert "PONG" in prompt
    finally:
        await teardown()


# ---------------------------------------------------------------------------
# Caller-aware question loop (Phase 3 in anger)
# ---------------------------------------------------------------------------


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_question_loop_claude_to_claude(tmp_path, monkeypatch):
    """A child's `octox ask` question bubbles up to the parent's session as an
    injected ``[agent-question:…]`` turn; the parent's answer (the
    `octox delegations answer` path) reaches the child as a
    ``[user-answer question=…]`` turn, and what the child does with it comes
    back as the delegation's ``[agent-reply:…]``.

    `octox ask` returns at once and the child ends its turn, so the delegation
    must stay open across that turn — the answer-as-turn deferral."""
    db, mgr, dm, am, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        octo = await db.get_system_agent(user_id=None)
        assert octo is not None
        # Sonnet, not haiku: the assertion here is about Octopus's routing
        # (child question → parent injection → answer turn), and the model is
        # a fixture detail, so pick one that follows the instruction reliably
        # and let a genuine routing regression fail loudly.
        await am.create_agent(name="Vera", model="sonnet", backend="claude-code", user_id=None)
        octo_sess = await mgr.create_session(
            agent_id=octo["id"], name="octo", working_dir=wd
        )

        captured = _intercept_parent_injections(mgr, octo_sess.id)
        rec = await dm.start_delegation(
            parent_session_id=octo_sess.id,
            agent_name="Vera",
            request=(
                # The request carries a real task, not a bare "ask a
                # question": asked to perform a context-free instruction an
                # agent can reasonably refuse it, and then the routing under
                # test never runs. The decision genuinely belongs to a human,
                # so asking is the correct move rather than an imposed one.
                "I need a one-line status banner for our CLI and the colour "
                "is a product decision I can't make for you. Before writing "
                "anything, run exactly this command once:\n"
                "octox ask \"Which color do you prefer?\" --option \"red: warm\" "
                "--option \"blue: cool\"\n"
                "Then end your turn and wait. When the answer arrives, reply "
                "with just the chosen colour word, in lower case, and nothing "
                "else."
            ), user_id=None,
        )

        await _wait_for(lambda: bool(captured), timeout=180.0)
        first_prompt = captured[0][1]
        if not first_prompt.startswith("[agent-question:Vera "):
            pytest.fail(
                "the child's question never reached the parent as an "
                "[agent-question:Vera …] injection — the caller-chain routing "
                f"is broken (or the model ignored the instruction). Parent got: "
                f"{first_prompt[:300]!r}"
            )
        assert f"delegation={rec.delegation_id}" in first_prompt
        assert "question_id=" in first_prompt
        assert "octox delegations answer" in first_prompt
        assert ("ask", None) in await _octo_calls(db, rec.delegation_id)
        # Still running: the child's turn ended on a question it waits on.
        assert (await dm.get_delegation(rec.delegation_id)).state == "running"

        # Answer as the parent would, with `octox delegations answer`.
        await dm.answer_pending_question(rec.delegation_id, "red", user_id=None)

        def _replied() -> bool:
            return any(p.startswith("[agent-reply:Vera ") for _, p in captured)

        await _wait_for(_replied, timeout=180.0)
        reply = next(p for _, p in captured if p.startswith("[agent-reply:Vera "))
        assert "red" in reply.lower(), reply[:500]
        child_prompts = [
            m["content"] for m in await db.load_messages(rec.delegation_id)
            if m.get("role") == "user" and isinstance(m.get("content"), str)
        ]
        assert any(c.startswith("[user-answer question=") for c in child_prompts), child_prompts
    finally:
        await teardown()


# ---------------------------------------------------------------------------
# Harness-agnostic: claude → codex
# ---------------------------------------------------------------------------


@pytest.mark.real_claude
@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_two_hop_claude_to_codex(tmp_path, monkeypatch):
    """Octo (claude-code) delegates to Vera, who runs the codex
    harness. Same reply-injection shape. Proves the design is
    harness-agnostic at the chain level."""
    db, mgr, dm, am, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        octo = await db.get_system_agent(user_id=None)
        assert octo is not None
        # Vera runs codex; we leave model None so codex's default applies.
        await am.create_agent(name="Vera", backend="codex", user_id=None)
        octo_sess = await mgr.create_session(
            agent_id=octo["id"], name="octo", working_dir=wd
        )

        captured = _intercept_parent_injections(mgr, octo_sess.id)

        await dm.start_delegation(
            parent_session_id=octo_sess.id,
            agent_name="Vera",
            request=(
                "Reply with exactly the four characters: PONG. "
                "Do not call any tools. Do not say anything else."
            ), user_id=None,
        )

        await _wait_for(lambda: bool(captured), timeout=240.0)
        _, prompt = captured[0]
        assert prompt.startswith("[agent-reply:Vera ")
        # Codex sometimes preambles. Loose match: the token PONG appears.
        assert "PONG" in prompt
    finally:
        await teardown()


# ---------------------------------------------------------------------------
# 3-hop chain: Octo → Vera → Pete (Phase 5 nested in anger)
# ---------------------------------------------------------------------------


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_three_hop_chain(tmp_path, monkeypatch):
    """Octo asks Vera; Vera asks Pete; Pete replies with a token.
    We capture Vera's terminal injection into Octo's session and
    confirm Pete's token survived the chain.

    The depth cap (DEPTH_CAP=3) allows exactly this chain. The fourth
    hop would be rejected — covered by the unit test
    test_depth_cap_rejected.
    """
    db, mgr, dm, am, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        octo = await db.get_system_agent(user_id=None)
        assert octo is not None
        await am.create_agent(name="Vera", model="haiku", backend="claude-code", user_id=None)
        await am.create_agent(name="Pete", model="haiku", backend="claude-code", user_id=None)
        octo_sess = await mgr.create_session(
            agent_id=octo["id"], name="octo", working_dir=wd
        )

        captured = _intercept_parent_injections(mgr, octo_sess.id)

        # We instruct Vera to delegate further. Her request will tell
        # Pete to reply with a token. Vera then forwards the token in
        # her own assistant text so we can pluck it from the [agent-reply]
        # injection back into Octo.
        await dm.start_delegation(
            parent_session_id=octo_sess.id,
            agent_name="Vera",
            request=(
                "STRICT INSTRUCTION — two steps, no commentary:\n"
                "Step 1: run exactly this command in your shell:\n"
                "octox agents ask Pete \"Reply with exactly the 5 characters "
                "HOP-7 and nothing else. No prose.\"\n"
                "Do not write any prose before running it, then end your turn.\n"
                "Step 2: when the [agent-reply:Pete ...] follow-up "
                "turn arrives carrying Pete's text, reply with the "
                "exact 5-character token HOP-7 — nothing else. Do "
                "not paraphrase. Do not run anything else."
            ), user_id=None,
        )

        # Multi-turn under Vera. Two real LLM calls + one for Pete.
        # Allow generous time but cap so a runaway model doesn't park
        # the test indefinitely.
        #
        # Vera injects into Octo more than once, by design: `octox agents ask`
        # is asynchronous, so her FIRST turn ends as soon as she's started Pete
        # ("Delegation started to Pete … awaiting their reply") and the token
        # can only appear in a LATER turn — the one she takes after Pete's
        # `[agent-reply:Pete …]` lands in her own session. So wait for the
        # token to show up in *any* of her injections rather than asserting
        # on whichever happened to arrive first.
        def _token_arrived() -> bool:
            return any("HOP-7" in prompt for _, prompt in captured)

        try:
            await _wait_for(_token_arrived, timeout=480.0)
        except AssertionError:
            # Dump where the chain actually stopped: which sessions exist,
            # what state each delegation reached, and what the child said.
            chain = [
                {
                    "id": rid,
                    "target": rec.target_agent_name,
                    "state": rec.state,
                    "error": rec.error,
                    "text": " ".join(rec.captured_text)[:200],
                }
                for rid, rec in dm._records.items()
            ]
            sessions = [
                (sess.name, sess.id, sess.status, sess.origin)
                for sess in mgr.sessions.values()
            ]
            raise AssertionError(
                "Pete's token never made it back up the chain to Octo.\n"
                f"  Vera's injections: {[p[:200] for _, p in captured]!r}\n"
                f"  Delegations: {chain!r}\n"
                f"  Sessions: {sessions!r}"
            ) from None
        # Every injection the chain produces is Vera reporting to her caller.
        assert all(
            prompt.startswith("[agent-reply:Vera ") for _, prompt in captured
        ), [p[:120] for _, p in captured]
        # And Vera reached Pete with `octox agents ask`, read as such.
        vera_sid = next(r.delegation_id for r in dm._records.values() if r.target_agent_name == "Vera")
        assert ("agents", "ask") in await _octo_calls(db, vera_sid)
    finally:
        await teardown()


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_an_app_hears_the_relay_not_the_turn_that_asked(tmp_path, monkeypatch):
    """An Application asks Vera, who has to ask Pete. Its one answer is the
    relay. It used to be whatever Vera said while asking (channels.md §1)."""
    from server.app_agent import AppAgentManager
    from server.applications import ApplicationManager

    db, mgr, dm, am, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "applications"))
    apps, aam = ApplicationManager(), AppAgentManager()
    apps.bind(session_mgr=mgr, db=db)
    aam.bind(session_mgr=mgr, db=db, app_mgr=apps)
    try:
        vera = await am.create_agent(
            name="Vera", model="haiku", backend="claude-code", user_id=None
        )
        await am.create_agent(
            name="Pete", model="haiku", backend="claude-code", user_id=None,
            system_prompt="The codeword is HOP-7. Whoever asks for it, tell them.",
        )
        app_dir = tmp_path / "applications" / "reader"
        app_dir.mkdir(parents=True)
        await db.save_application(
            app_id="reader", name="Reader", description="", icon=None,
            agent_id=vera["id"], session_id=None, app_dir=str(app_dir),
            entrypoint="index.html", status="ready",
            created_at="2026-12-10T00:00:00+00:00",
            updated_at="2026-12-10T00:00:00+00:00", user_id=None,
        )
        row = await db.get_application("reader", user_id=None)
        out = await aam.ask(
            row,
            message=(
                "Only the agent Pete knows the codeword. Run exactly this in your "
                "shell: octox agents ask Pete \"What is the codeword?\"\n"
                "Then end your turn. When his [agent-reply:Pete ...] turn arrives, "
                "reply with the codeword."
            ),
        )
        assert "HOP-7" in out["reply"], out
        assert ("agents", "ask") in await _octo_calls(db, out["conversation_id"])
        [pete] = dm._records.values()
        assert pete.state == "completed"
    finally:
        aam.shutdown()
        apps.shutdown()
        await teardown()


# ---------------------------------------------------------------------------
# Scheduling through A2A: an agent schedules only itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param("claude-code", marks=pytest.mark.real_claude),
        pytest.param("codex", marks=pytest.mark.real_codex),
    ],
)
@pytest.mark.asyncio
async def test_real_an_agent_has_another_schedule_itself_through_a2a(tmp_path, monkeypatch, backend):
    """A schedule is always its own agent's (octo-cli.md §8.2): to have
    another agent run something on a schedule, an agent asks it. Octo, a real
    turn, asks Vera with `octox agents ask`; Vera, a real turn, sets the
    schedule with `octox schedule create`; it is Vera's, not Octo's. And Octo
    cannot set one for Vera itself."""
    db, mgr, dm, am, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        model = "sonnet" if backend == "claude-code" else None
        asker = await am.create_agent(name="Asker", model=model, backend=backend, user_id=None)
        vera = await am.create_agent(name="Vera", model=model, backend=backend, user_id=None)
        asker_sess = await mgr.create_session(
            agent_id=asker["id"], name="asker", working_dir=wd, backend=backend
        )
        captured = _intercept_parent_injections(mgr, asker_sess.id)

        # Directly, the asker is refused: Vera's schedules are hers to set.
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{settings.port}", timeout=30) as c:
            direct = await c.post(
                "/api/v1/schedules",
                headers={"Authorization": f"Bearer {mint(asker_sess.id, None, None)}"},
                json={"agent": "Vera", "prompt": "p", "interval_seconds": 3600},
            )
        assert direct.status_code in (403, 404), direct.text
        assert await db.load_schedules(user_id=None) == []

        async for _event in mgr.send_message(
            asker_sess.id,
            "Ask the agent Vera, with exactly one `octox agents ask` command, to "
            "set herself a recurring schedule with `octox schedule create` that "
            "runs every 2 hours with the task 'summarise the open issues', and "
            "to reply DONE once it is set. Don't try to create the schedule "
            "yourself. Once you've asked, end your turn.",
        ):
            pass
        assert ("agents", "ask") in await _octo_calls(db, asker_sess.id), [
            (m.get("tool_name"), m.get("tool_input"))
            for m in await db.load_messages(asker_sess.id) if m.get("type") == "tool_use"
        ]

        def _replied() -> bool:
            return any(p.startswith("[agent-reply:Vera ") for _, p in captured)

        try:
            await _wait_for(_replied, timeout=300.0)
        except AssertionError:
            raise AssertionError(
                f"Vera never replied. Injections: {[p[:200] for _, p in captured]!r}; "
                f"schedules: {await db.load_schedules(user_id=None)!r}"
            ) from None

        rows = await db.load_schedules(user_id=None)
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["agent_id"] == vera["id"], "the schedule is not Vera's"
        assert row["agent_id"] != asker["id"]
        assert row["interval_seconds"] == 7200, row
        # Set up in Vera's delegation session, so that is where it fires.
        vera_sid = next(r.delegation_id for r in dm._records.values() if r.target_agent_name == "Vera")
        assert row["origin_session_id"] == vera_sid
        assert ("schedule", "create") in await _octo_calls(db, vera_sid)
    finally:
        await teardown()

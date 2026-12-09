"""What a failed turn is, and what the user is told (docs/plans/harness-errors.md).

Each case here is a failure that happened on the live install and was handled
wrongly: a permanent 400 retried as "transient" because a log line said
"stream disconnected", a turn that failed six times with nothing on screen, a
credential left flagged after it had started working again, a working Codex
sign-in marked dead because a Claude turn had been handed it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.config import settings
from server.crypto import encrypt
from server.harness import HarnessEvent, get_harness
from server.harness.claude_code import ClaudeEventParser

from .test_session_manager import FakeRunBase, manager  # noqa: F401 - fixture

# The verbatim terminal error of the 2026-10-18 Codex outage (SRE item 14).
CODEX_MODEL_GONE = (
    "unexpected status 400 Bad Request: {\"detail\":\"The 'gpt-5.5' model is not "
    "supported when using Codex with a ChatGPT account.\"}"
)


class _Attempt(FakeRunBase):
    """One scripted CLI invocation: its events, its stderr, the prompt it got."""

    def __init__(self, events, stderr_text="", reusable=False):
        self._events = list(events)
        self.stderr_text = stderr_text
        self.reusable = reusable
        self.started_with: str | None = None

    async def start(self, prompt, working_dir=None, resume_id=None, **kwargs):
        self.started_with = prompt

    def stream(self):
        async def _gen():
            for e in self._events:
                yield e
        return _gen()

    async def stop(self):
        pass


def _script(monkeypatch, manager, attempts):  # noqa: F811 - the fixture
    """Hand `_run_backend` these attempts in order; fail loudly on one more."""
    it = iter(attempts)
    used: list[_Attempt] = []

    def factory(*a, **k):
        nxt = next(it)
        used.append(nxt)
        return nxt

    monkeypatch.setattr(manager, "_make_run", factory)
    monkeypatch.setattr(type(manager), "_TRANSIENT_RETRY_BASE_DELAY", 0.0)
    return used


async def _session(manager, backend="codex", credential_id=None, name="S"):  # noqa: F811
    agent = await manager.db.get_system_agent(user_id=None)
    return await manager.create_session(
        agent["id"], name, None, backend=backend, credential_id=credential_id
    )


async def _run(manager, session, prompt="hi") -> list[dict[str, Any]]:  # noqa: F811
    return [e async for e in manager._run_backend(session, prompt)]


def _codes(events) -> list[str]:
    return [e["code"] for e in events if e.get("code")]


# ------------------------------------------------------------ the terminal event


@pytest.mark.asyncio
async def test_a_reconnect_notice_the_turn_survived_is_not_a_failure(manager, monkeypatch):  # noqa: F811
    """Codex emits `error` for a dropped stream it then recovers from. The turn
    completing afterwards is a success: nothing retried, nothing surfaced."""
    session = await _session(manager)
    used = _script(monkeypatch, manager, [_Attempt([
        HarnessEvent(type="error", is_error=True,
                     content="stream disconnected before completion; retrying 1/5"),
        HarnessEvent(type="text", content="the answer"),
        HarnessEvent(type="result", session_id="t1"),
    ])])
    events = await _run(manager, session)
    assert len(used) == 1
    assert _codes(events) == []
    assert any(e["type"] == "assistant_text" for e in events)


@pytest.mark.asyncio
async def test_a_permanent_400_is_not_retried_whatever_the_log_says(manager, monkeypatch):  # noqa: F811
    """The 2026-10-18 outage: a 400 model_not_found, retried twice as
    "transient" because a models-refresh line on stderr said "stream
    disconnected", and blamed on the provider. One attempt, and the
    provider's own words on screen."""
    session = await _session(manager)
    used = _script(monkeypatch, manager, [_Attempt(
        [
            HarnessEvent(type="error", is_error=True,
                         content="stream disconnected before completion"),
            HarnessEvent(type="result", is_error=True, content=CODEX_MODEL_GONE),
        ],
        stderr_text="WARN codex_core::models: failed to refresh models: stream disconnected",
    )])
    events = await _run(manager, session)
    assert len(used) == 1
    assert _codes(events) == ["provider_rejected"]
    assert "is not supported" in events[-1]["message"]


@pytest.mark.asyncio
async def test_a_transient_phrase_on_stderr_does_not_make_a_failure_transient(manager, monkeypatch):  # noqa: F811
    session = await _session(manager)
    used = _script(monkeypatch, manager, [_Attempt(
        [HarnessEvent(type="result", is_error=True, content="Turn failed: tool crashed")],
        stderr_text="mcp: request timed out (retrying)",
    )])
    events = await _run(manager, session)
    assert len(used) == 1
    assert _codes(events) == ["turn_failed"]
    assert "tool crashed" in events[-1]["message"]


@pytest.mark.asyncio
async def test_with_no_terminal_event_stderr_is_the_failure(manager, monkeypatch):  # noqa: F811
    """A CLI that died without a result has said nothing else; its stderr is
    what it died of, and a dropped connection there is still retried."""
    session = await _session(manager)
    used = _script(monkeypatch, manager, [
        _Attempt([], stderr_text="Error: connection reset by peer"),
        _Attempt([HarnessEvent(type="text", content="ok"),
                  HarnessEvent(type="result", session_id="t1")]),
    ])
    events = await _run(manager, session)
    assert len(used) == 2 and used[1].started_with == "hi"
    assert _codes(events) == ["transient_retry"]


@pytest.mark.asyncio
async def test_a_genuinely_transient_terminal_error_is_still_retried(manager, monkeypatch):  # noqa: F811
    session = await _session(manager, backend="claude-code")
    used = _script(monkeypatch, manager, [
        _Attempt([HarnessEvent(type="result", is_error=True, content="API Error: 529 Overloaded")]),
        _Attempt([HarnessEvent(type="result", session_id="c1")]),
    ])
    events = await _run(manager, session)
    assert len(used) == 2
    assert _codes(events) == ["transient_retry"]


# ---------------------------------------------------- what the user is told


@pytest.mark.asyncio
async def test_an_unclassified_failure_is_said_out_loud(manager, monkeypatch):  # noqa: F811
    """2026-11-15: six messages in a row ended with only a result row — no
    reply, no error — and the user waited seventy minutes."""
    session = await _session(manager)
    _script(monkeypatch, manager, [_Attempt([
        HarnessEvent(type="result", is_error=True, content="Codex could not start the turn: quota"),
    ])])
    events = await _run(manager, session)
    failed = [e for e in events if e.get("code") == "turn_failed"]
    assert len(failed) == 1
    assert "Codex could not start the turn: quota" in failed[0]["message"]
    rows = await manager.db.load_messages(session.id)
    assert any(r["type"] == "error" and "quota" in (r["content"] or "") for r in rows), (
        "the error must survive a reload, not just flash past"
    )


@pytest.mark.asyncio
async def test_a_failure_with_nothing_said_still_says_something(manager, monkeypatch):  # noqa: F811
    session = await _session(manager)
    _script(monkeypatch, manager, [_Attempt([])])
    events = await _run(manager, session)
    assert _codes(events) == ["turn_failed"]
    assert "exited without saying why" in events[-1]["message"]


@pytest.mark.asyncio
async def test_exhausted_retries_carry_the_providers_words(manager, monkeypatch):  # noqa: F811
    session = await _session(manager, backend="claude-code")
    _script(monkeypatch, manager, [
        _Attempt([HarnessEvent(type="result", is_error=True,
                               content="API Error: 503 upstream connect error")])
        for _ in range(3)
    ])
    events = await _run(manager, session)
    exhausted = [e for e in events if e.get("code") == "transient_exhausted"]
    assert len(exhausted) == 1
    assert "upstream connect error" in exhausted[0]["message"]


@pytest.mark.asyncio
async def test_every_failure_reaches_the_monitor_with_its_words(manager, monkeypatch):  # noqa: F811
    """A week of Codex failures was undiagnosable because only the generic
    message was kept (SRE item 12)."""
    from server.sessions import turns

    recorded: list[Any] = []
    monkeypatch.setattr(turns._monitor, "record", recorded.append)
    session = await _session(manager)
    _script(monkeypatch, manager, [_Attempt([
        HarnessEvent(type="result", is_error=True, content=CODEX_MODEL_GONE),
    ])])
    await _run(manager, session)
    failures = [e for e in recorded if e.kind == "turn_failure"]
    assert len(failures) == 1
    assert failures[0].error_code == "provider_rejected"
    assert "gpt-5.5" in failures[0].detail["provider"]


# --------------------------------------------------------------- credentials


async def _credential(manager, backend, *, flagged=False, cid=None):  # noqa: F811
    cid = cid or f"cred-{backend}"
    await manager.db.save_credential(
        credential_id=cid, backend=backend, label="Bound",
        auth_type="api_key" if backend == "claude-code" else "oauth",
        secret_encrypted=encrypt("sk-ant-x", settings.auth_token),
        created_at=datetime.now(UTC).isoformat(), user_id=None,
    )
    if flagged:
        await manager.db.update_credential(
            cid, status="needs_reconnect", needs_reconnect=True,
            last_refresh_error_code="invalid_credentials",
        )
    return cid


@pytest.mark.asyncio
async def test_a_flagged_credential_that_works_is_unflagged(manager, monkeypatch, tmp_path):  # noqa: F811
    """codex-gpt stayed flagged after the user had signed in again and turns
    were running on it fine (SRE item 14c). A directory-backed credential is
    used while flagged, so its next good turn clears it."""
    monkeypatch.setattr(settings, "codex_home_dir", str(tmp_path / "codex"))
    cid = await _credential(manager, "codex", flagged=True)
    (tmp_path / "codex" / cid).mkdir(parents=True)
    (tmp_path / "codex" / cid / "auth.json").write_text("{}")
    frames: list[dict] = []

    async def listen(msg):
        frames.append(msg)

    manager.on_broadcast("test-listener", listen)
    session = await _session(manager, credential_id=cid)
    _script(monkeypatch, manager, [_Attempt([HarnessEvent(type="result", session_id="t")])])
    await _run(manager, session)

    row = await manager.db.get_credential(cid, user_id=None)
    assert row["needs_reconnect"] is False
    assert row["last_refresh_error_code"] is None
    assert any(f.get("type") == "credential_updated" for f in frames)


@pytest.mark.asyncio
async def test_a_failed_turn_does_not_unflag_anything(manager, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(settings, "codex_home_dir", str(tmp_path / "codex"))
    cid = await _credential(manager, "codex", flagged=True)
    (tmp_path / "codex" / cid).mkdir(parents=True)
    (tmp_path / "codex" / cid / "auth.json").write_text("{}")
    session = await _session(manager, credential_id=cid)
    _script(monkeypatch, manager, [_Attempt([
        HarnessEvent(type="result", is_error=True, content="Turn failed"),
    ])])
    await _run(manager, session)
    assert (await manager.db.get_credential(cid, user_id=None))["needs_reconnect"] is True


@pytest.mark.asyncio
async def test_a_credential_for_another_backend_is_not_marked_dead(manager, monkeypatch):  # noqa: F811
    """SRE item 17: a Claude turn was handed the agent's Codex credential, the
    Claude CLI said "Invalid API key", and the Codex sign-in — which was fine —
    was flagged and taken out of use."""
    cid = await _credential(manager, "codex")
    session = await _session(manager, backend="claude-code")
    # Bound after creation, the way an agent's backend switch strands it.
    session.credential_id = cid
    _script(monkeypatch, manager, [_Attempt(
        [HarnessEvent(type="result", is_error=True, content="Invalid API key · Please run /login")],
    )])
    events = await _run(manager, session)
    assert "auth_expired" in _codes(events)
    assert (await manager.db.get_credential(cid, user_id=None))["needs_reconnect"] is False


@pytest.mark.asyncio
async def test_the_auth_prompt_carries_the_providers_words(manager, monkeypatch):  # noqa: F811
    cid = await _credential(manager, "claude-code")
    session = await _session(manager, backend="claude-code", credential_id=cid)
    _script(monkeypatch, manager, [_Attempt(
        [HarnessEvent(type="result", is_error=True,
                      content="API Error: 401 OAuth access token has been revoked")],
    )])
    events = await _run(manager, session)
    auth = [e for e in events if e.get("code") == "auth_expired"]
    assert auth and "has been revoked" in auth[0]["message"]
    assert (await manager.db.get_credential(cid, user_id=None))["needs_reconnect"] is True


_CODEX_401 = (
    "unexpected status 401 Unauthorized: Missing bearer or basic authentication "
    "in header, url: https://api.openai.com/v1/responses"
)


@pytest.mark.asyncio
async def test_a_conversation_left_on_its_old_backend_says_so(manager, monkeypatch):  # noqa: F811
    """harness-errors.md §4.1, the incident: Vera moved to Antigravity, her
    Codex conversation ran Codex on no credential, and was told its sign-in
    "has expired". It never had one; its agent had moved on."""
    agent = await manager.db.get_system_agent(user_id=None)
    assert (agent.get("backend") or "claude-code") != "codex"
    session = await _session(manager, backend="codex")
    _script(monkeypatch, manager, [_Attempt([
        HarnessEvent(type="result", is_error=True, content=_CODEX_401),
    ])])
    events = await _run(manager, session)
    [auth] = [e for e in events if e.get("code") == "auth_expired"]
    assert "This conversation runs on Codex" in auth["message"]
    assert f"{agent['name']} now uses Claude Code" in auth["message"]
    assert "header" in auth["message"] and "new conversation" in auth["message"]
    assert "expired" not in auth["message"].split("What it said")[0]


@pytest.mark.asyncio
async def test_no_credential_anywhere_says_where_to_set_one(manager, monkeypatch):  # noqa: F811
    session = await _session(manager, backend="claude-code")
    _script(monkeypatch, manager, [_Attempt([
        HarnessEvent(type="result", is_error=True, content="Invalid API key · Please run /login"),
    ])])
    events = await _run(manager, session)
    [auth] = [e for e in events if e.get("code") == "auth_expired"]
    assert "No Claude Code credential is set on this conversation or its agent" in auth["message"]
    assert "Harness" in auth["message"]


# ------------------------------------------------------------- the harnesses


def test_claude_puts_a_failing_results_text_on_the_event():
    parser = ClaudeEventParser()
    out = parser.parse({
        "type": "result", "subtype": "success", "is_error": True,
        "result": "API Error: 400 {\"type\":\"error\",\"error\":{\"type\":\"invalid_request_error\"}}",
    })
    (event,) = out.events
    assert event.is_error and event.content.startswith("API Error: 400")
    out = parser.parse({
        "type": "result", "subtype": "error_during_execution", "is_error": True,
        "errors": ["No conversation found with session ID: x"],
    })
    assert out.events[0].content == "No conversation found with session ID: x"
    ok = parser.parse({"type": "result", "subtype": "success", "is_error": False, "result": "hi"})
    assert ok.events[0].content is None, "a successful result's text is the reply, not an error"


@pytest.mark.parametrize(
    "backend, text, permanent",
    [
        ("codex", CODEX_MODEL_GONE, True),
        ("codex", "unexpected status 404 Not Found: model_not_found", True),
        ("codex", "stream disconnected before completion", False),
        ("codex", "unexpected status 401 Unauthorized", False),
        ("claude-code", "API Error: 400 {\"error\":{\"type\":\"invalid_request_error\"}}", True),
        ("claude-code", "API Error: 404 {\"type\":\"not_found_error\"}", True),
        ("claude-code", "API Error: 529 Overloaded", False),
        ("claude-code", "API Error: 401 Invalid authentication credentials", False),
    ],
)
def test_permanent_errors_per_backend(backend, text, permanent):
    harness = get_harness(backend)
    assert harness.is_permanent_error(text) is permanent
    if permanent:
        assert not harness.is_transient_error(text), "a permanent error must not also read as transient"

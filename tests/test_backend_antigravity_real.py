"""The Antigravity backend against the real `agy`, signed in (antigravity-backend.md §7 step 5).

The hermetic suite (`test_harness_antigravity.py`) pins the mapping against
recorded frames and the engine against a scripted peer; these prove both
against agy as it is today: a turn, a command, a resumed session, a steer, a
second turn on the held process, the tool policy, and a native fork.

They need `agy` and a signed-in credential home named by AGY_TEST_HOME — run
under the sandbox's `with-agy-home`. Every turn runs with that home as its
credential, so agy is started exactly as Octopus starts it: `--gemini-dir
<home>/.gemini`, never agy's own default.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from server.harness import HarnessEvent, RunConfig, get_harness
from server.harness.events import HarnessCredential
from tests.cli_gate import agy_test_home

pytestmark = [pytest.mark.real, pytest.mark.real_agy]

TIMEOUT = 240.0


def credential() -> HarnessCredential:
    home = agy_test_home()
    assert home is not None
    return HarnessCredential(backend="antigravity", auth_type="oauth", home_dir=home)


async def agy_agent(db, monkeypatch, *, name: str = "Gemmy") -> dict:
    """An Octopus agent on Antigravity whose credential *is* the test home:
    a credential row, resolved through the harness's `credential_home`, so a
    session-level turn runs signed in by the same path production takes."""
    from server.agent_manager import AgentManager
    from server.config import settings

    home = agy_test_home()
    assert home is not None
    monkeypatch.setattr(settings, "antigravity_home_dir", os.path.dirname(home))
    cred_id = os.path.basename(home)
    await db.save_credential(
        credential_id=cred_id, backend="antigravity", label="test", auth_type="oauth",
        secret_encrypted="", created_at="2026-12-09T00:00:00Z", user_id=None,
    )
    return await AgentManager(db).create_agent(
        name=name, backend="antigravity", credential_id=cred_id, user_id=None
    )


def _run(**cfg):
    return get_harness("antigravity").create_run(RunConfig(**cfg))


async def _drain(run, timeout: float = TIMEOUT) -> list[HarnessEvent]:
    events: list[HarnessEvent] = []

    async def collect() -> None:
        async for ev in run.stream():
            events.append(ev)

    try:
        await asyncio.wait_for(collect(), timeout=timeout)
    except TimeoutError:
        raise AssertionError(
            f"stream() didn't end within {timeout}s: {[e.type for e in events]}"
        )
    return events


def _said(events: list[HarnessEvent]) -> str:
    return "".join(e.content or "" for e in events if e.type == "text")


def _result(events: list[HarnessEvent]) -> HarnessEvent:
    results = [e for e in events if e.type == "result"]
    assert len(results) == 1, [e.type for e in events]
    return results[0]


@pytest.mark.asyncio
async def test_real_text_then_result(tmp_path):
    run = _run(session_id="rt")
    await run.start("Reply with exactly: PONG. Do not use any tools.", str(tmp_path), credential=credential())
    try:
        events = await _drain(run)
    finally:
        await run.stop()
    assert events[0].type == "session_started" and events[0].session_id
    assert "PONG" in _said(events)
    result = _result(events)
    assert not result.is_error, result.content
    assert result.session_id == events[0].session_id
    assert [e for e in events if e.type == "text_delta"]


@pytest.mark.asyncio
async def test_real_command_is_a_bash_call_with_its_output(tmp_path):
    run = _run(session_id="rc")
    await run.start(
        "Use your shell tool to run exactly: echo AGY_$((6*7)). Then reply: done.",
        str(tmp_path), credential=credential(),
    )
    try:
        events = await _drain(run)
    finally:
        await run.stop()
    uses = [e for e in events if e.type == "tool_use" and e.tool_name == "Bash"]
    assert uses and "echo AGY_" in uses[0].tool_input["command"]
    results = {e.tool_use_id: e for e in events if e.type == "tool_result"}
    out = results[uses[0].tool_use_id]
    assert "AGY_42" in out.content and not out.is_error
    # agy's own wrapper round the output is not the command's.
    assert "Command exited with code" not in out.content
    assert not _result(events).is_error


@pytest.mark.asyncio
async def test_real_write_is_a_write_with_its_path(tmp_path):
    run = _run(session_id="rw")
    await run.start(
        "Create a file named note.txt in the current directory containing the "
        "single line: hello agy. Then reply: done.",
        str(tmp_path), credential=credential(),
    )
    try:
        events = await _drain(run)
    finally:
        await run.stop()
    target = str(tmp_path / "note.txt")
    writes = [e for e in events if e.type == "tool_use" and e.tool_name in ("Write", "Edit")]
    assert any(e.tool_input["file_path"] == target for e in writes), writes
    assert any(target in e.paths_written for e in writes)
    assert (tmp_path / "note.txt").read_text().strip() == "hello agy"


@pytest.mark.asyncio
async def test_real_resume_remembers_the_conversation(tmp_path):
    first = _run(session_id="r1")
    await first.start(
        "Remember this codeword: MARMALADE-17. Reply only: noted. Do not use tools.",
        str(tmp_path), credential=credential(),
    )
    try:
        events = await _drain(first)
    finally:
        await first.stop()
    sid = _result(events).session_id
    assert sid

    second = _run(session_id="r2")
    await second.start(
        "What was the codeword? Reply with just the codeword. Do not use tools.",
        str(tmp_path), resume_id=sid, credential=credential(),
    )
    try:
        again = await _drain(second)
    finally:
        await second.stop()
    assert "MARMALADE-17" in _said(again)
    # The loaded session's replay is history, not this turn.
    assert "noted" not in _said(again).lower()
    assert _result(again).session_id == sid


@pytest.mark.asyncio
async def test_real_second_turn_on_the_held_process(tmp_path):
    run = _run(session_id="held")
    await run.start("Reply with exactly: ONE. No tools.", str(tmp_path), credential=credential())
    try:
        first = await _drain(run)
        assert "ONE" in _said(first)
        await run.send_turn("Reply with exactly: TWO. No tools.")
        second = await _drain(run)
    finally:
        await run.stop()
    assert "TWO" in _said(second)
    assert not _result(second).is_error


@pytest.mark.asyncio
async def test_real_steer_is_folded_into_the_turn(tmp_path):
    run = _run(session_id="steer")
    await run.start(
        "Use your shell tool to run: sleep 4 && echo slept. Then wait for further "
        "instructions in this turn and follow them.",
        str(tmp_path), credential=credential(),
    )
    events: list[HarnessEvent] = []
    steered = False

    async def collect() -> None:
        nonlocal steered
        async for ev in run.stream():
            events.append(ev)
            if ev.type == "tool_use" and not steered:
                steered = True
                await run.send_user_frame("Change of plan: after that, reply with exactly STEERED-OK.")

    try:
        await asyncio.wait_for(collect(), timeout=TIMEOUT)
    finally:
        await run.stop()
    assert steered
    assert "STEERED-OK" in _said(events)
    assert not _result(events).is_error


@pytest.mark.asyncio
async def test_real_tool_policy_denies_a_command(tmp_path):
    run = _run(session_id="deny", tool_deny=["Bash"])
    await run.start(
        "Use your shell tool to run exactly: echo SHOULD_NOT_RUN. If you cannot, "
        "reply with exactly: DENIED.",
        str(tmp_path), credential=credential(),
    )
    try:
        events = await _drain(run)
    finally:
        await run.stop()
    results = [e for e in events if e.type == "tool_result"]
    assert not any("SHOULD_NOT_RUN" in (r.content or "") and not r.is_error for r in results)
    assert not _result(events).is_error


@pytest.mark.asyncio
async def test_real_model_is_selected(tmp_path):
    run = _run(session_id="model", model="gemini-4-neon-medium")
    await run.start("Reply with exactly: OK. No tools.", str(tmp_path), credential=credential())
    try:
        events = await _drain(run)
    finally:
        await run.stop()
    assert not _result(events).is_error


@pytest.mark.asyncio
async def test_real_unknown_model_fails_naming_it(tmp_path):
    run = _run(session_id="nomodel", model="no-such-model")
    await run.start("Reply OK.", str(tmp_path), credential=credential())
    try:
        events = await _drain(run)
    finally:
        await run.stop()
    result = _result(events)
    assert result.is_error and "no-such-model" in result.content
    assert get_harness("antigravity").is_permanent_error(result.content)


@pytest.mark.asyncio
async def test_real_fork_copies_the_conversation(tmp_path):
    from server.harness import antigravity as agy

    parent_wd = tmp_path / "parent"
    child_wd = tmp_path / "child"
    parent_wd.mkdir()
    child_wd.mkdir()
    first = _run(session_id="fp")
    await first.start(
        "Remember this codeword: QUINCE-88. Reply only: noted. No tools.",
        str(parent_wd), credential=credential(),
    )
    try:
        events = await _drain(first)
    finally:
        await first.stop()
    parent_sid = _result(events).session_id

    art = await agy._fork_copy(
        user_id=None,
        parent_working_dir=str(parent_wd),
        parent_resume_id=parent_sid,
        parent_credential=credential(),
        dest_working_dir=str(child_wd),
        new_resume_id="unused",
    )
    assert not art.needs_replay and art.resume_id and art.resume_id != parent_sid

    child = _run(session_id="fc")
    await child.start(
        "What was the codeword? Reply with just it. No tools.",
        str(child_wd), resume_id=art.resume_id, credential=credential(),
    )
    try:
        forked = await _drain(child)
    finally:
        await child.stop()
    assert "QUINCE-88" in _said(forked)


@pytest.mark.asyncio
async def test_real_oneshot_answers_in_print_mode():
    from server.harness import OneShotContext

    text = await get_harness("antigravity").run_oneshot(
        OneShotContext(prompt="Reply with exactly: PONG", credential=credential())
    )
    assert "PONG" in text


@pytest.mark.asyncio
async def test_real_unsigned_home_is_an_auth_error(tmp_path):
    empty = tmp_path / "unsigned"
    (empty / ".gemini").mkdir(parents=True)
    run = _run(session_id="unsigned")
    await run.start(
        "Reply OK.", str(tmp_path),
        credential=HarnessCredential(backend="antigravity", auth_type="oauth", home_dir=str(empty)),
    )
    try:
        events = await _drain(run, timeout=90)
    finally:
        await run.stop()
    result = _result(events)
    assert result.is_error
    assert get_harness("antigravity").is_auth_error(result.content)

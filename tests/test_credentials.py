"""Tests for the crypto helper + credential DB methods."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from server.crypto import decrypt, encrypt
from server.database import Database

# ---------------------------------------------------------------------------
# crypto
# ---------------------------------------------------------------------------


def test_roundtrip():
    secret = "octopus-token"
    enc = encrypt("sk-ant-12345", secret)
    assert enc != "sk-ant-12345"
    assert decrypt(enc, secret) == "sk-ant-12345"


def test_wrong_key_raises():
    enc = encrypt("plaintext", "key-one")
    with pytest.raises(ValueError):
        decrypt(enc, "key-two")


def test_different_inputs_produce_different_ciphertexts():
    # Fernet bundles a random IV — same input + same key produces different
    # ciphertexts each call. We test by encrypting twice.
    enc_a = encrypt("same", "k")
    enc_b = encrypt("same", "k")
    assert enc_a != enc_b
    assert decrypt(enc_a, "k") == decrypt(enc_b, "k") == "same"


# ---------------------------------------------------------------------------
# database
# ---------------------------------------------------------------------------


@pytest.fixture
async def db():
    d = Database(":memory:")
    await d.initialize()
    yield d
    await d.close()


@pytest.mark.asyncio
async def test_save_and_load_credential(db):
    now = datetime.now(UTC).isoformat()
    await db.save_credential(
        credential_id="c-1",
        backend="claude-code",
        label="Personal",
        auth_type="api_key",
        secret_encrypted=encrypt("sk-secret", "auth"),
        created_at=now, user_id=None,
    )
    rows = await db.load_credentials(user_id=None)
    assert len(rows) == 1
    assert rows[0]["id"] == "c-1"
    assert rows[0]["backend"] == "claude-code"
    assert rows[0]["label"] == "Personal"
    # Decryptable
    assert decrypt(rows[0]["secret_encrypted"], "auth") == "sk-secret"


@pytest.mark.asyncio
async def test_get_credential_returns_none_for_unknown(db):
    assert await db.get_credential("nope", user_id=None) is None


@pytest.mark.asyncio
async def test_update_credential_label_and_secret(db):
    now = datetime.now(UTC).isoformat()
    await db.save_credential(
        "c-2", "claude-code", "Old", "api_key", encrypt("old", "k"), now, user_id=None
    )
    await db.update_credential(
        "c-2", label="New", secret_encrypted=encrypt("new", "k")
    )
    row = await db.get_credential("c-2", user_id=None)
    assert row is not None
    assert row["label"] == "New"
    assert decrypt(row["secret_encrypted"], "k") == "new"


@pytest.mark.asyncio
async def test_update_credential_partial_keeps_other_fields(db):
    """Only `label` changes — secret should stay the same."""
    now = datetime.now(UTC).isoformat()
    await db.save_credential(
        "c-3", "claude-code", "L", "api_key", encrypt("kept", "k"), now, user_id=None
    )
    await db.update_credential("c-3", label="Renamed")
    row = await db.get_credential("c-3", user_id=None)
    assert row["label"] == "Renamed"
    assert decrypt(row["secret_encrypted"], "k") == "kept"


@pytest.mark.asyncio
async def test_delete_credential(db):
    now = datetime.now(UTC).isoformat()
    await db.save_credential(
        "c-4", "codex", "L", "api_key", encrypt("x", "k"), now, user_id=None
    )
    assert await db.delete_credential("c-4") is True
    assert await db.delete_credential("c-4") is False
    assert await db.get_credential("c-4", user_id=None) is None


# ---------------------------------------------------------------------------
# Storage split (Steal Plan B-4 / B-5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_writes_to_credential_secrets_table(db):
    now = datetime.now(UTC).isoformat()
    enc = encrypt("split-secret", "k")
    await db.save_credential("c-split", "claude-code", "L", "api_key", enc, now, user_id=None)

    cursor = await db.conn.execute(
        "SELECT secret_encrypted FROM credential_secrets WHERE credential_id = ?",
        ("c-split",),
    )
    row = await cursor.fetchone()
    assert row is not None
    assert decrypt(row[0], "k") == "split-secret"


@pytest.mark.asyncio
async def test_load_prefers_split_secret_over_legacy_column(db):
    """get_credential reads from credential_secrets via JOIN; if a future
    rotation only updates the split table, the read should still surface
    the fresh value."""
    now = datetime.now(UTC).isoformat()
    await db.save_credential(
        "c-rot", "claude-code", "L", "api_key", encrypt("first", "k"), now, user_id=None
    )
    # Simulate a split-only rotation (the legacy column stays "first").
    fresh = encrypt("second", "k")
    await db.conn.execute(
        "UPDATE credential_secrets SET secret_encrypted = ? WHERE credential_id = ?",
        (fresh, "c-rot"),
    )
    await db.conn.commit()
    row = await db.get_credential("c-rot", user_id=None)
    assert decrypt(row["secret_encrypted"], "k") == "second"


@pytest.mark.asyncio
async def test_default_metadata_fields(db):
    now = datetime.now(UTC).isoformat()
    await db.save_credential(
        "c-meta", "claude-code", "L", "api_key", encrypt("s", "k"), now, user_id=None
    )
    row = await db.get_credential("c-meta", user_id=None)
    assert row["status"] == "active"
    assert row["needs_reconnect"] is False
    assert row["token_expires_at"] is None
    assert row["last_refresh_error_code"] is None


@pytest.mark.asyncio
async def test_update_refresh_state(db):
    now = datetime.now(UTC).isoformat()
    await db.save_credential(
        "c-fail", "claude-code", "L", "oauth", encrypt("s", "k"), now, user_id=None
    )
    await db.update_credential(
        "c-fail",
        status="needs_reconnect",
        needs_reconnect=True,
        last_refresh_error_code="refresh_token_expired",
    )
    row = await db.get_credential("c-fail", user_id=None)
    assert row["status"] == "needs_reconnect"
    assert row["needs_reconnect"] is True
    assert row["last_refresh_error_code"] == "refresh_token_expired"


@pytest.mark.asyncio
async def test_delete_cascades_to_credential_secrets(db):
    now = datetime.now(UTC).isoformat()
    await db.save_credential(
        "c-del", "claude-code", "L", "api_key", encrypt("s", "k"), now, user_id=None
    )
    await db.delete_credential("c-del")
    cursor = await db.conn.execute(
        "SELECT 1 FROM credential_secrets WHERE credential_id = ?", ("c-del",)
    )
    assert await cursor.fetchone() is None


# ── which credential a session inherits from its agent ─────────────────


def test_session_inherits_its_agents_credential_for_the_same_backend():
    from server.sessions import SessionManager
    from server.sessions.base import Session

    s = Session(id="s1", name="n", working_dir="/tmp", backend="codex")
    agent = {"backend": "codex", "credential_id": "cred-codex"}
    assert SessionManager.effective_credential_id(s, agent) == "cred-codex"
    # An agent with no backend recorded is a Claude Code agent.
    s = Session(id="s2", name="n", working_dir="/tmp", backend="claude-code")
    assert SessionManager.effective_credential_id(
        s, {"backend": None, "credential_id": "cred-claude"}
    ) == "cred-claude"


def test_session_does_not_inherit_a_credential_for_another_backend():
    """The agent was switched to Codex after this Claude Code session was
    created: its Codex credential is not this session's to use."""
    from server.sessions import SessionManager
    from server.sessions.base import Session

    s = Session(id="s1", name="n", working_dir="/tmp", backend="claude-code")
    agent = {"backend": "codex", "credential_id": "cred-codex"}
    assert SessionManager.effective_credential_id(s, agent) is None
    # A credential set on the session itself is always the session's.
    s.credential_id = "cred-own"
    assert SessionManager.effective_credential_id(s, agent) == "cred-own"

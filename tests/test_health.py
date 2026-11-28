"""`/health` — what a release is verified against (deploy-pipeline.md §7.1).

Run against the real lifespan, because what it reports is whether startup
finished: a stand-in for the lifespan would make the test assert itself.
"""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from server.instance import Release, instance
from server.main import app
from tests.app_lifespan import running


async def test_ok_once_started_with_the_build_and_the_schema(tmp_path, monkeypatch):
    monkeypatch.setattr(instance, "release", Release(sha="6d6ba0b1234", release="2026-11-28-6d6ba0b"))
    async with running(tmp_path, monkeypatch) as client:
        resp = await client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["sha"] == "6d6ba0b1234"
    assert body["release"] == "2026-11-28-6d6ba0b"
    assert body["passive"] is False
    assert body["draining"] is False
    assert len(body["schema"]) == 12
    assert body["started_at"]


async def test_the_schema_fingerprint_is_the_same_for_the_same_migrations(tmp_path, monkeypatch):
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    async with running(first, monkeypatch) as client:
        a = (await client.get("/health")).json()["schema"]
    async with running(second, monkeypatch) as client:
        b = (await client.get("/health")).json()["schema"]
    assert a == b


async def test_503_before_startup_has_finished():
    """No lifespan has run: the database is not open, so the process may be
    up but it cannot serve, and a release must not be verified against it."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "starting"


async def test_503_when_the_database_does_not_answer(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as client:
        db = app.state.db

        async def broken() -> str:
            raise OSError("disk I/O error")

        monkeypatch.setattr(db, "schema_fingerprint", broken)
        resp = await client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "error"
    assert resp.json()["error"] == "database: OSError"


async def test_503_once_shutdown_has_begun(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch):
        pass
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/health")
    assert resp.status_code == 503


def test_release_json_is_what_the_image_was_built_from(tmp_path):
    path = tmp_path / "release.json"
    path.write_text(json.dumps({"sha": "abc1234def", "release": "2026-11-28-abc1234"}))
    assert Release.load(path) == Release(sha="abc1234def", release="2026-11-28-abc1234")


def test_a_checkout_reports_dev(tmp_path):
    assert Release.load(tmp_path / "absent.json") == Release(sha="dev", release="dev")


def test_a_broken_release_json_is_not_mistaken_for_a_checkout(tmp_path):
    path = tmp_path / "release.json"
    path.write_text("{not json")
    assert Release.load(path) == Release(sha="unknown", release="unknown")


@pytest.mark.parametrize("draining", [False, True])
async def test_it_says_whether_the_instance_is_draining(tmp_path, monkeypatch, draining):
    async with running(tmp_path, monkeypatch) as client:
        instance.draining_since = "2026-11-28T00:00:00+00:00" if draining else None
        body = (await client.get("/health")).json()
    assert body["draining"] is draining

"""The pages origin (mcp-apps-host.md §5): the one thing served under it is the
outer frame, to an address Octopus signed, with the policy it signed."""

from __future__ import annotations

import base64
import json

import pytest
from httpx import ASGITransport, AsyncClient

from server import pages
from server.config import settings
from server.main import app

PAGES = "https://octo-pages.example"
OCTOPUS = "https://octo.example"

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def origin(monkeypatch):
    monkeypatch.setattr(settings, "pages_origin", PAGES)


async def _get(url: str, **kw):
    async with AsyncClient(transport=ASGITransport(app=app), base_url=url) as c:
        return await c.get(url, **kw)


def _parts(url: str) -> tuple[str, dict]:
    payload, _, sig = url.split("?page=", 1)[1].partition(".")
    return sig, json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


async def test_the_frame_is_served_with_the_policy_it_was_signed_with():
    url = pages.frame_url({"connectDomains": ["https://api.lamp.example"]}, OCTOPUS)
    r = await _get(url)
    assert r.status_code == 200 and "proxy-ready" in r.text
    assert json.dumps(OCTOPUS) in r.text and '"PARENT"' not in r.text
    csp = dict(d.split(" ", 1) for d in r.headers["content-security-policy"].split("; "))
    assert csp["connect-src"] == "https://api.lamp.example"
    assert csp["frame-ancestors"] == OCTOPUS
    assert csp["default-src"] == "'none'" and csp["frame-src"] == "'none'"
    assert r.headers["cache-control"] == "no-store"


async def test_with_nothing_declared_a_page_reaches_nothing():
    csp = (await _get(pages.frame_url(None, OCTOPUS))).headers["content-security-policy"]
    assert "connect-src 'none'" in csp and "https:" not in csp.replace(OCTOPUS, "")


@pytest.mark.parametrize(
    "entry",
    [
        "api.lamp.example",                    # no scheme: would also mean http
        "http://api.lamp.example",
        "https://api.lamp.example; script-src *",
        "https://a.example 'unsafe-inline'",
        "*",
        "https://*",
        "data:",
        "javascript:alert(1)",
        42,
    ],
)
async def test_an_entry_that_is_not_a_whole_source_is_dropped(entry):
    assert pages.sources([entry]) == []


async def test_a_source_keeps_its_origin_and_nothing_else():
    assert pages.sources(["https://CDN.lamp.example/path?q", "wss://*.lamp.example:8443"]) == [
        "https://cdn.lamp.example", "wss://*.lamp.example:8443",
    ]


async def test_a_changed_address_is_not_served():
    url = pages.frame_url({"connectDomains": ["https://a.example"]}, OCTOPUS)
    sig, body = _parts(url)
    body["csp"]["connectDomains"] = ["https://evil.example"]
    forged = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
    for bad in (f"{PAGES}/?page={forged}.{sig}", f"{PAGES}/?page=", f"{PAGES}/"):
        assert (await _get(bad)).status_code == 404


async def test_an_old_address_has_to_be_asked_for_again(monkeypatch):
    url = pages.frame_url(None, OCTOPUS)
    monkeypatch.setattr(pages.time, "time", lambda: 10**12)
    assert (await _get(url)).status_code == 410


@pytest.mark.parametrize("path", ["/health", "/api/sessions", "/index.html", "/apps/x/", "/oauth/client.json"])
async def test_nothing_of_octopus_is_served_under_that_name(path):
    r = await _get(f"{PAGES}{path}", headers={"Authorization": "Bearer changeme"})
    assert r.status_code == 404 and "octopus" not in r.text.lower()


async def test_the_frame_is_served_under_no_other_name():
    url = pages.frame_url(None, OCTOPUS).replace(PAGES, "http://octo.example")
    r = await _get(url)
    assert "proxy-ready" not in r.text


async def test_without_an_origin_there_is_no_pages_host(monkeypatch):
    monkeypatch.setattr(settings, "pages_origin", None)
    assert not pages.enabled()
    r = await _get(f"{PAGES}/health")
    assert r.headers["content-type"].startswith("application/json")  # Octopus's own answer

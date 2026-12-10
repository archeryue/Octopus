"""The built frontend as it is served (server/main.py `SpaFiles`)."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server.main import SpaFiles


@pytest.fixture
async def spa(tmp_path):
    (tmp_path / "index.html").write_text("<title>Octopus</title>")
    app = FastAPI()
    app.mount("/", SpaFiles(directory=str(tmp_path), html=True))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_the_page_that_lets_an_app_in_refuses_to_be_framed(spa):
    for url in ("/?allow=abc", "/?allow", "/?x=1&allow=abc", "/index.html?allow=abc", "/?%61llow=a"):
        r = await spa.get(url)
        assert r.status_code == 200, url
        assert r.headers["content-security-policy"] == "frame-ancestors 'none'", url
        assert r.headers["x-frame-options"] == "DENY", url


async def test_every_other_page_is_served_as_before(spa):
    r = await spa.get("/?session=abc")
    assert r.status_code == 200
    assert "content-security-policy" not in r.headers

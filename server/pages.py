"""The pages origin: where a Plugin's page runs (mcp-apps-host.md §5).

A page that comes with a Connector or an Application is somebody else's code. It
runs on an origin of its own, so it has no Octopus cookie, token or storage in
reach, and can act only through the messages the host chooses to answer.

That origin is this same server under another name: `pages_origin`, a host whose
every request is answered here and nowhere else. It serves one thing, the outer
frame, and only to a URL Octopus signed. What the page may connect to and who
may show it are in that URL and come back as the response's own headers, so
neither the page nor a site that found the address can widen them.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from starlette.responses import HTMLResponse, PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import settings
from .crypto import master_key

# A signed address is asked for when a page is about to be shown. One kept from
# a tab left open is asked for again.
FRAME_SECONDS = 24 * 3600
MAX_DOMAINS = 64

# A whole source, its scheme included: an entry without one would also mean http.
_SOURCE = re.compile(
    r"^(https|wss)://(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:\d{1,5})?$"
)
_HTML = Path(__file__).with_name("pages_frame.html")


def enabled() -> bool:
    return bool(settings.pages_origin)


def sources(declared: Any) -> list[str]:
    """The entries of a resource's domain list that can be put in a policy.
    Anything else is dropped rather than repaired: a quote or a `;` in one would
    otherwise write a directive of its own."""
    if not isinstance(declared, list):
        return []
    out: list[str] = []
    for entry in declared[:MAX_DOMAINS]:
        if not isinstance(entry, str):
            continue
        u = urlsplit(entry.strip())
        source = f"{u.scheme}://{u.netloc}".lower()
        if _SOURCE.match(source) and source not in out:
            out.append(source)
    return out


def policy(csp: Any, parent: str) -> str:
    """The Content-Security-Policy of a page that declared `csp` (the resource's
    `_meta.ui.csp`), shown by `parent`. With nothing declared it reaches nothing.
    The page itself is a `srcdoc` frame inside, which takes its policy from here."""
    csp = csp if isinstance(csp, dict) else {}
    resources = " ".join(sources(csp.get("resourceDomains")))
    connect = " ".join(sources(csp.get("connectDomains")))
    frames = " ".join(sources(csp.get("frameDomains")))
    bases = " ".join(sources(csp.get("baseUriDomains")))
    directives = (
        ("default-src", "'none'"),
        ("script-src", f"'unsafe-inline' 'unsafe-eval' 'wasm-unsafe-eval' blob: {resources}"),
        ("style-src", f"'unsafe-inline' {resources}"),
        ("img-src", f"data: blob: {resources}"),
        ("media-src", f"data: blob: {resources}"),
        ("font-src", f"data: {resources}"),
        ("worker-src", f"blob: {resources}"),
        ("connect-src", connect or "'none'"),
        ("frame-src", frames or "'none'"),
        ("base-uri", bases or "'none'"),
        ("form-action", "'none'"),
        ("object-src", "'none'"),
        ("frame-ancestors", parent),
    )
    return "; ".join(f"{name} {' '.join(value.split())}" for name, value in directives)


def _sign(payload: str) -> str:
    return hmac.new(master_key().encode(), f"page:{payload}".encode(), hashlib.sha256).hexdigest()


def granted(csp: Any) -> dict[str, list[str]]:
    """What of a page's declared `csp` its frame is given: each list kept to the
    sources a policy can carry. The page is told this (`hostCapabilities.sandbox
    .csp`), so what it is told and what its frame enforces are one value."""
    if not isinstance(csp, dict):
        return {}
    kept = {
        k: sources(csp.get(k)) for k in
        ("resourceDomains", "connectDomains", "frameDomains", "baseUriDomains")
    }
    return {k: v for k, v in kept.items() if v}


def frame_url(csp: Any, parent: str) -> str:
    """The address of an outer frame for a page that declared `csp`, to be shown
    by Octopus at `parent` and by nothing else."""
    body = json.dumps(
        {"csp": granted(csp), "parent": parent, "until": int(time.time()) + FRAME_SECONDS},
        separators=(",", ":"), sort_keys=True,
    )
    payload = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    return f"{(settings.pages_origin or '').rstrip('/')}/?page={payload}.{_sign(payload)}"


@cache
def _frame_html() -> str:
    return _HTML.read_text(encoding="utf-8")


def _frame(query: str) -> Response:
    payload, _, signature = (parse_qs(query).get("page") or [""])[0].partition(".")
    if not payload or not hmac.compare_digest(signature, _sign(payload)):
        return PlainTextResponse("Not found", 404)
    asked = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    if asked["until"] <= time.time():
        return PlainTextResponse("This page has expired. Reload Octopus.", 410)
    return HTMLResponse(
        _frame_html().replace('"PARENT"', json.dumps(asked["parent"])),
        headers={
            "Content-Security-Policy": policy(asked["csp"], asked["parent"]),
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Cross-Origin-Resource-Policy": "cross-origin",
        },
    )


class PagesHost:
    """Answers every request for the pages origin, before anything of Octopus's
    sees it: no route, no session and no static file is served under that name."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or not self._is_ours(scope):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["path"] != "/" or scope["method"] not in ("GET", "HEAD"):
            answer: Response = PlainTextResponse("Not found", 404)
        else:
            answer = _frame(scope.get("query_string", b"").decode("latin-1"))
        await answer(scope, receive, send)

    @staticmethod
    def _is_ours(scope: Scope) -> bool:
        if not settings.pages_origin:
            return False
        ours = urlsplit(settings.pages_origin).netloc.lower()
        # Only what the browser itself named. A proxy's X-Forwarded-Host is not
        # read: either name would have to be wrong for the two to mix.
        host = next((v for k, v in scope["headers"] if k == b"host"), b"")
        return bool(host.decode("latin-1").lower() == ours)

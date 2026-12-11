"""Where this Octopus is reached from outside.

`OCTOPUS_PUBLIC_BASE_URL` says so when it is set. Otherwise it is the address the
request came to, so an install behind a tunnel needs no configuration: what a
browser is on, or what an app was given to call, is the address to answer with.
"""

from __future__ import annotations

from starlette.requests import HTTPConnection

from .config import settings


def request_origin(request: HTTPConnection) -> str:
    """The address the caller used, through whatever proxies stand in front."""

    def said(header: str) -> str:
        return request.headers.get(header, "").split(",")[0].strip()

    proto = said("x-forwarded-proto") or request.url.scheme
    host = said("x-forwarded-host") or said("host")
    return f"{proto}://{host}" if host else str(request.base_url).rstrip("/")


def public_origin(request: HTTPConnection) -> str:
    return (settings.public_base_url or request_origin(request)).rstrip("/")

"""Requests to an address a person typed (plugins.md §2, "Which addresses").

A custom Connector's server, and whatever its metadata points at, is reached
from Octopus's own machine. So anyone who may name an address could otherwise
use Octopus to look around inside: the host's own ports, its network, a cloud's
metadata service. Only an admin may name one of those.

The rule is kept at the connection, not at the form. The name is resolved here,
the address is checked, and that address is the one connected to, every time: a
name that answers with a public address while it is being added and a private
one afterwards gets nothing.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx2

USER_AGENT = "Octopus"


class AddressRefused(Exception):
    """An address Octopus will not connect to for this person, in words for them."""


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        # An IPv4 address in IPv6 clothes is the IPv4 address.
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if inner is not None:
            return _public(str(inner))
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            return _public(str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)))
    return ip.is_global and not ip.is_multicast


def check_url(url: str, *, inside: bool) -> str:
    """`url` as Octopus will use it, or AddressRefused. `inside` is whether this
    person may name an address on Octopus's own network, where `http` is
    allowed too. What the name resolves to is checked when it is connected to."""
    url = url.strip()
    try:
        u = urlsplit(url)
        port_ok = u.port is None or u.port > 0
    except ValueError:
        raise AddressRefused("That is not a web address.") from None
    if u.scheme not in ("http", "https") or not u.hostname or not port_ok:
        raise AddressRefused("That is not a web address. It starts with https://")
    if u.username or u.password:
        raise AddressRefused("Leave the user name and password out of the address.")
    if u.scheme == "http" and not inside:
        raise AddressRefused("The address has to start with https://")
    return u._replace(scheme=u.scheme.lower(), netloc=u.netloc.lower(), fragment="").geturl()


async def _resolve(host: str, port: int) -> list[str]:
    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in found))


class GuardedTransport(httpx2.AsyncBaseTransport):
    """Connects only to addresses this person may name (see the module)."""

    def __init__(self, *, inside: bool) -> None:
        self._inside = inside
        # One pool per host: two hosts on one address (a CDN's) must not share
        # a connection that was opened, and certified, for the other.
        self._hosts: dict[str, httpx2.AsyncHTTPTransport] = {}

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        host = request.url.host
        check_url(str(request.url), inside=self._inside)
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        try:
            addresses = await _resolve(host, port)
        except OSError as e:
            raise httpx2.ConnectError(f"{host} could not be found", request=request) from e
        usable = [a for a in addresses if self._inside or _public(a)]
        if not usable:
            raise AddressRefused(
                f"{host} is on a private network. Only an admin can add a server there."
            )
        pool = self._hosts.get(host)
        if pool is None:
            pool = self._hosts[host] = httpx2.AsyncHTTPTransport(trust_env=False)
        request.extensions = {**request.extensions, "sni_hostname": host}
        url = request.url
        failed: Exception | None = None
        for address in usable:
            # The Host header was set from the name when the request was built.
            request.url = url.copy_with(host=address)
            try:
                return await pool.handle_async_request(request)
            except (httpx2.ConnectError, httpx2.ConnectTimeout) as e:
                failed = e
            finally:
                request.url = url
        assert failed is not None
        raise failed

    async def aclose(self) -> None:
        for pool in self._hosts.values():
            await pool.aclose()


def client(
    *,
    inside: bool,
    timeout: float = 15.0,
    read_timeout: float | None = None,
    auth: httpx2.Auth | None = None,
) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=GuardedTransport(inside=inside),
        timeout=httpx2.Timeout(timeout, read=read_timeout or timeout),
        headers={"User-Agent": USER_AGENT},
        auth=auth,
        trust_env=False,
    )

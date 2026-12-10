"""An MCP client for the Channel conformance suite: it registers, signs in and
calls the tools over HTTP, as Claude's servers do, and opens the drop page's
address as its person's phone does.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import re
import secrets
from collections import defaultdict
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import FastAPI

from server import deps, oauth_server
from server.channels import web
from server.channels.adapters import mcp as adapter
from server.channels.conformance import STEP_TIMEOUT_S, Seen
from server.config import settings
from server.database import Database
from tests.channel_bench import Bench

BASE = "http://octopus.test"
CALLBACK = "https://claude.example/callback"


def app_for() -> FastAPI:
    app = FastAPI()
    app.include_router(oauth_server.router)
    app.include_router(web.router)
    web.mount(app)
    return app


class App:
    """One installation of a client app: its client id, and its tokens."""

    def __init__(self, http: httpx.AsyncClient, **metadata: Any) -> None:
        self.http = http
        self.metadata = {
            "client_name": adapter.McpAdapter.kind.display,
            "redirect_uris": [CALLBACK],
            "token_endpoint_auth_method": "none",
            **metadata,
        }
        self.tokens: dict[str, Any] = {}
        self._ids = itertools.count(1)

    async def register(self) -> dict[str, Any]:
        r = await self.http.post("/oauth/register", json=self.metadata)
        assert r.status_code == 201, r.text
        self.client = r.json()
        return self.client

    async def authorize(self, **changes: Any) -> httpx.Response:
        """Send the person's browser to Octopus."""
        self.verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(self.verifier.encode()).digest()
        params = {
            "response_type": "code",
            "client_id": self.client["client_id"],
            "redirect_uri": CALLBACK,
            "code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
            "code_challenge_method": "S256",
            "state": "the-state",
            "resource": f"{BASE}/channels/mcp",
            **changes,
        }
        return await self.http.get(
            "/oauth/authorize", params={k: v for k, v in params.items() if v is not None}
        )

    async def allowed(self, bearer: str, channel_id: str, **changes: Any) -> str:
        """The person allows it; the code the app is sent."""
        r = await self.authorize(**changes)
        assert r.status_code == 302, r.text
        rid = parse_qs(urlsplit(r.headers["location"]).query)["allow"][0]
        r = await self.http.post(
            f"/api/oauth/requests/{rid}/allow",
            json={"channel_id": channel_id},
            headers={"Authorization": f"Bearer {bearer}"},
        )
        assert r.status_code == 200, r.text
        back = urlsplit(r.json()["redirect"])
        assert back.geturl().startswith(CALLBACK)
        query = parse_qs(back.query)
        assert query["state"] == ["the-state"]
        return query["code"][0]

    async def exchange(self, code: str, **changes: Any) -> httpx.Response:
        return await self.http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": CALLBACK,
                "client_id": self.client["client_id"],
                "code_verifier": self.verifier,
                "resource": f"{BASE}/channels/mcp",
                **changes,
            },
        )

    async def sign_in(self, bearer: str, channel_id: str) -> None:
        await self.register()
        r = await self.exchange(await self.allowed(bearer, channel_id))
        assert r.status_code == 200, r.text
        self.tokens = r.json()

    async def rpc(self, method: str, params: dict[str, Any], *, bearer: str | None = None) -> httpx.Response:
        return await self.http.post(
            "/channels/mcp",
            json={"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params},
            headers={
                "Authorization": f"Bearer {bearer or self.tokens['access_token']}",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-11-25",
            },
            timeout=STEP_TIMEOUT_S * 2,
        )

    async def call(self, tool: str, *, bearer: str | None = None, **arguments: Any) -> dict[str, Any] | None:
        """The tool's result, or None when the app is not signed in."""
        r = await self.rpc("tools/call", {"name": tool, "arguments": arguments}, bearer=bearer)
        if r.status_code == 401:
            return None
        assert r.status_code == 200, r.text
        return r.json()["result"]

    async def text(self, tool: str, **arguments: Any) -> str:
        result = await self.call(tool, **arguments)
        assert result is not None and not result.get("isError"), result
        return "\n".join(c["text"] for c in result["content"] if c["type"] == "text")


class McpBench(Bench):
    redelivers = False

    def __init__(self, db: Database, me: str | None, other: str | None) -> None:
        super().__init__(db, me, other, adapter.McpAdapter())
        self.apps: list[App] = []
        # The conversation each thread is, as the app knows it.
        self.threads: dict[tuple[int, str], str] = {}
        self._inbox: defaultdict[tuple[int, str], list[Seen]] = defaultdict(list)
        self._files: list[tuple[tuple[int, str], str, str]] = []

    async def open(self) -> None:
        self._was = settings.public_base_url
        settings.public_base_url = BASE
        oauth_server.oauth_server.bind(self.db)
        oauth_server.oauth_server._registrations.clear()
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_for()), base_url=BASE, follow_redirects=False
        )
        # Opened and closed in one task, as its task groups require.
        serving, self._done = asyncio.Event(), asyncio.Event()

        async def serve() -> None:
            async with web.endpoints.serving():
                serving.set()
                await self._done.wait()

        self._serving = asyncio.create_task(serve())
        await serving.wait()
        await super().open()

    async def _boot(self) -> None:
        await super()._boot()
        web.channel_manager = self.channels
        oauth_server.channel_manager = self.channels

    async def close(self) -> None:
        from server.channels import core, registry

        await super().close()
        registry.register(adapter.McpAdapter())
        web.channel_manager = oauth_server.channel_manager = core.channel_manager
        self._done.set()
        await self._serving
        await self.http.aclose()
        settings.public_base_url = self._was

    async def _connect(self, channel_id: str, user_id: str | None) -> None:
        assert user_id is not None
        app = App(self.http)
        bearer = await deps.get_user_manager().issue_token(user_id)
        await app.sign_in(bearer, channel_id)
        newest = (await self.db.list_channel_connections(user_id=user_id, channel_id=channel_id))[-1]
        while len(self.apps) < len(self.connections):
            self.apps.append(app)  # a number the suite skipped
        self.apps.append(app)
        self.connections.append((newest["id"], ""))

    def thread_key(self, thread: str, connection: int) -> str:
        return self.threads.get((connection, thread), "")

    async def send(
        self,
        text: str,
        *,
        thread: str = "t1",
        sender: str | None = None,
        event_id: str | None = None,
        files: tuple[tuple[str, bytes], ...] = (),
        question: str | None = None,
        conversation: str | None = None,
        connection: int = 0,
        context: str | None = None,
        agent: str | None = None,
    ) -> None:
        app, at = self.apps[connection], (connection, thread)
        bearer = "somebody-elses" if sender else None
        known = conversation or self.threads.get(at)
        if question is not None:
            assert known is not None
            result = await app.call(
                "answer", conversation=known, question=question, answer=text, bearer=bearer
            )
        else:
            named = re.match(r"(?:@(\w+)\s+|(\w+):\s*)(.*)$", text, re.S)
            asked: dict[str, Any] = {"message": text}
            if named:
                asked = {"agent": named[1] or named[2], "message": named[3]}
            if known:
                asked["conversation"] = known
            result = await app.call("ask_agent", **asked, attach=bool(files), bearer=bearer)
        if result is None:
            return
        self._take(at, result, sent=True)
        if files:
            [link] = re.findall(r"http\S+", result["content"][0]["text"])
            r = await self.http.post(link, files=[("files", f) for f in files])
            assert r.status_code == 200, r.text

    def _take(self, at: tuple[int, str], result: dict[str, Any], *, sent: bool = False) -> None:
        """What the app showed its person, out of one tool result."""
        texts = [c["text"] for c in result["content"] if c["type"] == "text"]
        if result.get("isError"):
            said = "\n".join(texts)
            if sent and "updating" not in said:
                self._inbox[at].append(Seen(said))
            return
        *texts, status = texts
        if "conversation: " not in status:
            return
        if sent:
            self.threads[at] = re.search(r"conversation: (\w+)", status)[1]  # type: ignore[index]
        if "state: waiting_for_files" in status or (texts and texts[0].startswith("Nothing new.")):
            return
        question = re.search(r"question (\S+) and their", status)
        for i, text in enumerate(texts):
            words, _, files = text.partition("Files (each link works for a day):\n")
            last = question and i == len(texts) - 1
            self._inbox[at].append(Seen(words.rstrip("\n"), question=question[1] if last else None))
            self._files += [(at, *f) for f in re.findall(r"\[(.+?)\]\((\S+)\)", files)]

    async def _new(self, thread: str, connection: int, wait: float) -> list[Seen]:
        at = (connection, thread)
        end = asyncio.get_running_loop().time() + wait
        while not self._inbox[at] and at in self.threads:
            result = await self.apps[connection].call("check", conversation=self.threads[at], wait=1 if wait > 1 else 0)
            if result is None:
                break
            self._take(at, result)
            if asyncio.get_running_loop().time() > end:
                break
            await asyncio.sleep(0.01)
        new, self._inbox[at] = self._inbox[at], []
        mine, self._files = [f for f in self._files if f[0] == at], [f for f in self._files if f[0] != at]
        for _, name, link in mine:
            r = await self.http.get(link)
            assert r.status_code == 200, r.text
            new.append(Seen("", file=(name, r.content)))
        return new

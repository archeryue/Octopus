"""App tools and live cards (docs/plans/app-tools-and-cards.md).

An Application declares tools in its `octopus.json`; its backend runs them;
the agent calls them with `octox apps call <app> <tool>`; and each call's
result is text for the model plus, when the app draws one, a card for the
user, which the app may update after the call. This module is all of that
except the transport: the routes (`api_v1/apps.py`, `routers/applications.py`)
are thin over it.

Three rules carry the design:

- **The app describes, Octopus draws.** A card is data in the closed
  vocabulary of `models.AppCard`; nothing an app sends is markup.
- **A card keeps its shape.** Its first version fixes its height (layout,
  rows, fields, whether it has actions); a later version may change values
  only, so a live card never moves the transcript under a reader
  (chat-scroll.md §5).
- **The version is the lock.** An update names the version it replaces; two
  writers cannot both win.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from pydantic import ValidationError

from .app_backends import RUNNING, backend_supervisor
from .app_manifest import InvalidTarget, normalize_target, read_manifest
from .applications import app_files, app_scope_token, has_backend
from .models import (
    AppCard,
    AppCardRecord,
    AppCardShape,
    AppToolCallResult,
    AppToolSpec,
    AppToolSummary,
)
from .runtime import RuntimeOffline

if TYPE_CHECKING:
    from .database import Database
    from .session_manager import SessionManager

logger = logging.getLogger(__name__)

# An app's key in a qualified tool name, `<app>__<tool>`. Sized when the name
# was an MCP tool's (`mcp__apps__` + it, within the 64 characters both CLIs
# allow); kept, so the names agents have already seen do not change.
APP_KEY_MAX = 19
_KEY_CHARS = re.compile(r"[^a-z0-9]+")

# What one call may send back (§5): the model's text, and a card small
# enough that reading it back from the tool_result costs nothing.
MAX_TEXT_CHARS = 32 * 1024
MAX_CARD_BYTES = 4 * 1024

# A tool that takes longer answers at once and finishes through its card (§5).
CALL_TIMEOUT = httpx.Timeout(10.0, read=60.0)


class AppToolError(Exception):
    """A refusal, with the HTTP status a route answers it with. The message
    goes to the caller verbatim — to the model, for a call."""

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class OfferedTool:
    """One tool the agent can call: whose, under which name, and how."""

    app: dict[str, Any]
    qualified: str
    spec: AppToolSpec


def _now() -> str:
    return datetime.now(UTC).isoformat()


def app_key(row: dict[str, Any]) -> str:
    """The `<app>` part of a tool's name: the app's directory slug, lowered to
    `[a-z0-9_]`, starting with a letter, at most `APP_KEY_MAX` long."""
    base = PurePosixPath(row.get("app_dir") or "").name or row.get("name") or row["id"]
    key = _KEY_CHARS.sub("_", base.lower()).strip("_")
    if not key or not key[0].isalpha():
        key = f"app_{key}".rstrip("_")
    return key[:APP_KEY_MAX].rstrip("_")


def _unique_keys(rows: list[dict[str, Any]]) -> dict[str, str]:
    """app id → key, unique within the account. The older app keeps the bare
    key, so adding an app never renames the tools of one that existed."""
    taken: set[str] = set()
    out: dict[str, str] = {}
    for row in sorted(rows, key=lambda r: (r.get("created_at") or "", r["id"])):
        key = app_key(row)
        n = 2
        while key in taken:
            suffix = f"_{n}"
            key = app_key(row)[: APP_KEY_MAX - len(suffix)].rstrip("_") + suffix
            n += 1
        taken.add(key)
        out[row["id"]] = key
    return out


async def declared_tools(row: dict[str, Any]) -> list[AppToolSpec]:
    """The tools `row`'s manifest declares, when it has a backend to run them:
    a bundled app has none, nor does one without an executable `start.sh`."""
    if row.get("bundled"):
        return []
    files = app_files(row)
    manifest = await read_manifest(files.tenant, files.root, files=files.source)
    if not manifest.tools:
        return []
    try:
        if not await has_backend(files.tenant, files.root):
            logger.info("app %s declares tools but has no start.sh; none offered", row["id"])
            return []
    except RuntimeOffline:
        return []
    return manifest.tools


def card_shape(card: AppCard, *, rows: int | None = None) -> dict[str, Any]:
    """What fixes a card's height (§7): read from its first version."""
    return {
        "layout": card.layout,
        "rows": rows if rows is not None else max(1, len(card.items)),
        "fields": len(card.fields),
        "actions": bool(card.actions),
    }


def shape_error(card: AppCard, shape: dict[str, Any]) -> str | None:
    """Why `card` doesn't fit the shape its first version fixed, or None."""
    if card.layout != shape["layout"]:
        return f"layout is fixed: this card is {shape['layout']}, not {card.layout}"
    if card.layout == "list" and len(card.items) > shape["rows"]:
        return f"items: this card reserved {shape['rows']} rows, not {len(card.items)}"
    if len(card.fields) != shape["fields"]:
        return f"fields: this card has {shape['fields']}, not {len(card.fields)}"
    if bool(card.actions) != shape["actions"]:
        return "actions: whether a card has an actions row is fixed by its first version"
    return None


def _page(target: str, what: str) -> str:
    try:
        return normalize_target(target)
    except InvalidTarget as e:
        raise ValueError(f"{what}: {e}") from None


def parse_card(raw: Any) -> AppCard:
    """`raw` as a card, or `ValueError` saying what is wrong with it."""
    if len(json.dumps(raw, ensure_ascii=False).encode()) > MAX_CARD_BYTES:
        raise ValueError(f"a card is at most {MAX_CARD_BYTES} bytes")
    try:
        card = AppCard.model_validate(raw)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"]) or "card"
        raise ValueError(f"{where}: {first['msg']}") from None
    for i, item in enumerate(card.items):
        if item.target is not None:
            item.target = _page(item.target, f"items.{i}.target")
    for i, action in enumerate(card.actions):
        if action.open is not None:
            action.open = _page(action.open, f"actions.{i}.open")
        if action.full is not None:
            action.full = _page(action.full, f"actions.{i}.full")
    if card.image is not None:
        image = _page(card.image, "image")
        if not image or "#" in image or "?" in image:
            raise ValueError("image: a path to one of the app's own files")
        card.image = image
    return card


def record(row: dict[str, Any]) -> AppCardRecord:
    return AppCardRecord(
        id=row["id"],
        app=row["app_id"],
        session_id=row["session_id"],
        tool=row["tool"],
        state=row["state"],
        version=row["version"],
        card=AppCard.model_validate(row["card"]) if row.get("card") else None,
        shape=AppCardShape.model_validate(row["shape"]) if row.get("shape") else None,
        updated_at=row["updated_at"],
    )


def _first_schema_error(schema: dict[str, Any], arguments: dict[str, Any]) -> str | None:
    error = best_match(Draft202012Validator(schema).iter_errors(arguments))
    if error is None:
        return None
    where = "/".join(str(p) for p in error.absolute_path)
    return f"{where}: {error.message}" if where else error.message


class AppToolManager:
    """App-lifetime singleton; bound in main.py's lifespan."""

    def __init__(self) -> None:
        self.db: Database | None = None
        self.session_mgr: SessionManager | None = None

    def bind(self, *, db: Database, session_mgr: SessionManager) -> None:
        self.db = db
        self.session_mgr = session_mgr

    def _require_db(self) -> Database:
        if self.db is None:
            raise AppToolError("app tools are not ready", status_code=500)
        return self.db

    # ---------------------------------------------------------- the tools

    async def offered(self, rows: list[dict[str, Any]]) -> list[OfferedTool]:
        """Every tool the account's live apps offer, under its full name."""
        keys = _unique_keys(rows)
        out: list[OfferedTool] = []
        for row in rows:
            for spec in await declared_tools(row):
                out.append(OfferedTool(row, f"{keys[row['id']]}__{spec.name}", spec))
        return out

    @staticmethod
    def summaries(offered: list[OfferedTool], app_id: str) -> list[AppToolSummary]:
        return [
            AppToolSummary(
                name=t.spec.name,
                qualified=t.qualified,
                description=t.spec.description,
                input_schema=t.spec.input_schema,
            )
            for t in offered
            if t.app["id"] == app_id
        ]

    # ------------------------------------------------------------ calling

    async def call(
        self,
        tool: OfferedTool,
        arguments: dict[str, Any],
        *,
        session_id: str,
        user_id: str | None,
    ) -> AppToolCallResult:
        """Run one tool on its app's backend (§5)."""
        db = self._require_db()
        problem = _first_schema_error(tool.spec.input_schema, arguments)
        if problem is not None:
            raise AppToolError(
                f"arguments don't match {tool.qualified}'s input_schema — {problem}",
                status_code=422,
            )
        app = tool.app
        card_id = f"c_{secrets.token_hex(6)}"
        await db.create_app_card(
            card_id=card_id,
            app_id=app["id"],
            session_id=session_id,
            user_id=user_id,
            tool=tool.spec.name,
            now=_now(),
        )
        try:
            text, raw_card, structured = await self._post(
                tool.app, tool.spec, arguments, card_id=card_id, session_id=session_id
            )
        except AppToolError:
            await self._settle_failed(card_id)
            raise
        view = await self._keep_page(tool, arguments, text, structured, session_id, user_id)

        current = await db.get_app_card(card_id)
        card_note = ""
        if raw_card is not None and current is not None:
            try:
                card = parse_card(raw_card)
                shape = current["shape"]
                problem = shape_error(card, shape) if shape else None
                if problem is not None:
                    raise ValueError(problem)
            except ValueError as e:
                logger.info("app %s tool %s: card dropped: %s", app["id"], tool.spec.name, e)
                card_note = f"\n\n(The app's card could not be shown: {e}.)"
            else:
                current = await self._write(current, card, state="ready")
        if current is None or current["version"] == 0:
            await self._drop_if_unwritten(card_id)
            return AppToolCallResult(text=text + card_note, card=None, view=view)
        return AppToolCallResult(text=text + card_note, card=record(current), view=view)

    async def _keep_page(
        self,
        tool: OfferedTool,
        arguments: dict[str, Any],
        text: str,
        structured: dict[str, Any] | None,
        session_id: str,
        user_id: str | None,
    ) -> str | None:
        """The page this call came with, when its tool names one (plugins.md
        §3), kept as a view. Never the call's undoing: a page that cannot be
        kept is logged, and the call's answer stands."""
        if tool.spec.view is None:
            return None
        from .plugin_views import get_views

        views = get_views()
        if views is None:
            return None
        result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
        if structured is not None:
            result["structuredContent"] = structured
        try:
            return await views.record_app(
                tool.app, tool.spec, arguments, result, session_id=session_id, user_id=user_id
            )
        except Exception:
            logger.exception("app %s tool %s: its page was not kept", tool.app["id"], tool.spec.name)
            return None

    async def call_for_page(
        self, app: dict[str, Any], spec: AppToolSpec, arguments: dict[str, Any], *, session_id: str
    ) -> tuple[str, dict[str, Any] | None]:
        """A tool called by one of the app's own pages (plugins.md §3): the same
        backend call as the Agent's, checked against the same schema. A page's
        call draws no card and keeps no page; it is the page's to show."""
        problem = _first_schema_error(spec.input_schema, arguments)
        if problem is not None:
            raise AppToolError(
                f"arguments don't match {spec.name}'s input_schema — {problem}", status_code=422
            )
        text, _card, structured = await self._post(app, spec, arguments, card_id="", session_id=session_id)
        return text, structured

    async def _post(
        self,
        app: dict[str, Any],
        spec: AppToolSpec,
        arguments: dict[str, Any],
        *,
        card_id: str,
        session_id: str,
    ) -> tuple[str, Any, dict[str, Any] | None]:
        files = app_files(app)
        state = await backend_supervisor.ensure_running(app["id"], files.root, tenant=files.tenant)
        if state.state != RUNNING or not state.dial:
            raise AppToolError(
                f"{app['name']}'s backend isn't running: {state.error or state.state}",
                status_code=503,
            )
        body = {
            "tool": spec.name,
            "arguments": arguments,
            "card_id": card_id,
            "session_id": session_id,
        }
        url = f"http://{state.dial}/{spec.endpoint}"
        try:
            async with httpx.AsyncClient(timeout=CALL_TIMEOUT) as client:
                resp = await client.post(
                    url, json=body, headers={"X-Octopus-App-Token": app_scope_token(app["id"])}
                )
        except httpx.TimeoutException:
            raise AppToolError(
                f"{app['name']} took longer than {int(CALL_TIMEOUT.read or 0)} s to answer "
                f"{spec.name}",
                status_code=504,
            ) from None
        except httpx.HTTPError as e:
            raise AppToolError(f"{app['name']} did not answer: {e}", status_code=502) from None
        if resp.status_code >= 400:
            raise AppToolError(
                f"{app['name']} answered {spec.name} with {resp.status_code}: "
                f"{resp.text[:300]}",
                status_code=502,
            )
        try:
            answer = resp.json()
        except ValueError:
            raise AppToolError(
                f"{app['name']} answered {spec.name} with something that isn't JSON",
                status_code=502,
            ) from None
        if not isinstance(answer, dict) or not isinstance(answer.get("text"), str):
            raise AppToolError(
                f'{app["name"]} answered {spec.name} without a "text" string',
                status_code=502,
            )
        text = answer["text"]
        if len(text) > MAX_TEXT_CHARS:
            text = text[:MAX_TEXT_CHARS] + f"\n\n[cut at {MAX_TEXT_CHARS} characters]"
        structured = answer.get("structuredContent")
        return text, answer.get("card"), structured if isinstance(structured, dict) else None

    async def _drop_if_unwritten(self, card_id: str) -> None:
        """A card nothing was ever drawn on goes: there is nothing to show."""
        db = self._require_db()
        row = await db.get_app_card(card_id)
        if row is not None and row["version"] == 0:
            await db.delete_app_card(card_id)

    async def _settle_failed(self, card_id: str) -> None:
        """The call failed. A card nothing was drawn on goes; one the app
        wrote while the call ran stays, as the app's last word, in state
        `error` — so a progress card does not spin forever over a call that
        has ended."""
        db = self._require_db()
        row = await db.get_app_card(card_id)
        if row is None:
            return
        if row["version"] == 0:
            await db.delete_app_card(card_id)
            return
        try:
            await self._write(row, AppCard.model_validate(row["card"]), state="error")
        except AppToolError as e:
            logger.info("card %s: could not mark the failed call: %s", card_id, e)

    async def _write(self, row: dict[str, Any], card: AppCard, *, state: str) -> dict[str, Any]:
        """Version `row['version'] + 1`, broadcast. A row another writer moved
        on meanwhile is re-read and written over at its new version: the
        call's own answer is the newest thing the app said."""
        db = self._require_db()
        for _ in range(5):
            shape = row["shape"] or card_shape(card)
            ok = await db.write_app_card(
                row["id"],
                expected_version=row["version"],
                state=state,
                card=card.model_dump(exclude_none=True),
                shape=None if row["shape"] else shape,
                now=_now(),
            )
            fresh = await db.get_app_card(row["id"])
            if fresh is None:
                raise AppToolError("card not found", status_code=404)
            if ok:
                await self._announce(fresh)
                return fresh
            row = fresh
        raise AppToolError("the card kept changing; try again", status_code=409)

    # ------------------------------------------------------------ updates

    async def update(
        self, card_id: str, app_id: str, card_raw: Any, version: int, *, owner: str | None, any_owner: bool
    ) -> AppCardRecord:
        """A new version from the app (§7). `owner` is the viewer's account;
        `any_owner` is true for the app's own scoped token, which is tied to
        the app rather than a person."""
        db = self._require_db()
        row = await db.get_app_card(card_id)
        if row is None or row["app_id"] != app_id or (not any_owner and row["user_id"] != owner):
            raise AppToolError(f"No card {card_id} in this app", status_code=404)
        if version != row["version"] + 1:
            raise AppToolError(
                f"version {version} doesn't follow the card's current version {row['version']}",
                status_code=409,
            )
        try:
            card = parse_card(card_raw)
        except ValueError as e:
            raise AppToolError(str(e), status_code=422) from None
        if row["shape"]:
            problem = shape_error(card, row["shape"])
            if problem is not None:
                raise AppToolError(problem, status_code=422)
        ok = await db.write_app_card(
            card_id,
            expected_version=row["version"],
            state="ready",
            card=card.model_dump(exclude_none=True),
            shape=None if row["shape"] else card_shape(card),
            now=_now(),
        )
        fresh = await db.get_app_card(card_id)
        if not ok or fresh is None:
            current = fresh["version"] if fresh else "gone"
            raise AppToolError(
                f"version {version} lost to another write; the card is now at {current}",
                status_code=409,
            )
        await self._announce(fresh)
        return record(fresh)

    async def cards(self, session_id: str) -> list[AppCardRecord]:
        return [record(r) for r in await self._require_db().list_app_cards(session_id)]

    async def _announce(self, row: dict[str, Any]) -> None:
        """`app_card_updated` to the card owner's browsers."""
        if self.session_mgr is None:
            return
        await self.session_mgr._broadcast(
            {
                "type": "app_card_updated",
                "session_id": row["session_id"],
                "card": record(row).model_dump(mode="json"),
            },
            user_id=row["user_id"],
        )


app_tool_manager = AppToolManager()

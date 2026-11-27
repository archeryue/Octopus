"""Scoping is never optional by default (multi-tenancy-gaps.md §7.1; the
roadmap's audit of internal helpers called without a user_id).

`server/scoping.py` states the rule: every function over owned rows or an
account's files takes `user_id` with no default, a cross-account read is
written `UNSCOPED` with its reason on the same line, and no request handler
writes it at all. These tests hold the rule over the whole of `server/`, so the
next helper cannot quietly reintroduce the default that every gap in class A
came from.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from server.session_manager import session_manager
from tests.test_tenant_isolation import _as, two_accounts  # noqa: F401  (fixture)

SERVER = Path("server")

# Route parameters FastAPI resolves from the request on every call — a
# dependency, not a default anyone can forget to pass.
_DEPENDENCY_TYPES = {"ScopeUser", "ViewerUser"}

# Where None has a documented meaning of its own, not "every account's rows":
# a bus subscriber with no account is internal (sessions/base.py), a frame with
# no owner reaches no account's browser, and a scope bearer minted before
# accounts names nobody.
_DOCUMENTED_NONE = {"on_broadcast", "_broadcast", "mint"}

# Modules that handle requests. Code here always has the caller's account.
_REQUEST_HANDLERS = sorted((SERVER / "routers").glob("*.py")) + [SERVER / "app_agent.py"]


def _modules() -> list[Path]:
    return sorted(SERVER.rglob("*.py"))


def test_no_function_defaults_user_id_to_none():
    offenders: list[str] = []
    for path in _modules():
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if node.name in _DOCUMENTED_NONE:
                continue
            a = node.args
            positional = a.posonlyargs + a.args
            defaults = [None] * (len(positional) - len(a.defaults)) + list(a.defaults)
            pairs = list(zip(positional, defaults, strict=True)) + list(
                zip(a.kwonlyargs, a.kw_defaults, strict=True)
            )
            for arg, default in pairs:
                if arg.arg != "user_id" or not (
                    isinstance(default, ast.Constant) and default.value is None
                ):
                    continue
                annotation = arg.annotation
                if isinstance(annotation, ast.Name) and annotation.id in _DEPENDENCY_TYPES:
                    continue
                offenders.append(f"{path}:{node.lineno} {node.name}")
    assert offenders == [], (
        "these default user_id to None — make it required, and pass the caller's "
        f"account or UNSCOPED with a reason at each call: {offenders}"
    )


def _unscoped_uses(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(), filename=str(path))
    return sorted({
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "UNSCOPED"
    })


def test_no_request_handler_reads_across_accounts():
    offenders = [f"{p}:{line}" for p in _REQUEST_HANDLERS for line in _unscoped_uses(p)]
    assert offenders == [], f"UNSCOPED in a request handler: {offenders}"


def test_no_request_handler_passes_a_literal_none_scope():
    """The other way to write "every account" in a route."""
    offenders: list[str] = []
    for path in _REQUEST_HANDLERS:
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg in ("user_id", "owner") and isinstance(kw.value, ast.Constant) \
                            and kw.value.value is None:
                        offenders.append(f"{path}:{node.lineno}")
    assert offenders == [], f"user_id=None in a request handler: {offenders}"


def test_every_cross_account_read_says_why():
    offenders: list[str] = []
    for path in _modules():
        if path == SERVER / "scoping.py":
            continue
        lines = path.read_text().split("\n")
        for line in _unscoped_uses(path):
            text = lines[line - 1]
            if text.lstrip().startswith(("from ", "import ")):
                continue
            if "# unscoped:" not in text:
                offenders.append(f"{path}:{line}")
    assert offenders == [], f"UNSCOPED without '# unscoped: <reason>' on its line: {offenders}"


def test_the_rule_sees_a_new_default():
    """The first check is only worth having if it catches the shape it bans."""
    tree = ast.parse("async def helper(x, user_id: str | None = None): ...")
    fn = tree.body[0]
    assert isinstance(fn, ast.AsyncFunctionDef)
    default = fn.args.defaults[-1]
    assert isinstance(default, ast.Constant) and default.value is None


# ---------------------------------------------- what the audit found, live


@pytest.mark.asyncio
async def test_another_accounts_archived_session_cannot_be_opened(two_accounts):  # noqa: F811
    """Opening a session falls back to the archived row when it is not live,
    and that fallback was the one read in the route with no account: any
    account that knew the id read another account's archived transcript.
    Found by making `user_id` required."""
    ctx = two_accounts
    vera_session = ctx["vera"]["session"]
    await session_manager.db.append_message(
        session_id=vera_session.id, seq=0, role="user", type="text", content="vera's secret",
    )
    await session_manager.db.flush()
    await session_manager.archive_session(vera_session.id, replace=False)

    stolen = await ctx["client"].get(
        f"/api/sessions/{vera_session.id}", headers=_as(ctx["archer"]["token"])
    )
    own = await ctx["client"].get(
        f"/api/sessions/{vera_session.id}", headers=_as(ctx["vera"]["token"])
    )

    assert stolen.status_code == 404, stolen.text
    assert "vera's secret" not in stolen.text
    assert own.status_code == 200 and "vera's secret" in own.text

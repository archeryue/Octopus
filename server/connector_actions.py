"""Host-executed connector actions and their confirmations
(docs/plans/endlexapi-connector.md §2, §5, §6).

A connector kind may declare `actions` (`ConnectorBase.actions`): operations
that run *here*, with the installation's decrypted credentials, rather than in a
tool module holding a token. Every caller comes through `ConnectorActions.run`:

- an agent, through the `actions` MCP namespace — a `confirm` action runs only
  with a confirmation this module issued and a person answered;
- a person, through the REST route with their own bearer — they are the
  confirmation;
- an application's page (the owner's cookie) — trusted as its owner;
- an application's backend (`OCTOPUS_APP_TOKEN`) — never a `confirm` action,
  because an agent reaches a backend through the app's tools.

So the policy lives in one place a model or an app's code cannot step around.

A confirmation is a question this module words itself, from the action and its
arguments, and asks in the agent's session. It counts only when a person (not
the auto-answer, not an agent, not free text) selected exactly CONFIRM, for the
same session, installation, action and arguments, once. Held in memory: a
restart voids the pending ones, which is what should happen.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

from .connector_manager import ConnectorError, ConnectorManager
from .connectors.base import ActionError, ConnectorAction, ConnectorBase
from .connectors.resolve import connector_of

if TYPE_CHECKING:
    from .session_manager import SessionManager

logger = logging.getLogger(__name__)

CONFIRM = "Confirm"
CANCEL = "Cancel"

# A confirmation not used within this long is forgotten. The auto-answer
# fires at 30 minutes by default; this outlives it.
CONFIRMATION_TTL_SECONDS = 45 * 60


class ActionRefused(Exception):
    """An action that will not run, with the HTTP status a route answers."""

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass
class _Confirmation:
    question_id: str
    session_id: str
    installation_id: str
    action: str
    digest: str
    created_at: float
    used: bool = False


def args_digest(args: dict[str, Any]) -> str:
    """The arguments a confirmation is for. Canonical JSON, so the same
    arguments in another key order are the same call."""
    canon = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _validate(action: ConnectorAction, args: Any) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise ActionRefused("arguments must be an object", status_code=422)
    errors = list(Draft202012Validator(action.input_schema).iter_errors(args))
    if errors:
        err = best_match(errors)
        where = "/".join(str(p) for p in err.absolute_path) or "arguments"
        raise ActionRefused(f"{action.name}: {where}: {err.message}", status_code=422)
    return args


class ConnectorActions:
    def __init__(self, manager: ConnectorManager, session_manager: SessionManager) -> None:
        self.manager = manager
        self.sessions = session_manager
        self._confirmations: dict[str, _Confirmation] = {}

    # --- resolution ---------------------------------------------------------

    async def resolve(
        self, installation_id: str, name: str, user_id: str | None
    ) -> tuple[dict[str, Any], ConnectorBase, ConnectorAction]:
        inst = await self.manager.get_installation(installation_id, user_id)
        if inst is None:
            raise ActionRefused("connector installation not found", status_code=404)
        connector = await connector_of(self.manager.db, inst)
        if connector is None:
            raise ActionRefused(f"unknown connector kind: {inst['kind']}", status_code=404)
        action = connector.action(name)
        if action is None:
            raise ActionRefused(
                f"{connector.display_name} has no action {name!r}", status_code=404
            )
        return inst, connector, action

    def _gc(self) -> None:
        cutoff = time.time() - CONFIRMATION_TTL_SECONDS
        for qid in [q for q, c in self._confirmations.items() if c.created_at < cutoff or c.used]:
            self._confirmations.pop(qid, None)

    # --- confirmations ------------------------------------------------------

    async def request_confirmation(
        self,
        *,
        installation_id: str,
        name: str,
        args: dict[str, Any],
        session_id: str,
        user_id: str | None,
    ) -> str:
        """Ask the session's person whether to run this call; returns the
        question id the tool long-polls and then presents to `run`."""
        inst, connector, action = await self.resolve(installation_id, name, user_id)
        if not action.confirm:
            raise ActionRefused(f"{name} does not need a confirmation", status_code=400)
        args = _validate(action, args)
        if self.sessions.get_session(session_id, user_id) is None:
            raise ActionRefused("session not found", status_code=404)
        fields = await self._fields(installation_id, user_id)
        text = (
            action.confirm_text(fields, args)
            if action.confirm_text
            else f"Run {connector.display_name} {name} with {json.dumps(args)}?"
        )
        qid = await self.sessions.create_pending_question(
            session_id,
            [
                {
                    "question": f"{text}\n\n({connector.display_name} · {inst['label']})",
                    "header": "Confirm",
                    "multiSelect": False,
                    "options": [
                        {"label": CONFIRM, "description": f"Run {name} now"},
                        {"label": CANCEL, "description": "Do nothing"},
                    ],
                }
            ],
        )
        if qid is None:
            raise ActionRefused("session not found", status_code=404)
        self._gc()
        self._confirmations[qid] = _Confirmation(
            question_id=qid,
            session_id=session_id,
            installation_id=installation_id,
            action=name,
            digest=args_digest(args),
            created_at=time.time(),
        )
        return qid

    def _consume(
        self,
        confirmation: str | None,
        *,
        session_id: str,
        installation_id: str,
        name: str,
        args: dict[str, Any],
    ) -> None:
        """Spend a confirmation, or refuse with why — the reason goes to the
        model, which then tells the user nothing was done."""
        if not confirmation:
            raise ActionRefused(
                f"{name} needs the user's confirmation: request one first. Nothing was done.",
                status_code=403,
            )
        c = self._confirmations.get(confirmation)
        if (
            c is None
            or c.used
            or c.session_id != session_id
            or c.installation_id != installation_id
            or c.action != name
            or c.digest != args_digest(args)
            or time.time() - c.created_at > CONFIRMATION_TTL_SECONDS
        ):
            raise ActionRefused(
                f"no confirmation for this {name} call. Nothing was done.", status_code=403
            )
        outcome = self.sessions.question_outcome(session_id, confirmation)
        if outcome is None:
            raise ActionRefused(
                f"the confirmation for {name} is not answered yet. Nothing was done.",
                status_code=409,
            )
        # Spent whatever the answer was: a "Cancel" cannot be retried into a yes.
        c.used = True
        if outcome.auto:
            raise ActionRefused(
                f"nobody answered the confirmation for {name}. Nothing was done.",
                status_code=403,
            )
        if not outcome.by_person:
            raise ActionRefused(
                f"the confirmation for {name} was not answered by the user. Nothing was done.",
                status_code=403,
            )
        if not outcome.selected or outcome.selected[0] != (CONFIRM,):
            raise ActionRefused(
                f"the user did not confirm {name}. Nothing was done.", status_code=403
            )

    # --- running ------------------------------------------------------------

    async def _fields(self, installation_id: str, user_id: str | None) -> dict[str, str]:
        try:
            return await self.manager.get_fields(installation_id, user_id)
        except ConnectorError as e:
            msg = str(e)
            raise ActionRefused(
                msg, status_code=404 if "not found" in msg else 400
            ) from e

    async def run(
        self,
        *,
        installation_id: str,
        name: str,
        args: Any,
        user_id: str | None,
        caller: str,
        session_id: str | None = None,
        confirmation: str | None = None,
    ) -> str:
        """Run one action. `caller` is who asks: "agent" (needs a confirmation
        for a `confirm` action, in `session_id`), "person" or "app_page" (no
        confirmation: they are the person), "app_backend" (never a `confirm`
        action)."""
        from .config import settings

        if settings.passive:
            # A passive copy (the bak.endlex.ai mirror) acts on nothing — and an
            # action here would act on the real sites (tests/test_passive.py).
            raise ActionRefused(
                "this Octopus is a passive copy; connector actions do not run here",
                status_code=503,
            )
        _inst, connector, action = await self.resolve(installation_id, name, user_id)
        args = _validate(action, args if args is not None else {})
        if action.confirm:
            if caller == "app_backend":
                raise ActionRefused(
                    f"{name} needs the owner: run it from the app's page. An app's "
                    "backend can be driven by an agent through the app's tools, and "
                    "an agent's call needs the user's confirmation.",
                    status_code=403,
                )
            if caller == "agent":
                if not session_id:
                    raise ActionRefused("no session to confirm in", status_code=403)
                self._consume(
                    confirmation,
                    session_id=session_id,
                    installation_id=installation_id,
                    name=name,
                    args=args,
                )
            elif caller not in ("person", "app_page"):
                raise ActionRefused("unknown caller", status_code=403)
        fields = await self._fields(installation_id, user_id)
        started = time.monotonic()
        try:
            text = await action.handler(fields, args)
        except ActionError as e:
            if e.needs_reconnect:
                await self.manager.mark_needs_reconnect(
                    installation_id, "credentials_refused", user_id=user_id
                )
            logger.info(
                "connector action %s/%s failed (%s): %s",
                connector.kind, name, e.status, e.message,
            )
            raise ActionRefused(e.message, status_code=e.status) from e
        logger.info(
            "connector action %s/%s by %s ran in %.0f ms",
            connector.kind, name, caller, (time.monotonic() - started) * 1000,
        )
        return text


_actions: ConnectorActions | None = None


def set_actions(actions: ConnectorActions) -> None:
    global _actions
    _actions = actions


def get_actions() -> ConnectorActions:
    if _actions is None:
        raise ActionRefused("connectors not initialized", status_code=503)
    return _actions


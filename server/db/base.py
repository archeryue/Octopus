from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import aiosqlite

from ..capabilities import CAPABILITIES, from_mcp_servers
from ..monitor import Event as _MonEvent
from ..monitor import record as _mon_record
from .schema import _DEFAULT_CAPABILITIES_JSON, _SCHEMA, _SYSTEM_CAPABILITIES_JSON

logger = logging.getLogger(__name__)

# Bounds on the deferred commit (B4). Whichever trips first flushes, so the
# worst case is ~half a second or ~32 messages of transcript at risk from a
# hard kill, instead of an entire turn.
_FLUSH_AFTER_SECONDS = 0.5
_FLUSH_EVERY_APPENDS = 32

# The built-ins that joined the default set after agents existed, oldest
# first. `research` was one; it was removed (native-deep-research.md).
_BACKFILLED_BUILTINS = ("ask_agent", "schedule", "apps", "artifacts")

# What each stamp of the earlier backfill — one step for every built-in, re-run
# on every start — had delivered by the time it was written.
_LEGACY_BUILTIN_STAMPS: dict[str, tuple[str, ...]] = {
    "backfill:builtin_mcp_servers_v3": ("ask_agent", "schedule"),
    "backfill:builtin_mcp_servers_v4": ("ask_agent", "schedule", "apps"),
    "backfill:builtin_mcp_servers_v5": ("ask_agent", "schedule", "apps", "artifacts"),
}


def _load_json_list(raw: Any) -> list[Any]:
    """A JSON-list column as a list, whatever shape the column is in.

    Columns like `agents.subagents` are additive: rows that predate them read
    back NULL, and a hand-edited row can hold anything. A decode failure
    degrades to "none defined" rather than breaking the agent.
    """
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    return value if isinstance(value, list) else []

class DatabaseBase:
    """Connection, transactions and migrations — everything the domain
    mixins stand on.

    Separate from them so the lifecycle has one home: opening the file, the
    pragmas, the deferred-commit bound, the migration ledger. A mixin inherits
    this rather than declaring the attributes it borrows, which keeps the type
    checker honest about what it may touch.
    """

    # Row mappers for the tables more than one domain reads. Each sits beside
    # the column list it consumes — they are one unit, and separating them is
    # how a column gets added to one and not the other.

    @staticmethod
    def _row_to_application(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row[0],
            "name": row[1],
            "description": row[2],
            "icon": row[3],
            "icon_src": row[4],
            "agent_id": row[5],
            "session_id": row[6],
            "app_dir": row[7],
            "entrypoint": row[8],
            "status": row[9],
            "error": row[10],
            "archived": bool(row[11]),
            "created_at": row[12],
            "updated_at": row[13],
            "last_built_at": row[14],
            "pinned": bool(row[15]),
            "pin_order": row[16],
            "user_id": row[17],
            "bundled": row[18],
            "allow_notifications": bool(row[19]),
        }
    @staticmethod
    def _row_to_bg_task(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row[0],
            "session_id": row[1],
            "command": row[2],
            "description": row[3],
            "working_dir": row[4],
            "status": row[5],
            "exit_code": row[6],
            "stdout": row[7] or "",
            "stderr": row[8] or "",
            "truncated": bool(row[9]),
            "started_at": row[10],
            "completed_at": row[11],
        }
    @staticmethod
    def _row_to_connector(row: sqlite3.Row) -> dict[str, Any]:
        try:
            scopes = json.loads(row[5]) if row[5] else []
        except (json.JSONDecodeError, TypeError):
            scopes = []
        return {
            "id": row[0],
            "kind": row[1],
            "label": row[2],
            "auth_type": row[3],
            "external_account_id": row[4],
            "scopes": scopes,
            # row[6] is `enable_by_default`, kept in the schema (SQLite cannot
            # cheaply drop a column) and read by nothing (C8).
            "needs_reconnect": bool(row[7]),
            "token_expires_at": row[8],
            "last_refresh_error_code": row[9],
            "created_at": row[10],
            "user_id": row[11],
        }

    # Column lists and canned SQL shared by the domain mixins.
    #
    # They live on the base rather than each mixin because several genuinely
    # cross domains: deleting a session has to clear its background tasks
    # and application threads, so `sessions` needs those column lists too.
    # Putting them here states that overlap once instead of duplicating the
    # tuples, and every mixin inherits this class anyway.
    _CREDENTIAL_COLS = (
        "c.id",
        "c.backend",
        "c.label",
        "c.auth_type",
        "COALESCE(s.secret_encrypted, c.secret_encrypted) AS secret_encrypted",
        "c.created_at",
        "c.status",
        "c.token_expires_at",
        "c.needs_reconnect",
        "c.last_refresh_error_code",
        # Appended, never inserted: these rows are mapped by POSITION below.
        # It is here because the secret is encrypted with its *owner's* key —
        # a row that cannot say who owns it is a row nothing can decrypt
        # (multi-tenancy.md §4).
        "c.user_id",
        # durable-sign-ins.md §2, §4: a token used until it expires (no
        # refresh token), and when its person was last told it is ending.
        "c.long_lived",
        "c.expiry_notice_at",
    )
    _CONNECTOR_COLS = (
        "id, kind, label, auth_type, external_account_id, scopes, "
        "enable_by_default, needs_reconnect, token_expires_at, "
        "last_refresh_error_code, created_at, "
        # Appended, never inserted — see `_CREDENTIAL_COLS`. Same reason: the
        # stored token is encrypted with its owner's key.
        "user_id"
    )
    _AGENT_COLS = (
        "id, name, description, avatar, system_prompt, model, credential_id, "
        "capabilities, tool_allow, tool_deny, is_system, archived, "
        "created_at, updated_at, backend, subagents, pinned, pin_order, "
        # Appended, never inserted: `_row_to_agent` maps by position.
        "user_id, ledger_sees_others, ledger_shared, channels_may_read"
    )
    # Subquery counting live (non-archived) sessions for an agent — shared
    # by load_agents and get_agent so the UI can show "3 sessions".
    _ACTIVE_SESSION_COUNT = (
        "(SELECT COUNT(*) FROM sessions s "
        " WHERE s.agent_id = a.id AND s.archived = 0)"
    )
    _BG_TASK_COLS = (
        "id, session_id, command, description, working_dir, status, "
        "exit_code, stdout, stderr, truncated, started_at, completed_at"
    )
    _APPLICATION_COLS = (
        "id, name, description, icon, icon_src, agent_id, session_id, "
        "app_dir, entrypoint, status, error, archived, created_at, "
        # Appended, never inserted: `_row_to_application` maps by position.
        "updated_at, last_built_at, pinned, pin_order, user_id, bundled, "
        "allow_notifications"
    )

    # The position after every existing one, for a row being pinned now: it
    # lands at the bottom of the sidebar. A subquery rather than a Python
    # read-then-write so the value is computed inside the statement that
    # uses it. `{table}` is always a literal from this module.
    _NEXT_PIN_ORDER = "(SELECT COALESCE(MAX(pin_order), 0) + 1 FROM {table})"

    # Additive column migrations, as (table, column, DDL). Declared as data so
    # the list reads as an inventory and every entry goes through the same
    # guarded path. Order matters only where a later rebuild would drop a
    # `schedules` columns are applied after the schedule migrations, which
    # rebuild that table.
    _COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
        # Per-backend auth.
        ("sessions", "credential_id", "ALTER TABLE sessions ADD COLUMN credential_id TEXT"),
        # Archived (/reset, the sidebar's archive) — hides the row from the
        # default list, keeps it in the DB.
        ("sessions", "archived",
         "ALTER TABLE sessions ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"),
        # Credential status / refresh tracking (B-4/B-5).
        ("backend_credentials", "status",
         "ALTER TABLE backend_credentials ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"),
        ("backend_credentials", "token_expires_at",
         "ALTER TABLE backend_credentials ADD COLUMN token_expires_at TEXT"),
        ("backend_credentials", "needs_reconnect",
         "ALTER TABLE backend_credentials ADD COLUMN needs_reconnect INTEGER NOT NULL DEFAULT 0"),
        ("backend_credentials", "last_refresh_error_code",
         "ALTER TABLE backend_credentials ADD COLUMN last_refresh_error_code TEXT"),
        # File/image upload.
        ("messages", "attachments", "ALTER TABLE messages ADD COLUMN attachments TEXT"),
        # codex-backend.md §4.1 — DEFAULT backfills existing rows, no behaviour change.
        ("sessions", "backend",
         "ALTER TABLE sessions ADD COLUMN backend TEXT NOT NULL DEFAULT 'claude-code'"),
        # Application archive/restore.
        ("applications", "archived",
         "ALTER TABLE applications ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"),
        # The app's own icon, re-evaluated on each build; NULL until then.
        ("applications", "icon_src", "ALTER TABLE applications ADD COLUMN icon_src TEXT"),
        # When a message was written. No backfill is possible — nothing else
        # recorded per-message time — so rows written before this stay NULL and
        # the UI shows no time for them rather than inventing one.
        ("messages", "created_at", "ALTER TABLE messages ADD COLUMN created_at TEXT"),
        # `/model`: a per-session model, the same shape `backend` already has.
        # NULL means "use the agent's", whose NULL means "backend default".
        ("sessions", "model", "ALTER TABLE sessions ADD COLUMN model TEXT"),
        # sidebar-pins.md — the sidebar shows pinned applications. DEFAULT 1
        # pins every existing app, so the sidebar looks the same the day this
        # lands; `pin_order` is backfilled in `_backfill_pin_order`.
        ("applications", "pinned",
         "ALTER TABLE applications ADD COLUMN pinned INTEGER NOT NULL DEFAULT 1"),
        ("applications", "pin_order", "ALTER TABLE applications ADD COLUMN pin_order INTEGER"),
    )

    # Applied after `_migrate_agents` / the schedule migrations, because those
    # rebuild `schedules` and a column added earlier would not survive the
    # rebuild.
    _LATE_COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
        # Default harness for an agent's new sessions.
        ("agents", "backend",
         "ALTER TABLE agents ADD COLUMN backend TEXT NOT NULL DEFAULT 'claude-code'"),
        # agent-collaboration.md §4.1 — a delegation child points at its parent
        # (SET NULL on parent delete: orphaning beats mass-delete) and carries
        # the original request for the UI header. `origin` gains 'delegation',
        # which is a caller change, not DDL.
        ("sessions", "parent_session_id",
         "ALTER TABLE sessions ADD COLUMN parent_session_id TEXT "
         "REFERENCES sessions(id) ON DELETE SET NULL"),
        ("sessions", "delegation_request",
         "ALTER TABLE sessions ADD COLUMN delegation_request TEXT"),
        # native-subagents.md §6 — '[]' means "the CLI's built-ins only".
        ("agents", "subagents",
         "ALTER TABLE agents ADD COLUMN subagents TEXT NOT NULL DEFAULT '[]'"),
        # app-agent-access.md §3 — names the owning application; `origin` gains
        # 'app' as a caller change.
        ("sessions", "app_id", "ALTER TABLE sessions ADD COLUMN app_id TEXT"),
        # session-rewind.md §4 — six nullable columns on sessions, two on
        # messages. forked_from deliberately has no FK action, so a dangling
        # reference survives a parent delete.
        ("sessions", "forked_from_session_id",
         "ALTER TABLE sessions ADD COLUMN forked_from_session_id TEXT"),
        ("sessions", "fork_after_seq", "ALTER TABLE sessions ADD COLUMN fork_after_seq INTEGER"),
        ("sessions", "fork_needs_replay",
         "ALTER TABLE sessions ADD COLUMN fork_needs_replay INTEGER NOT NULL DEFAULT 0"),
        ("sessions", "fork_metadata", "ALTER TABLE sessions ADD COLUMN fork_metadata TEXT"),
        ("sessions", "fork_revert_record",
         "ALTER TABLE sessions ADD COLUMN fork_revert_record TEXT"),
        ("sessions", "fork_status", "ALTER TABLE sessions ADD COLUMN fork_status TEXT"),
        ("messages", "git_head", "ALTER TABLE messages ADD COLUMN git_head TEXT"),
        ("messages", "git_status_clean",
         "ALTER TABLE messages ADD COLUMN git_status_clean INTEGER"),
        # sidebar-pins.md — as for applications: every existing agent starts
        # pinned, so nothing leaves the sidebar until the user unpins it.
        ("agents", "pinned",
         "ALTER TABLE agents ADD COLUMN pinned INTEGER NOT NULL DEFAULT 1"),
        ("agents", "pin_order", "ALTER TABLE agents ADD COLUMN pin_order INTEGER"),
        # multi-tenancy.md §5 — who owns the row. Seven root tables, plus
        # `sessions`, which breaks the own-it-through-a-foreign-key rule on
        # purpose: its `agent_id` is nullable and the WebSocket fan-out routes
        # by owner on every frame, so one denormalised column beats a join on
        # the hottest path in the product.
        #
        # Nullable with no default and no REFERENCES: the column has to exist
        # before the first user does (this runs on a database that predates
        # accounts entirely), and a NOT NULL would have nothing to put there.
        # `_backfill_owner` fills it in once a user exists; NULL means
        # "belongs to the install", which is what every row is before the
        # upgrade and what no row is after it.
        # skills.md §4 — a skill belongs to one Agent (Archer, 2026-12-13); a
        # database from the account-library build gets the columns here, and
        # its rows their Agent in SkillManager.migrate_per_agent.
        ("skills", "agent_id",
         "ALTER TABLE skills ADD COLUMN agent_id TEXT REFERENCES agents(id) ON DELETE CASCADE"),
        ("skills", "enabled", "ALTER TABLE skills ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1"),
        ("agents", "user_id", "ALTER TABLE agents ADD COLUMN user_id TEXT"),
        ("sessions", "user_id", "ALTER TABLE sessions ADD COLUMN user_id TEXT"),
        # agent-notify.md §8: the person's grant for an app to tell them.
        ("applications", "allow_notifications",
         "ALTER TABLE applications ADD COLUMN allow_notifications INTEGER NOT NULL DEFAULT 0"),
        # harness-errors.md §4.3: a conversation moved to another engine.
        ("sessions", "engine_moved_from",
         "ALTER TABLE sessions ADD COLUMN engine_moved_from TEXT"),
        ("applications", "user_id", "ALTER TABLE applications ADD COLUMN user_id TEXT"),
        ("backend_credentials", "user_id",
         "ALTER TABLE backend_credentials ADD COLUMN user_id TEXT"),
        ("connector_installations", "user_id",
         "ALTER TABLE connector_installations ADD COLUMN user_id TEXT"),
        ("notifiers", "user_id", "ALTER TABLE notifiers ADD COLUMN user_id TEXT"),
        # RFC 7009 endpoint a custom kind may declare, so disconnecting can
        # withdraw the grant at the provider (multi-tenancy-gaps.md C6).
        ("custom_connectors", "revoke_url",
         "ALTER TABLE custom_connectors ADD COLUMN revoke_url TEXT"),
        # What a custom Connector's pages may do without asking each time
        # (mcp-apps-host.md §5): added after its table shipped (2026-12-11).
        ("connector_mcp_servers", "trust",
         "ALTER TABLE connector_mcp_servers ADD COLUMN trust TEXT NOT NULL DEFAULT '{}'"),
        # Who brings a page (plugins.md §3): an Application as well as a
        # Connector (2026-12-12). A row from before is a Connector's.
        ("plugin_views", "provider",
         "ALTER TABLE plugin_views ADD COLUMN provider TEXT NOT NULL DEFAULT 'connector'"),
        ("plugin_views", "provider_id", "ALTER TABLE plugin_views ADD COLUMN provider_id TEXT"),
        # What an Application's pages may do unasked: send (being shown is
        # always allowed for one's own app).
        ("applications", "page_trust",
         "ALTER TABLE applications ADD COLUMN page_trust TEXT NOT NULL DEFAULT '{}'"),
        # deploy-pipeline.md §7.3 — a fire that came due while the install was
        # draining for a release. Set instead of running it; the next process
        # (or the end of the drain) runs it once and clears it. NULL on every
        # existing row: nothing is owed.
        ("schedules", "deferred_fire_at",
         "ALTER TABLE schedules ADD COLUMN deferred_fire_at TEXT"),
        # agent-notify.md §2 — whether a fire may tell the person on their
        # devices. Off on every existing row; the person turns it on.
        ("schedules", "notify",
         "ALTER TABLE schedules ADD COLUMN notify INTEGER NOT NULL DEFAULT 0"),
        # durable-sign-ins.md §2, §4 — a credential used until it expires
        # (none of the existing ones: they refresh), and when its person was
        # told it is ending.
        ("backend_credentials", "long_lived",
         "ALTER TABLE backend_credentials ADD COLUMN long_lived INTEGER NOT NULL DEFAULT 0"),
        ("backend_credentials", "expiry_notice_at",
         "ALTER TABLE backend_credentials ADD COLUMN expiry_notice_at TEXT"),
        # apps-in-the-conversation.md §7 — the slug of a bundled application.
        # NULL on every existing row: every app so far was built by an agent.
        ("applications", "bundled", "ALTER TABLE applications ADD COLUMN bundled TEXT"),
        # ledger-and-agentboard.md §5 — both on for every existing agent: a
        # personal product, one account, one picture.
        ("agents", "ledger_sees_others",
         "ALTER TABLE agents ADD COLUMN ledger_sees_others INTEGER NOT NULL DEFAULT 1"),
        ("agents", "ledger_shared",
         "ALTER TABLE agents ADD COLUMN ledger_shared INTEGER NOT NULL DEFAULT 1"),
    )

    # The tables above, for the backfill and for anything else that has to
    # treat "every owned table" as one list rather than eight literals.
    OWNED_TABLES: tuple[str, ...] = (
        "agents",
        "sessions",
        "applications",
        "artifacts",
        "artifact_versions",
        "app_cards",
        "backend_credentials",
        "connector_installations",
        "notifiers",
        "agent_notifications",
        "app_notifications",
        "ledger_items",
        "ledger_events",
        "preferences",
        "skills",
        "skill_proposals",
        "channels",
        "channel_connections",
        "plugin_views",
        "usage_records",
    )

    # Deliberately NOT owned: `connector_oauth_clients` and `custom_connectors`
    # are install-level configuration — an OAuth app registration and a
    # connector kind, both of which an admin sets up once for everybody, and
    # both keyed by `kind` alone. The per-account half is
    # `connector_installations` (multi-tenancy.md §5). Nor is `web_push_keys`:
    # the install's one VAPID key pair, which every account's devices
    # subscribe with (browser-notifications.md); the subscriptions themselves
    # are `notifiers` rows, which are owned.


    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._dirty: bool = False
        self._closed: bool = False
        self._pending_appends: int = 0
        self._last_flush: float = time.monotonic()
        # Work that has to unwind before the connection goes away; see
        # `add_close_hook`.
        self._close_hooks: list[Callable[[], Awaitable[None]]] = []
        # Session id → owner, for the history kept in the owner's runtime
        # (db/history.py), and whether this process reads the legacy table.
        self._owners: dict[str, str | None] = {}
        self._history_legacy: bool = False

    async def initialize(self) -> None:
        self._conn = await aiosqlite.connect(self._db_path)
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA foreign_keys=ON")
        # Wait rather than fail if another connection holds the write lock —
        # the CLI's own tooling and the test suite both open this file, and the
        # default is to raise "database is locked" immediately (B5).
        await self.conn.execute("PRAGMA busy_timeout=5000")
        # NORMAL is the standard pairing with WAL: a commit does not fsync, so
        # a crash can lose the last commits but cannot corrupt the database.
        # Stated explicitly because the durability story below (the timed
        # flush) depends on knowing which it is.
        await self.conn.execute("PRAGMA synchronous=NORMAL")
        await self.conn.executescript(_SCHEMA)
        await self._apply_migrations()
        await self.conn.commit()

    async def schema_fingerprint(self) -> str:
        """A short digest of the migrations ledger, for `/health`
        (deploy-pipeline.md §7.1): two databases at the same schema report the
        same value. Also the query that proves the database answers."""
        cursor = await self.conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )
        versions = "\n".join(row[0] for row in await cursor.fetchall())
        return hashlib.sha256(versions.encode()).hexdigest()[:12]

    async def _stamp(self, version: str) -> None:
        """Record a migration as applied. The ledger exists so "what has run"
        is a fact in the database rather than an inference from the schema."""
        await self.conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, datetime.now(UTC).isoformat()),
        )

    async def _make_index_per_user(self, name: str, definition: str) -> None:
        """Rebuild a unique index so it is unique per account, not per box.

        Guarded on the index's own SQL rather than on a ledger stamp, because
        the question "is this index already per-user" has an answer in the
        database and a stamp is only a claim about one. Idempotent either way;
        the stamp is still written, so the ledger records the migration ran.
        """
        cur = await self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
            (name,),
        )
        row = await cur.fetchone()
        if row and row[0] and "user_id" not in row[0]:
            await self.conn.execute(f"DROP INDEX {name}")  # noqa: S608
            await self.conn.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {name} {definition}"  # noqa: S608
            )
            logger.info("migration applied: %s -> per user", name)
        await self._stamp(f"index:{name}_per_user")

    async def _add_column(self, table: str, column: str, ddl: str) -> None:
        """Apply one additive column migration, guarded by introspection.

        This replaces `try: ALTER ...; except Exception: pass`. SQLite has no
        `ADD COLUMN IF NOT EXISTS`, and the old form papered over that by
        swallowing *every* exception — a misspelled column, a renamed table, a
        locked database and a full disk all looked identical to "already
        applied", so a broken migration silently no-opped and resurfaced much
        later as an inexplicably missing column. Asking `PRAGMA table_info`
        first means the expected case is tested for, and anything else raises.

        Stamping after a column is found to *already* exist is deliberate: on a
        database that predates the ledger the column is the evidence, so we
        record what we verified rather than assuming a clean history.
        """
        if await self._has_column(table, column):
            await self._stamp(f"column:{table}.{column}")
            return
        await self.conn.execute(ddl)
        await self._stamp(f"column:{table}.{column}")
        logger.info("migration applied: %s.%s", table, column)

    async def _apply_migrations(self) -> None:
        """Bring an existing database up to the current schema.

        Idempotent and safe on every boot. Every step either verifies it has
        already been applied or applies it; nothing is inferred from a
        swallowed exception, so a genuine DDL failure now propagates instead of
        masquerading as "already done".
        """
        for table, column, ddl in self._COLUMN_MIGRATIONS:
            await self._add_column(table, column, ddl)

        # Before anything below writes an agent row: from here on what an agent
        # may do is `capabilities`; `mcp_servers` is legacy (octo-cli.md §8.2).
        await self._migrate_capabilities()
        await self._migrate_octo_writes_skills()
        await self._migrate_octo_creates()
        await self._migrate_octo_acts()
        await self._migrate_every_agent_every_capability()

        # Storage split (B-4): copy pre-split secrets into their own table.
        # New writes go there directly; this is a one-off catch-up, and
        # INSERT OR IGNORE makes re-running a no-op. Kept in a try because it
        # reads a legacy column that fresh databases do not have at all — the
        # one place where "the statement may be invalid here" is the expected
        # case rather than a bug, so it logs instead of passing silently.
        try:
            await self.conn.execute(
                "INSERT OR IGNORE INTO credential_secrets "
                "(credential_id, secret_encrypted) "
                "SELECT id, secret_encrypted FROM backend_credentials"
            )
            await self._stamp("backfill:credential_secrets")
        except Exception:
            logger.exception("credential storage-split backfill failed")

        # The applications name index was originally unconditional, which
        # reserved a name forever: archiving an app then blocked reusing it.
        # Rebuild it live-only (the same rule agents use). Guarded on the
        # index's own SQL, so it runs exactly once.
        cur = await self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND name = 'applications_name_unique'"
        )
        row = await cur.fetchone()
        if row and row[0] and "archived" not in row[0]:
            await self.conn.execute("DROP INDEX applications_name_unique")
            await self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS applications_name_unique"
                " ON applications(name COLLATE NOCASE) WHERE archived = 0"
            )
            logger.info("migration applied: applications_name_unique -> live-only")
        await self._stamp("index:applications_name_unique_live_only")


        await self._migrate_agents()
        await self._migrate_schedule_recurrence()
        await self._migrate_schedule_run_at()

        for table, column, ddl in self._LATE_COLUMN_MIGRATIONS:
            await self._add_column(table, column, ddl)
        # A skill's name is one per Agent, not per account: after the columns,
        # since the index names `agent_id`.
        await self.conn.execute("DROP INDEX IF EXISTS skills_name_live")
        await self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS skills_name_per_agent "
            "ON skills(agent_id, name) WHERE archived = 0"
        )
        await self._migrate_channels_may_read()
        await self._migrate_one_app_per_channel()

        # After the columns, necessarily: these indexes name `user_id`, which
        # the loop above is what adds to a database that predates accounts.
        # Placed earlier they fail with "no such column" on exactly the
        # installs the migration exists for — which is how the pre-pins fixture
        # found it.
        #
        # Unique per *account* (multi-tenancy.md §5). A name or an external
        # account reserved across the whole box would mean the second person who
        # wants an app called "Notes", an agent called "Octo", or their own
        # GitHub connected cannot have one — and would be told, in a message
        # about a conflict, that somebody else already does.
        # `COALESCE(user_id, '')` and not the bare column: in a UNIQUE index
        # SQLite holds that NULL is not equal to NULL, so indexing the column
        # itself would drop the constraint entirely for the era where every row
        # has `user_id IS NULL` — the pre-accounts install, where these
        # constraints have always held. Found by the connector dedupe test, and
        # true of all three.
        # Two tables briefly carried `user_id` before it was settled that a
        # connector kind and its OAuth client are install-level (see
        # OWNED_TABLES). A column nothing reads is a column that will one day be
        # read by mistake, so it goes. Guarded on its presence, and after the
        # ADD loop above so the two cannot fight over the same database.
        for table in ("custom_connectors", "connector_oauth_clients"):
            if await self._has_column(table, "user_id"):
                await self.conn.execute(
                    f"ALTER TABLE {table} DROP COLUMN user_id"  # noqa: S608
                )
                logger.info("migration applied: %s.user_id dropped", table)
        await self._stamp("drop:connector_config_user_id")

        await self._make_index_per_user(
            "applications_name_unique",
            "ON applications(COALESCE(user_id, ''), name COLLATE NOCASE)"
            " WHERE archived = 0",
        )
        await self._make_index_per_user(
            "agents_name_unique",
            "ON agents(COALESCE(user_id, ''), name) WHERE archived = 0",
        )
        await self._make_index_per_user(
            "connector_installations_account_unique",
            "ON connector_installations(COALESCE(user_id, ''), kind,"
            " external_account_id) WHERE external_account_id IS NOT NULL",
        )

        # One row per bundled app per account, archived or not — archiving is
        # how a user puts one away, so the startup install must find the
        # archived row and leave it there rather than install a second.
        await self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS applications_bundled_unique"
            " ON applications(COALESCE(user_id, ''), bundled)"
            " WHERE bundled IS NOT NULL"
        )
        await self._stamp("index:applications_bundled_unique")

        await self._backfill_pin_order()

        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_forked_from "
            "ON sessions(forked_from_session_id)"
        )
        await self._stamp("index:idx_sessions_forked_from")

        # Native deep research was removed (2026-12-04): both harnesses search
        # and read the web in an ordinary turn, so a separate fan-out pipeline
        # (and its ~$3 a run) bought nothing a turn doesn't already do
        # (native-deep-research.md, "Removed"). Its job table goes: the rows
        # were progress records for runs that are over. Its tool name left every
        # agent with `mcp_servers` (`_migrate_capabilities`). The report files
        # written under each account's `research/` directory are the user's,
        # and stay.
        await self.conn.execute("DROP TABLE IF EXISTS research_jobs")
        await self._stamp("drop:research")

        # The Telegram bridge was removed (2026-09-25). Octopus is usable from a
        # phone browser directly, which is what the bridge existed to provide;
        # the "an agent can be @-mentioned on a platform that has bots" idea
        # that might replace it is a different design, not this table.
        #
        # Dropped rather than left behind: a table nothing reads is a question
        # every future reader has to answer. The rows were chat->agent bindings
        # — routing state, regenerated by re-binding a chat — so there is
        # nothing here a user would miss.
        await self.conn.execute("DROP TABLE IF EXISTS bridge_mappings")
        await self._stamp("drop:bridge_mappings")

    async def _set_pinned(self, table: str, row_id: str, pinned: bool) -> None:
        """Pin a row to the sidebar (at the bottom) or unpin it.

        Unpinning leaves `pin_order` alone — it only means something while
        pinned, and pinning again always appends, because an item coming back
        to the sidebar is news and belongs where the eye lands last.
        """
        await self._ensure_connected()
        if pinned:
            await self.conn.execute(
                f"UPDATE {table} SET pinned = 1, "
                f"pin_order = {self._NEXT_PIN_ORDER.format(table=table)} "
                "WHERE id = ? AND pinned = 0",
                (row_id,),
            )
        else:
            await self.conn.execute(
                f"UPDATE {table} SET pinned = 0 WHERE id = ?", (row_id,)
            )
        await self.conn.commit()

    async def _reorder_pins(self, table: str, ordered_ids: list[str]) -> None:
        """Lay the pinned rows out in `ordered_ids` order.

        Any pinned, live row the list doesn't name — pinned from another tab
        after this one last looked — keeps its relative order and follows
        the named ones, so a reorder never drops someone else's pin.
        """
        await self._ensure_connected()
        cursor = await self.conn.execute(
            f"SELECT id FROM {table} WHERE pinned = 1 AND archived = 0 "
            "ORDER BY pin_order, created_at, id"
        )
        named = set(ordered_ids)
        rest = [r[0] for r in await cursor.fetchall() if r[0] not in named]
        for position, row_id in enumerate([*ordered_ids, *rest], start=1):
            await self.conn.execute(
                f"UPDATE {table} SET pin_order = ? WHERE id = ?",
                (position, row_id),
            )
        await self.conn.commit()

    async def _migrate_octo_writes_skills(self) -> None:
        """The system agent, Octo, may write skills (skills.md §2.2): added to
        the existing one once. (Since 2026-12-22 every Agent may, given by
        `_migrate_every_agent_every_capability`.) A capability the release before
        does not know is dropped when it reads the list
        (`capabilities.normalize`)."""
        await self._grant_octo_once("migrate:octo_writes_skills", ("skills",))

    async def _migrate_octo_creates(self) -> None:
        """Octo may make Agents and apps (octo-cli.md §8.10), added to the
        existing one once, as `skills` was."""
        await self._grant_octo_once("migrate:octo_creates", ("create_agents", "create_apps"))

    async def _migrate_octo_acts(self) -> None:
        """Octo, the account's operations agent, acts for its person in Octopus
        (octo-cli.md §8.11: everything the person can do but signing in) — given
        once, so a person who takes it away keeps it away."""
        await self._grant_octo_once("migrate:octo_acts", ("act_for_you",))

    async def _migrate_every_agent_every_capability(self) -> None:
        """Every Agent may do everything through `octox` by default (Archer,
        2026-12-22; octo-cli.md §8.14): every capability given once to every
        existing Agent of every account, so one its person switches off
        afterwards stays off."""
        await self._grant_once(
            "migrate:every_agent_every_capability", tuple(CAPABILITIES), every_agent=True
        )

    async def _grant_octo_once(self, stamp: str, granted: tuple[str, ...]) -> None:
        """Add `granted` to every system agent's capabilities, once per
        install: taken away by its person afterwards, they stay away."""
        await self._grant_once(stamp, granted, every_agent=False)

    async def _grant_once(self, stamp: str, granted: tuple[str, ...], *, every_agent: bool) -> None:
        """Add `granted` to the system agents' (or every agent's)
        capabilities, once per install: taken away by its person afterwards,
        they stay away."""
        if await self._stamped(stamp):
            return
        cursor = await self.conn.execute(
            "SELECT id, capabilities FROM agents"
            + ("" if every_agent else " WHERE is_system = 1")
        )
        for agent_id, raw in list(await cursor.fetchall()):
            try:
                caps = json.loads(raw) if raw else []
            except ValueError:
                caps = []
            missing = [c for c in granted if isinstance(caps, list) and c not in caps]
            if isinstance(caps, list) and missing:
                await self.conn.execute(
                    "UPDATE agents SET capabilities = ? WHERE id = ?",
                    (json.dumps([*caps, *missing]), agent_id),
                )
        await self._stamp(stamp)
        await self.conn.commit()

    async def _migrate_channels_may_read(self) -> None:
        """Let Channels read every existing agent's work, except an agent its
        person already made private (`ledger_shared` off): a setting they never
        saw must not open what they closed (channels.md §6). In one commit, so
        a boot cut short cannot leave the column there and the answer wrong."""
        if not await self._has_column("agents", "channels_may_read"):
            await self.conn.execute(
                "ALTER TABLE agents ADD COLUMN channels_may_read INTEGER NOT NULL DEFAULT 1"
            )
            await self.conn.execute(
                "UPDATE agents SET channels_may_read = 0 WHERE ledger_shared = 0"
            )
            logger.info("migration applied: agents.channels_may_read")
        await self._stamp("column:agents.channels_may_read")

    async def _migrate_one_app_per_channel(self) -> None:
        """A Channel used to hold any number of apps; now it is one
        (channels.md §2). Each app that was on one gets a Channel of its own,
        under the app's id, with the name it calls itself and the same Agents,
        so whatever it holds (its tokens, its person, its threads) stays good.
        A conversation goes to the app that began it, and a Channel with no app
        on it, which reached nobody, goes. Nothing here depends on whether it
        has run: a rollback to the release before may make the old shape again.
        """
        c = self.conn
        rows = await (
            await c.execute(
                "SELECT k.id, k.label, k.config, c.user_id, c.agents, k.created_at, "
                "o.metadata FROM channel_connections k JOIN channels c ON c.id = k.channel_id "
                "LEFT JOIN oauth_clients o ON o.id = json_extract(k.config, '$.client_id') "
                "WHERE k.id != k.channel_id"
            )
        ).fetchall()
        for kid, label, config, user_id, agents, created_at, metadata in rows:
            kept = json.loads(config)
            uris = json.loads(metadata).get("redirect_uris") if metadata else None
            if uris:
                # What tells one app from another that says the same name.
                kept["host"] = urlsplit(uris[0]).hostname or ""
            await c.execute(
                "INSERT INTO channels (id, user_id, name, agents, created_at) VALUES (?, ?, ?, ?, ?)",
                (kid, user_id, label, agents, created_at),
            )
            await c.execute(
                "UPDATE channel_connections SET channel_id = ?, config = ? WHERE id = ?",
                (kid, json.dumps(kept), kid),
            )
        if rows:
            # By its first exchange; one that never had any, by its first thread.
            await c.execute(
                "UPDATE channel_conversations SET channel_id = COALESCE("
                "(SELECT e.connection_id FROM channel_exchanges e "
                " WHERE e.conversation_id = channel_conversations.id ORDER BY e.started_at LIMIT 1), "
                "(SELECT a.connection_id FROM channel_addresses a "
                " WHERE a.conversation_id = channel_conversations.id LIMIT 1), channel_id) "
                "WHERE channel_id NOT IN (SELECT id FROM channel_connections)"
            )
            logger.info("migration applied: %d apps given a Channel of their own", len(rows))
        await c.execute("DELETE FROM channels WHERE id NOT IN (SELECT id FROM channel_connections)")
        await self._stamp("split:channels_one_app")

    async def _backfill_pin_order(self) -> None:
        """Give every agent and application without a sidebar position one.

        Rows that predate `pin_order` read back NULL. They are numbered in the
        order the sidebar already showed them (the Default Agent first, then
        by creation), after any row that already has a position, so the
        first boot on this schema changes nothing the user can see. Rows
        written since always carry a position, so re-running touches nothing.
        """
        for table, order_by in (
            ("agents", "is_system DESC, created_at, id"),
            ("applications", "created_at, id"),
        ):
            await self.conn.execute(
                f"""
                UPDATE {table} SET pin_order = (
                    SELECT base + rn FROM (
                        SELECT id,
                               ROW_NUMBER() OVER (ORDER BY {order_by}) AS rn,
                               (SELECT COALESCE(MAX(pin_order), 0)
                                  FROM {table}) AS base
                          FROM {table} WHERE pin_order IS NULL
                    ) AS numbered WHERE numbered.id = {table}.id
                )
                WHERE pin_order IS NULL
                """
            )
            await self._stamp(f"backfill:{table}_pin_order")

    async def _stamped(self, version: str) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ?", (version,)
        )
        return await cursor.fetchone() is not None

    async def _backfill_builtin_once(self, name: str) -> None:
        """Add built-in `name` to every agent that predates it, the first time
        this install starts with it, and never again.

        Once, not on every start: the tool list is the owner's to edit, and a
        backfill that re-ran on every start put back each tool they had taken
        off. A tool the earlier all-at-once backfill already delivered counts
        as delivered (`_LEGACY_BUILTIN_STAMPS`)."""
        version = f"backfill:builtin_mcp_server:{name}"
        if await self._stamped(version):
            return
        for legacy, names in _LEGACY_BUILTIN_STAMPS.items():
            if name in names and await self._stamped(legacy):
                await self._stamp(version)
                return
        await self._backfill_builtin_mcp_servers((name,))
        await self._stamp(version)

    async def _backfill_builtin_mcp_servers(self, names: tuple[str, ...]) -> None:
        cursor = await self.conn.execute("SELECT id, mcp_servers FROM agents")
        rows = list(await cursor.fetchall())
        for agent_id, raw in rows:
            try:
                current = json.loads(raw) if raw else []
            except json.JSONDecodeError:
                # A corrupted blob is left alone — manual rescue from
                # SQLite is safer than guessing what the user meant.
                continue
            if not isinstance(current, list):
                continue
            added = False
            for name in names:
                if name not in current:
                    current.append(name)
                    added = True
            if added:
                await self.conn.execute(
                    "UPDATE agents SET mcp_servers = ? WHERE id = ?",
                    (json.dumps(current), agent_id),
                )

    async def _migrate_capabilities(self) -> None:
        """`agents.capabilities` is filled from `agents.mcp_servers`, once.

        The six built-in MCP namespaces an agent listed are now `octox`
        capabilities (octo-cli.md §8.2): `ask_agent` is `delegate`, the rest
        keep their names, and a name with nothing behind it (`viewer`,
        `research`) is dropped. A database made after this release has the
        column from its CREATE TABLE and agents made with it, so the conversion
        only changes rows that predate it; it runs once, by its stamp.

        The built-ins that reached older agents by backfill are delivered
        first, as they would have been on this start, so an install that
        skipped releases converts what its agents would have had. A blob that
        does not decode gave its agent no tools, and converts to no
        capabilities rather than to a guess.

        `mcp_servers` itself stays, frozen: migrations only add, so the release
        before this one still starts here after a rollback (deploy-pipeline.md
        §4), and finds each agent's tools as they were on the day it moved.
        """
        if await self._stamped("migrate:agents_capabilities"):
            return
        for name in _BACKFILLED_BUILTINS:
            await self._backfill_builtin_once(name)
        await self._add_column(
            "agents",
            "capabilities",
            "ALTER TABLE agents ADD COLUMN capabilities TEXT NOT NULL "
            f"DEFAULT '{_DEFAULT_CAPABILITIES_JSON}'",
        )
        cursor = await self.conn.execute("SELECT id, mcp_servers FROM agents")
        converted = 0
        for agent_id, raw in list(await cursor.fetchall()):
            try:
                names = json.loads(raw) if raw else []
            except (json.JSONDecodeError, TypeError):
                names = []
            if not isinstance(names, list):
                names = []
            capabilities = from_mcp_servers(n for n in names if isinstance(n, str))
            await self.conn.execute(
                "UPDATE agents SET capabilities = ? WHERE id = ?",
                (json.dumps(capabilities), agent_id),
            )
            converted += 1
        await self._stamp("migrate:agents_capabilities")
        await self.conn.commit()
        logger.info(
            "migration applied: agents.mcp_servers -> capabilities (%d agents)", converted
        )

    async def _migrate_schedule_recurrence(self) -> None:
        """Schedules gained cron/timezone/recurrence_label and `interval_seconds`
        became nullable (natural-language + time-of-day scheduling), then later
        an `origin_session_id` (a `/schedule` created in a chat remembers its
        session so fires append into that conversation). Rebuild the table once
        for the recurrence shape — guarded on the `cron` column being absent —
        then additively ensure the origin column. Fresh DBs (already the full
        shape from _SCHEMA) and re-boots no-op. Runs after `_migrate_agents`, so
        the table already has `agent_id` and no `session_id`. Existing rows are
        interval schedules: cron/timezone/recurrence_label stay NULL and the UI
        formats interval_seconds."""
        if not await self._has_column(
            "schedules", "cron"
        ) and await self._has_column("schedules", "interval_seconds"):
            await self.conn.executescript(
                """
                CREATE TABLE schedules__rec (
                    id TEXT PRIMARY KEY,
                    agent_id TEXT REFERENCES agents(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    interval_seconds INTEGER,
                    cron TEXT,
                    timezone TEXT,
                    recurrence_label TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_run_at TEXT
                );
                INSERT INTO schedules__rec
                    (id, agent_id, name, prompt, interval_seconds, enabled,
                     created_at, last_run_at)
                    SELECT id, agent_id, name, prompt, interval_seconds, enabled,
                           created_at, last_run_at FROM schedules;
                DROP TABLE schedules;
                ALTER TABLE schedules__rec RENAME TO schedules;
                """
            )
        # origin_session_id is additive on top of the recurrence shape. Guarded
        # so re-running (and fresh DBs that already have it from _SCHEMA) no-op.
        if not await self._has_column("schedules", "origin_session_id"):
            await self.conn.execute(
                "ALTER TABLE schedules ADD COLUMN origin_session_id TEXT"
            )

    async def _migrate_schedule_run_at(self) -> None:
        """Add run_at column to schedules (one-time schedule support). Fresh DBs
        already have it from _SCHEMA; re-runs are no-ops."""
        if not await self._has_column("schedules", "run_at"):
            await self.conn.execute(
                "ALTER TABLE schedules ADD COLUMN run_at TEXT"
            )
            await self.conn.commit()
        # Which session the last fire ran in. Additive; NULL on every
        # pre-existing row means "we don't know", which both readers handle.
        if not await self._has_column("schedules", "last_run_session_id"):
            await self.conn.execute(
                "ALTER TABLE schedules ADD COLUMN last_run_session_id TEXT"
            )
            await self.conn.commit()

    async def _column_info(self, table: str) -> list[tuple[Any, ...]]:
        cursor = await self.conn.execute(f"PRAGMA table_info({table})")
        return list(await cursor.fetchall())

    async def _has_column(self, table: str, column: str) -> bool:
        return any(row[1] == column for row in await self._column_info(table))

    async def _column_is_not_null(self, table: str, column: str) -> bool:
        # PRAGMA table_info row: (cid, name, type, notnull, dflt_value, pk)
        for row in await self._column_info(table):
            if row[1] == column:
                return bool(row[3])
        return False

    async def _migrate_agents(self) -> None:
        """First-class Agents refactor migration (agent-refactor.md §4.5).

        Adds agent ownership to sessions and schedules,
        creates the protected Default Agent, and backfills every
        pre-existing row to it. Idempotent: safe on every boot, a second
        run no-ops (system agent present, no null agent_id rows, the
        column-shape rebuilds already applied). `schedules.session_id`
        and the schedules table's old shape are removed by
        table-rebuild rather than ALTER … DROP/MODIFY, because SQLite
        forbids dropping a column that's part of a foreign key and can't
        relax NOT NULL in place.
        """
        # 1. Additive columns (wrapped — SQLite has no IF NOT EXISTS for ALTER).
        #    Adding a column with a REFERENCES clause is allowed because the
        #    default value is NULL.
        for table, column, ddl in (
            (
                "sessions",
                "agent_id",
                "ALTER TABLE sessions ADD COLUMN agent_id TEXT "
                "REFERENCES agents(id) ON DELETE CASCADE",
            ),
            (
                "sessions",
                "origin",
                "ALTER TABLE sessions ADD COLUMN origin TEXT NOT NULL DEFAULT 'user'",
            ),
            (
                "schedules",
                "agent_id",
                "ALTER TABLE schedules ADD COLUMN agent_id TEXT "
                "REFERENCES agents(id) ON DELETE CASCADE",
            ),
        ):
            # Asked, not attempted-and-swallowed: `except Exception: pass` around
            # an ALTER absorbs a typo'd column, a locked database and a full disk
            # as readily as the "column already exists" it was written for
            # (polish-2026-09.md §3 A3).
            if not await self._has_column(table, column):
                await self.conn.execute(ddl)

        # 2. The protected Default Agent — exactly one, created once.
        cursor = await self.conn.execute(
            "SELECT id FROM agents WHERE is_system = 1 LIMIT 1"
        )
        row = await cursor.fetchone()
        if row is None:
            default_id = uuid.uuid4().hex[:12]
            now = datetime.now(UTC).isoformat()
            await self.conn.execute(
                "INSERT INTO agents "
                "(id, name, description, system_prompt, capabilities, "
                " is_system, created_at, updated_at) "
                "VALUES (?, 'Octo', '', '', ?, 1, ?, ?)",
                (default_id, _SYSTEM_CAPABILITIES_JSON, now, now),
            )
        else:
            default_id = row[0]
            # One-time rename of the auto-created system agent from its old
            # 'Default' name to 'Octo'. Guarded on the exact old name so a
            # user-renamed system agent is left alone; try/except so it no-ops
            # if an agent named 'Octo' already exists (unique-name index).
            try:
                await self.conn.execute(
                    "UPDATE agents SET name = 'Octo' "
                    "WHERE id = ? AND name = 'Default'",
                    (default_id,),
                )
            except sqlite3.IntegrityError:
                # An agent already holds the name 'Octo' (unique-name index).
                # Leave the system agent's old name rather than fail the boot.
                logger.info(
                    "system agent kept its old name: 'Octo' is already taken"
                )

        # 3. Backfill sessions → Default Agent. (origin defaults to 'user'.)
        await self.conn.execute(
            "UPDATE sessions SET agent_id = ? WHERE agent_id IS NULL",
            (default_id,),
        )

        # 4. Schedules: derive agent_id through the (about-to-be-removed)
        #    session_id, then rebuild the table without it. Guarded on the
        #    presence of session_id so it runs exactly once.
        if await self._has_column("schedules", "session_id"):
            await self.conn.execute(
                "UPDATE schedules SET agent_id = ("
                "  SELECT s.agent_id FROM sessions s WHERE s.id = schedules.session_id"
                ") WHERE agent_id IS NULL"
            )
            # Orphans whose session was deleted fall back to Default.
            await self.conn.execute(
                "UPDATE schedules SET agent_id = ? WHERE agent_id IS NULL",
                (default_id,),
            )
            await self.conn.executescript(
                """
                CREATE TABLE schedules__new (
                    id TEXT PRIMARY KEY,
                    agent_id TEXT REFERENCES agents(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    interval_seconds INTEGER NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_run_at TEXT
                );
                INSERT INTO schedules__new
                    (id, agent_id, name, prompt, interval_seconds, enabled,
                     created_at, last_run_at)
                    SELECT id, agent_id, name, prompt, interval_seconds, enabled,
                           created_at, last_run_at FROM schedules;
                DROP TABLE schedules;
                ALTER TABLE schedules__new RENAME TO schedules;
                """
            )

    async def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        """Run and read in one step. A write's `RETURNING` rows have to be: until
        they are read the write is still in progress, and another coroutine's
        commit in between is refused."""
        await self._ensure_connected()
        return list(await self.conn.execute_fetchall(sql, params))

    async def _write(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        await self._ensure_connected()
        cursor = await self.conn.execute(sql, params)
        await self.conn.commit()
        return cursor.rowcount

    async def _ensure_connected(self) -> None:
        # A closed Database is dead — never silently re-open. The
        # previous "reconnect" path was load-bearing for nothing in
        # production and was the root cause of a pytest atexit hang:
        # tests that closed the DB still had pending consumer tasks
        # that would call flush() during loop teardown, the reconnect
        # spawned a brand-new aiosqlite worker thread right before
        # the loop died, and that orphaned non-daemon thread pinned
        # the process. We raise CancelledError so in-flight callers
        # (e.g. session_manager._consume_message) exit cleanly via
        # their existing CancelledError handling.
        if self._closed:
            raise asyncio.CancelledError("Database is closed")
        assert self._conn is not None, "Database not initialized"

    def add_close_hook(self, hook: Callable[[], Awaitable[None]]) -> None:
        """Register work to unwind *before* this connection goes away.

        The database is the resource; whoever holds long-running work against
        it has to be given the chance to finish that work while the connection
        still answers. A turn in flight is the case this exists for: cancelled
        after the connection is gone, its own `finally` — which flushes and
        broadcasts — has nothing to await and nothing to cancel it, so the event
        loop stops making progress instead of failing. Cancelled *before*, it
        unwinds normally.

        Hooks run in reverse registration order, like a stack of context
        managers, and a hook that raises is logged rather than allowed to leave
        the connection open.
        """
        self._close_hooks.append(hook)

    async def close(self) -> None:
        """Unwind the hooks, commit, then close. The flag goes up *before* the
        connection is torn down, deliberately.

        `await self.conn.close()` yields, and in that window a task that was
        waiting elsewhere can reach `_ensure_connected`, find `_closed` still
        False, and submit work to an aiosqlite worker thread that is stopping.
        That future is never resolved by anyone: the task cannot be cancelled
        out of it either, so the *loop* cannot finish tearing down, and what you
        see is a test run — or a shutdown — that stops making progress instead
        of failing. Setting the flag first turns that window into the
        `CancelledError` the callers already handle.

        The commit below goes through `self.conn` rather than
        `_ensure_connected`, so closing can still flush what it has to.
        """
        hooks, self._close_hooks = list(self._close_hooks), []
        for hook in reversed(hooks):
            try:
                await hook()
            except Exception:
                logger.exception("close hook failed")
        self._closed = True
        if self._conn:
            if self._dirty:
                await self.conn.commit()
                self._dirty = False
            await self.conn.close()
            self._conn = None

    async def flush(self) -> None:
        """Commit pending writes."""
        await self._ensure_connected()
        if self._dirty:
            await self.conn.commit()
            self._dirty = False
            pending, waited = self._pending_appends, time.monotonic() - self._last_flush
            self._pending_appends = 0
            self._last_flush = time.monotonic()
            _mon_record(_MonEvent(
                kind="db_flush",
                duration_ms=waited * 1000,
                ok=True,
                detail={"rows": pending},
            ))

    async def _maybe_flush(self) -> None:
        """Commit if the pending batch has grown old or large enough.

        `append_message` sets `_dirty` and defers the commit, which is the right
        trade for a per-token-ish append path — but it was unbounded. Only three
        call sites flushed explicitly and no timer existed, so a hard kill lost
        everything since the last incidental flush, and a long tool-heavy turn
        with no intervening read lost the most. The production WAL sitting at
        7 MB was this batching visible on disk.

        Whichever bound trips first wins, so the exposure is sub-second in wall
        time and bounded in rows regardless of traffic shape (B4). Note reads
        also flush — `load_messages` calls flush() for write-visibility — so in
        practice this is the floor, not the only trigger.
        """
        if not self._dirty:
            return
        if (
            self._pending_appends >= _FLUSH_EVERY_APPENDS
            or (time.monotonic() - self._last_flush) >= _FLUSH_AFTER_SECONDS
        ):
            await self.flush()

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "Database not initialized"
        return self._conn

    async def _count(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """One `SELECT COUNT(*)`, as an int.

        An aggregate returns exactly one row, which is what the callers that
        used to `execute` / `fetchone` / `row[0]` were each relying on without
        saying so. Said here once, and phrased as the one thing they all want.
        """
        await self._ensure_connected()
        cursor = await self.conn.execute(sql, params)
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

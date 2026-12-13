import logging
import os
from typing import Any

from pydantic import model_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)

# Settings that existed and were removed with the feature they configured.
# Still accepted — and ignored, with a warning — because an install's `.env`
# may name one, and pydantic-settings refuses an unknown key from a `.env`
# file outright: an upgrade would otherwise not start over a line that no
# longer means anything. Name -> what removed it.
RETIRED_SETTINGS: dict[str, str] = {
    "research_dir": "native deep research, removed 2026-12-04",
    "research_max_concurrent_jobs": "native deep research, removed 2026-12-04",
    "research_job_timeout_seconds": "native deep research, removed 2026-12-04",
}

# Where each path setting lands under `OCTOPUS_DATA_DIR` (deploy-pipeline.md
# §5.3). The names are the layout a deployed install already uses, so pointing
# an existing install at its directory changes nothing; what it adds is that a
# path nobody remembered to set — `fork_dir` was one — lands inside the data
# directory instead of somewhere the container does not mount.
# tests/test_config.py fails for a path setting that is missing from this map.
DATA_DIR_LAYOUT: dict[str, str] = {
    "db_path": "octopus.db",
    "metrics_db_path": "octopus-metrics.db",
    "history_db_path": "octopus-history.db",
    "master_key_file": "master.key",
    "users_root": "users",
    "attachments_dir": "attachments",
    "large_prompts_dir": "large-prompts",
    "codex_home_dir": "codex",
    "antigravity_home_dir": "antigravity",
    "agents_dir": "agents",
    "skills_dir": "skills",
    "applications_dir": "applications",
    "fork_dir": "fork",
    "default_working_dir": "workspace",
    "deploy_token_file": "deploy-token",
}


class Settings(BaseSettings):
    auth_token: str = "changeme"
    # The handle the sidebar's account row shows. It used to show `auth_token`
    # itself — on the reasoning that in single-user mode the token *is* the
    # identity — which meant anyone who saw the screen had the credential: a
    # screenshot, a shared window, someone walking past. A label identifies the
    # operator without being a secret, so it can be read out loud.
    user_label: str = "octopus"
    # The key that wraps every user's data key (multi-tenancy.md §4). Set
    # `OCTOPUS_MASTER_KEY` to hand it in from a secret manager; leave it empty
    # and the server creates one at `master_key_file` on first boot, which is
    # what a single box wants — a key nobody has to remember cannot be lost by
    # being forgotten.
    master_key: str = ""
    master_key_file: str = "~/.octopus/master.key"
    # One directory per account, holding that account's workspace, agent
    # memory, applications and uploads (multi-tenancy.md §6). The legacy
    # single-user directories above stay exactly as they are and keep serving
    # an install that has no accounts yet.
    users_root: str = "~/.octopus/users"
    # How many turns one account may have running at once (multi-tenancy.md
    # §8). A held `claude` is ~250 MB, and inline-steering.md §7 records the
    # OOM that a *single* user managed; with several, an unbounded box is a
    # question of when. 0 disables the cap, which is what a single-user
    # install has always effectively had.
    max_concurrent_turns_per_user: int = 4
    # The same for the whole box (multi-tenancy.md §8, multi-tenancy-gaps.md
    # H4): however many accounts there are, this many turns run at once and
    # the rest wait for a slot. Counts every turn — a schedule's fire, a
    # research leaf, a one-shot — not only a message typed into a session.
    # 0 disables it.
    max_concurrent_turns: int = 8
    # Held CLI processes one account may keep between turns, under the box's
    # `_MAX_HELD_PROCESSES`, so one busy account cannot evict everyone else's
    # warm processes (H4).
    max_held_processes_per_user: int = 2
    # How long `octopus serve` lets open requests finish once told to exit,
    # before it cancels them and runs its own shutdown (`main.run`). EndlexAPI
    # stops a container with a 30 s timeout, and the teardown after this (CLIs,
    # app backends, the Ledger, the database) needs the rest of it.
    shutdown_grace_seconds: float = 10.0
    host: str = "0.0.0.0"
    port: int = 8000
    default_working_dir: str = "."
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:8000"]
    db_path: str = "octopus.db"
    # Metrics live in their OWN file (polish-2026-09.md §9 G2). octopus.db is
    # already ~83 MB of product data with no retention policy; keeping metrics
    # apart means they prune on their own schedule, can be deleted outright
    # without touching session history, and a collection bug cannot corrupt
    # anything a user would miss.
    metrics_db_path: str = "octopus-metrics.db"
    # The install's own session history before accounts exist
    # (runtime-providers.md §14). Each account's is `<users_root>/<id>/history.db`;
    # this is the tenant-None file LocalRuntime keeps. Unset, it goes beside
    # `db_path` — where an install that names its database explicitly already
    # keeps its state — rather than wherever the server happened to start.
    history_db_path: str = "octopus-history.db"
    # How long an event or gauge reading is kept.
    metrics_retention_days: int = 30

    # User-uploaded attachments live here, one subdir per session_id.
    # `~` is expanded at use time (not config load time) so tests that
    # override $HOME via monkeypatch see the override.
    attachments_dir: str = "~/.octopus/attachments"
    # Per-session spill directory for prompts too large to deliver as
    # positional argv (the kernel's MAX_ARG_STRLEN ceiling is ~128 KB).
    # When a prompt exceeds the threshold, Octopus writes it to a file
    # under this root and sends the backend a small pointer message
    # instructing the model to Read the file. See server/large_prompts.py.
    large_prompts_dir: str = "~/.octopus/large-prompts"
    # Per-credential CODEX_HOME root (codex-backend.md §7, option B). Each
    # in-app Codex login gets `<codex_home_dir>/<credential_id>/`, which holds
    # the `auth.json` Codex writes + manages. `~` expanded at use time.
    codex_home_dir: str = "~/.octopus/codex"
    # Per-credential home for the Antigravity CLI (antigravity-backend.md §6):
    # `<antigravity_home_dir>/<credential_id>/.gemini/` is all of agy's state,
    # its Google sign-in included. `~` expanded at use time.
    antigravity_home_dir: str = "~/.octopus/antigravity"
    # Per-agent durable state root (docs/plans/memory.md §2). Each agent gets
    # `<agents_dir>/<agent_id>/memory/` — the canonical native, agent-written
    # markdown memory both harnesses point at (Claude via
    # CLAUDE_COWORK_MEMORY_PATH_OVERRIDE, Codex via its instructions blurb).
    # `~` expanded at use time.
    agents_dir: str = "~/.octopus/agents"
    # An account's skills library (skills.md §4): every version of every skill,
    # `<skills_dir>/<skill_id>/v<n>/`. An Agent is given its skills from here,
    # laid out per turn under its own state dir. `~` expanded at use time.
    skills_dir: str = "~/.octopus/skills"
    # Agent-built web applications (docs/plans/applications.md §2). Each app
    # gets `<applications_dir>/<slug>/` — a plain directory of static files
    # that the server streams back under /apps/{id}/. `~` expanded at use
    # time so tests (and the e2e suite) can point it at a temp root.
    applications_dir: str = "~/.octopus/applications"
    # Where a full-copy /fork puts its private copy of the working directory
    # (session-fork.md): `<fork_dir>/<name>-<fork id>`, deleted with the fork.
    # A setting rather than a constant so that two installs on one box — a
    # deployed one and a development one, or the e2e suite — do not share it.
    # `~` expanded at use time.
    fork_dir: str = "~/.octopus/fork"
    # Where a tenant's work executes (runtime-providers.md): `local` — child
    # processes on this box, the behaviour Octopus always had — `remote`, a
    # runtime server reached over the wire protocol (§15) at `runtime_url`
    # with `runtime_token`, or a provider living outside this repository,
    # named as `package.module:Class`.
    runtime_provider: str = "local"
    runtime_url: str = ""
    runtime_token: str = ""
    # How long a tenant with nothing left running keeps its runtime before
    # `release()` (runtime-providers.md §3). Long enough that the gap between
    # one turn ending and the next starting does not cost a cold start.
    runtime_release_grace_seconds: float = 300.0

    # The one directory that holds all of this install's state. Unset, every
    # path keeps its own default above. Set, each path setting that is not
    # given explicitly defaults to its name under it (`DATA_DIR_LAYOUT`) — how
    # the container is configured: one mount, and nothing outside it.
    data_dir: str = ""

    # Passive (deploy-pipeline.md §7.2): a process serving a *copy* of the
    # data — the pre-release check and the bak.endlex.ai mirror. It answers
    # HTTP and runs migrations, and starts nothing that acts on the world: no
    # scheduler, notifiers, bg tasks, application backends, tunnel or turns.
    passive: bool = False

    # The deploy token (deploy-pipeline.md §7.3): a file holding the bearer
    # that EndlexAPI sends to `/api/admin/*`. A file rather than a value so
    # neither the env file nor the process listing carries it. Empty or missing
    # file → the admin routes answer 503 and nothing can drain this install.
    deploy_token_file: str = ""

    # Dev mode (enables uvicorn reload)
    debug: bool = False

    # Cloudflare Tunnel (opt-in)
    enable_tunnel: bool = False

    # How often each harness CLI is asked for its version and compared with
    # its package's latest release (harness-errors.md §5). 0 disables the
    # check — the test suite does, so it never spawns a CLI or asks npm.
    harness_health_interval_seconds: int = 6 * 3600


    # If an AskUserQuestion goes unanswered for this long, the server
    # synthesizes an "act autonomously" reply so the session doesn't
    # wedge forever (matters most for scheduled-task sessions
    # where no human will ever see the prompt). 0 disables auto-answer.
    ask_user_question_timeout_seconds: int = 1800

    # Per-turn safety watchdog (turn-safety.md §3). A turn that emits no harness
    # event for `turn_idle_timeout_seconds`, or that runs longer than
    # `turn_max_seconds` overall, is stopped and surfaced as an error instead of
    # hanging forever (the deep-research wedge). Idle is generous — a single web
    # sub-turn can legitimately take tens of seconds. 0 disables that check.
    turn_idle_timeout_seconds: int = 300
    turn_max_seconds: int = 7200

    # How long an MCP scope bearer is good for (multi-tenancy-gaps.md §7.3).
    # It sits in a CLI's argv or environment for as long as the process lives,
    # so it has to outlive every turn that process serves — a held process is
    # not reused past `mcp_scope_ttl_seconds - turn_max_seconds` — and expire
    # on its own afterwards, so one copied out of a process listing stops
    # working without anybody having to notice.
    mcp_scope_ttl_seconds: int = 12 * 3600

    # The address outside apps and Channel links use (server/public_url.py).
    # Unset → the one a request came to, which behind a tunnel is the right one;
    # set it when Octopus is reached at several and only one is public.
    public_base_url: str | None = None
    # The origin the pages of Connectors and Applications run on (pages.py): a
    # second name for this same server, never the one people use. Unset → no
    # page is shown, and a tool that has one is read as its text.
    pages_origin: str | None = None

    # Connectors (connectors.md §7). Per-kind client credentials gate availability
    # in the catalog: a kind is only installable once both its id and secret are
    # present.
    gmail_oauth_client_id: str | None = None
    gmail_oauth_client_secret: str | None = None
    github_oauth_client_id: str | None = None
    github_oauth_client_secret: str | None = None

    model_config = {"env_prefix": "OCTOPUS_", "env_file": ".env"}

    @model_validator(mode="before")
    @classmethod
    def _drop_retired(cls, data: Any) -> Any:
        """Ignore a retired setting rather than refuse to start (see
        `RETIRED_SETTINGS`). A key arrives as the field name when passed
        directly, and prefixed (`octopus_research_dir`) from a `.env` file."""
        if not isinstance(data, dict):
            return data
        for key in list(data):
            name = key.lower().removeprefix("octopus_")
            if name in RETIRED_SETTINGS:
                data.pop(key)
                logger.warning(
                    "OCTOPUS_%s is no longer a setting (%s); it is ignored — "
                    "remove it from your configuration",
                    name.upper(),
                    RETIRED_SETTINGS[name],
                )
        return data

    @model_validator(mode="after")
    def _paths_under_data_dir(self) -> "Settings":
        if self.data_dir:
            root = os.path.expanduser(self.data_dir)
            for field, name in DATA_DIR_LAYOUT.items():
                if field not in self.model_fields_set:
                    setattr(self, field, os.path.join(root, name))
        elif "history_db_path" not in self.model_fields_set and self.db_path != ":memory:":
            self.history_db_path = os.path.join(
                os.path.dirname(self.db_path), DATA_DIR_LAYOUT["history_db_path"]
            )
        return self


settings = Settings()

import os


def test_settings_defaults():
    """The declared defaults are what we think they are.

    Instantiated in isolation — `_env_file=None` *and* a cleared environment —
    because `Settings` otherwise reads the developer's own `.env`. A test of
    **defaults** that reads local configuration asserts whatever that machine
    happens to be set to, and quietly means nothing on a machine that sets
    those keys. It passed for years only because no `.env` here set them; a
    worktree that redirects its port and paths to keep away from a deployed
    install makes it fail with nothing actually wrong.
    """
    from server.config import Settings

    cleared = {
        key: os.environ.pop(key)
        for key in list(os.environ)
        if key.startswith("OCTOPUS_")
    }
    try:
        s = Settings(_env_file=None, auth_token="test-token")
        assert s.auth_token == "test-token"
        assert s.host == "0.0.0.0"
        assert s.port == 8000
        assert s.default_working_dir == "."
        assert "http://localhost:5173" in s.cors_origins
        # Paths too: these are what the deployed install runs on when its own
        # `.env` says nothing, so a change to them is a change to production.
        assert s.db_path == "octopus.db"
        assert s.agents_dir == "~/.octopus/agents"
    finally:
        os.environ.update(cleared)


def test_settings_from_env(monkeypatch):
    """Config reads from environment variables."""
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "my-secret")
    monkeypatch.setenv("OCTOPUS_PORT", "9000")

    from server.config import Settings

    s = Settings()
    assert s.auth_token == "my-secret"
    assert s.port == 9000


# --- OCTOPUS_DATA_DIR (deploy-pipeline.md §5.3) ------------------------------
#
# In the container all state is one mount. "Nothing lives outside it" is only
# true if every path setting follows `data_dir`, including ones added later —
# so the path settings are found by name, not listed here.

_PATH_SUFFIXES = ("_dir", "_path", "_file", "_root")


def _path_settings() -> set[str]:
    from server.config import Settings

    return {
        name
        for name in Settings.model_fields
        if name.endswith(_PATH_SUFFIXES) and name != "data_dir"
    }


def _isolated(**env: str):
    """A Settings built from `env` alone — no `.env`, no inherited OCTOPUS_*."""
    from server.config import Settings

    cleared = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("OCTOPUS_")}
    try:
        os.environ.update(env)
        return Settings(_env_file=None)
    finally:
        for k in env:
            os.environ.pop(k, None)
        os.environ.update(cleared)


def test_every_path_setting_has_a_place_under_the_data_dir():
    from server.config import DATA_DIR_LAYOUT

    missing = _path_settings() - set(DATA_DIR_LAYOUT)
    assert not missing, (
        f"path settings with no entry in DATA_DIR_LAYOUT: {sorted(missing)} — "
        "under OCTOPUS_DATA_DIR they would keep a default outside the mount"
    )
    stale = set(DATA_DIR_LAYOUT) - _path_settings()
    assert not stale, f"DATA_DIR_LAYOUT names settings that no longer exist: {sorted(stale)}"


def test_with_only_the_data_dir_set_every_path_is_inside_it(tmp_path):
    s = _isolated(OCTOPUS_DATA_DIR=str(tmp_path))
    for name in _path_settings():
        value = os.path.abspath(getattr(s, name))
        assert value.startswith(str(tmp_path) + os.sep), f"{name} = {value}"


def test_an_explicit_path_still_wins_over_the_data_dir(tmp_path):
    s = _isolated(
        OCTOPUS_DATA_DIR=str(tmp_path), OCTOPUS_CODEX_HOME_DIR="/srv/codex-serve"
    )
    assert s.codex_home_dir == "/srv/codex-serve"
    assert s.db_path == str(tmp_path / "octopus.db")


def test_the_layout_is_the_one_a_deployed_install_already_uses(tmp_path):
    """Pointing the live install at its own directory must move nothing: these
    are the names its env file spells out today."""
    s = _isolated(OCTOPUS_DATA_DIR=str(tmp_path))
    assert s.db_path == str(tmp_path / "octopus.db")
    assert s.metrics_db_path == str(tmp_path / "octopus-metrics.db")
    assert s.master_key_file == str(tmp_path / "master.key")
    assert s.default_working_dir == str(tmp_path / "workspace")
    assert s.users_root == str(tmp_path / "users")


def test_without_a_data_dir_nothing_moves():
    s = _isolated()
    assert s.db_path == "octopus.db"
    assert s.fork_dir == "~/.octopus/fork"
    assert s.deploy_token_file == ""
    assert s.passive is False

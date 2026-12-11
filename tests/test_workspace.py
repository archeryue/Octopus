"""Where an account may work (multi-tenancy.md §6).

The confinement check is one of the few places in this codebase where being
*almost* right is worthless: a check that compares strings, or that compares
before resolving symlinks, reads as protection and stops nobody. So the cases
here are the bypasses, not the happy path.
"""

from __future__ import annotations

import os

import pytest

from server.config import settings
from server.workspace import WorkspaceError, confine, paths_for


@pytest.fixture(autouse=True)
def _roots(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    monkeypatch.setattr(settings, "default_working_dir", str(tmp_path / "legacy"))
    (tmp_path / "legacy").mkdir()
    paths_for("u1").ensure()
    return tmp_path


class TestPaths:
    def test_each_account_gets_its_own_corner(self):
        a, b = paths_for("u1"), paths_for("u2")
        assert a.workspace != b.workspace
        assert not str(a.workspace).startswith(str(b.workspace))
        for name in ("agents", "applications", "attachments", "codex_home", "antigravity_home", "forks"):
            assert getattr(a, name) != getattr(b, name)

    def test_before_accounts_the_legacy_layout_is_kept(self):
        """An install being upgraded must keep reading the agent memory and
        applications it already has; moving them is §9's job, done once and
        deliberately, not a surprise from path resolution."""
        assert str(paths_for(None).agents) == os.path.expanduser(settings.agents_dir)
        assert str(paths_for(None).applications) == os.path.expanduser(
            settings.applications_dir
        )


class TestConfinement:
    def test_the_default_is_the_workspace(self):
        assert confine(None, user_id="u1") == str(paths_for("u1").workspace.resolve())

    def test_inside_is_allowed_even_when_it_does_not_exist_yet(self):
        """An agent creating the directory it was pointed at is normal."""
        wanted = str(paths_for("u1").workspace / "a-project" / "src")
        assert confine(wanted, user_id="u1") == wanted

    def test_outside_is_refused(self):
        for outside in ("/etc", "/", os.path.expanduser("~")):
            with pytest.raises(WorkspaceError):
                confine(outside, user_id="u1")

    def test_dot_dot_cannot_climb_out(self):
        escape = str(paths_for("u1").workspace / ".." / ".." / "etc")
        with pytest.raises(WorkspaceError):
            confine(escape, user_id="u1")

    def test_a_symlink_cannot_walk_out(self, tmp_path):
        """The check that matters. Comparing the path as written would say yes
        to this, and the first thing through it is another account's files."""
        victim = tmp_path / "somewhere-else"
        victim.mkdir()
        link = paths_for("u1").workspace / "innocent"
        link.symlink_to(victim)

        with pytest.raises(WorkspaceError):
            confine(str(link), user_id="u1")
        with pytest.raises(WorkspaceError):
            confine(str(link / "deeper"), user_id="u1")

    def test_a_sibling_with_a_shared_prefix_is_not_inside(self, tmp_path):
        """`/…/users/u1-evil` starts with `/…/users/u1`. String prefixes say
        yes; this must not."""
        evil = tmp_path / "users" / "u1-evil" / "workspace"
        evil.mkdir(parents=True)
        with pytest.raises(WorkspaceError):
            confine(str(evil), user_id="u1")

    def test_another_accounts_workspace_is_refused(self):
        paths_for("u2").ensure()
        with pytest.raises(WorkspaceError):
            confine(str(paths_for("u2").workspace), user_id="u1")

    def test_the_accounts_own_application_directory_is_allowed(self):
        """The boundary is the account's root, not the workspace subdirectory
        inside it: an application's build session works in that application's
        directory, which lives beside the workspace rather than in it."""
        app_dir = paths_for("u1").applications / "notes"
        assert confine(str(app_dir), user_id="u1") == str(app_dir)

    def test_but_another_accounts_application_directory_is_not(self):
        paths_for("u2").ensure()
        with pytest.raises(WorkspaceError):
            confine(str(paths_for("u2").applications / "notes"), user_id="u1")

    def test_extra_roots_open_exactly_what_they_name(self, tmp_path):
        """The single-box affordance the cloud version drops: user #1 keeps
        working on a repository that lives outside any workspace."""
        repo = tmp_path / "Octopus"
        (repo / "server").mkdir(parents=True)
        assert confine(str(repo / "server"), user_id="u1", extra_roots=[str(repo)])
        # Naming one path does not open its parent.
        with pytest.raises(WorkspaceError):
            confine(str(tmp_path), user_id="u1", extra_roots=[str(repo)])

    def test_before_accounts_nothing_is_confined(self):
        """Because there is no owner to confine to, and the install's existing
        sessions point wherever they already point."""
        assert confine("/etc", user_id=None) == "/etc"

    def test_the_error_says_where_work_is_allowed(self):
        with pytest.raises(WorkspaceError) as e:
            confine("/etc", user_id="u1")
        assert str(paths_for("u1").workspace) in e.value.message


@pytest.mark.asyncio
async def test_a_refused_working_dir_is_a_400_not_a_500():
    """`confine()` is raised several frames below any route and nothing caught
    it, so naming a directory outside your workspace answered 500 with a
    traceback in the log. One exception handler, because every path that
    resolves a working directory goes through the same check."""
    from httpx import ASGITransport, AsyncClient

    from server.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(
            "/api/sessions", json={"name": "x", "working_dir": "/etc"}
        )
    # 401 before anything else here (no bearer), which is the point: the handler
    # exists for the authenticated case, exercised in test_tenant_isolation.
    assert res.status_code == 401

    from server.workspace import WorkspaceError

    handler = app.exception_handlers[WorkspaceError]
    reply = await handler(None, WorkspaceError("/etc is outside your workspace"))
    assert reply.status_code == 400
    assert b"outside your workspace" in reply.body


class TestExtraRootValidation:
    """What an extra root may be. It is a hole in the confinement, so the rules
    are about what the hole may be rather than about typos."""

    @pytest.mark.asyncio
    async def test_a_real_directory_is_stored_resolved(self, tmp_path):
        from server.workspace import normalise_root

        real = tmp_path / "repo"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real)
        # Resolved on the way in, so a symlink cannot change what an approved
        # root means afterwards.
        assert await normalise_root(str(link), "u1") == real.resolve()

    @pytest.mark.parametrize(
        "bad", ["", "   ", "relative/path", "~/nope-not-here", "/", "/home"]
    )
    @pytest.mark.asyncio
    async def test_refused(self, bad):
        from server.workspace import normalise_root

        with pytest.raises(WorkspaceError):
            await normalise_root(bad, "u1")

    @pytest.mark.asyncio
    async def test_a_file_is_not_a_root(self, tmp_path):
        from server.workspace import normalise_root

        f = tmp_path / "a-file"
        f.write_text("x")
        with pytest.raises(WorkspaceError):
            await normalise_root(str(f), "u1")


    @pytest.mark.asyncio
    async def test_a_tilde_is_the_runtimes_home(self, tmp_path, monkeypatch):
        """`~` is the runtime's home — the one its children see — not this
        process's."""
        from server.runtime import get_runtime
        from server.workspace import normalise_root

        (tmp_path / "repo").mkdir()
        rt = get_runtime()

        async def home(tenant):
            return str(tmp_path)

        monkeypatch.setattr(rt.provider, "home", home)
        assert await normalise_root("~/repo", "u1") == (tmp_path / "repo").resolve()


class TestRelativePathsResolveAgainstTheWorkspace:
    """A folder name typed in the new-session form is "inside my workspace",
    not a path relative to where the server was launched (found when Nancy's
    `myproject` resolved to /home/start-up/myproject and was refused)."""

    def test_a_bare_folder_name_lands_in_the_workspace(self):
        got = confine("myproject", user_id="u1")
        assert got == str(paths_for("u1").workspace / "myproject")

    def test_a_nested_relative_path_too(self):
        got = confine("a/b/c", user_id="u1")
        assert got == str(paths_for("u1").workspace / "a" / "b" / "c")

    def test_it_still_cannot_climb_out_with_dotdot(self):
        # `..` is collapsed by resolve() before the check, so this lands outside
        # the workspace and is refused — the confinement still holds.
        with pytest.raises(WorkspaceError):
            confine("../../etc", user_id="u1")

    def test_an_absolute_path_is_still_taken_literally_and_confined(self):
        with pytest.raises(WorkspaceError):
            confine("/etc", user_id="u1")

    def test_every_directory_of_an_install_is_absolute(self, tmp_path, monkeypatch):
        """With nothing configured the workspace is `.`, and a one-shot — the
        model reading "/schedule every morning" — starts there. The runtime
        refuses a relative path, so on such an install each one failed."""
        import dataclasses

        from server.config import settings
        from server.harness.profile import OneShotContext
        from server.harness.run import oneshot_cwd

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(settings, "default_working_dir", ".")
        paths = paths_for(None)
        assert all(getattr(paths, f.name).is_absolute() for f in dataclasses.fields(paths))
        assert paths.workspace == tmp_path
        assert oneshot_cwd(OneShotContext(prompt="x")) == str(tmp_path)

    def test_before_accounts_a_relative_path_is_unchanged(self, tmp_path, monkeypatch):
        # Pre-accounts keeps resolving against the server cwd, as it always did.
        monkeypatch.chdir(tmp_path)
        got = confine("sub", user_id=None)
        assert got == str((tmp_path / "sub").resolve())

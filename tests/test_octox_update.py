"""`octox apps update` (octo-cli.md §8.12): an Agent puts a new version of an app
it made in, from a directory it wrote — replacing the code, never the data — and
changes its name, description or emoji, including clearing the emoji so the
app's own icon file shows."""
# ruff: noqa: F811  (`client` is a fixture, used by name)

from __future__ import annotations

import hashlib
import os

import pytest

from server.agent_manager import AgentManager
from server.app_backends import backend_supervisor
from server.mcp_identity import mint
from server.runtime import get_runtime
from server.session_manager import session_manager
from tests.test_app_links import _octo_capture, run_octo  # noqa: F401  (fixture)
from tests.test_octox_create import HEADERS, client  # noqa: F401  (fixture)


def _tree(root: str) -> dict[str, str]:
    """Every file under `root` by relative path → sha256 of its bytes."""
    out = {}
    for here, _, files in os.walk(root):
        for f in files:
            p = os.path.join(here, f)
            out[os.path.relpath(p, root)] = hashlib.sha256(open(p, "rb").read()).hexdigest()
    return out


async def _made(c, name="Shape", **files) -> dict:
    """An app the maker made from `c.work/<slug>`, plus data its backend wrote."""
    src = c.work / name.lower()
    src.mkdir(exist_ok=True)
    (src / "index.html").write_text(files.get("index", "<title>v1</title>"))
    (src / "app.js").write_text("v1")
    code, out, err = await run_octo(
        c, c.maker_bearer, "apps", "create", name, "--description", "Weight trend", "--from", name.lower(), "--icon", "📉"
    )
    assert code == 0, err
    row = await c.db.get_application(out["application"]["id"], user_id=None)
    data = row["app_dir"] + ".data"
    os.makedirs(os.path.join(data, "history"), exist_ok=True)
    with open(os.path.join(data, "dataset.json"), "w") as f:
        f.write('{"weights": [' + ",".join(f'{{"kg": {80 + i / 10}}}' for i in range(48)) + "]}")
    with open(os.path.join(data, "history", "old.json"), "w") as f:
        f.write("{}")
    return row


def _v2(c, name="shape-v2", index="<title>v2</title>"):
    src = c.work / name
    (src / "lib").mkdir(parents=True, exist_ok=True)
    (src / "index.html").write_text(index)
    (src / "lib" / "calc.py").write_text("v2")
    (src / "icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    return name


@pytest.mark.asyncio
async def test_new_code_goes_in_and_the_data_stays_byte_for_byte(client):
    c = client
    row = await _made(c)
    data = row["app_dir"] + ".data"
    before = _tree(data)
    # something the running app wrote into its CODE directory goes, as on a rebuild
    os.makedirs(os.path.join(row["app_dir"], "cards"))
    open(os.path.join(row["app_dir"], "cards", "trend-1.svg"), "w").write("<svg/>")

    code, out, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--from", _v2(c))
    assert code == 0, err
    assert out["changed"] == ["code"]
    after_row = await c.db.get_application(row["id"], user_id=None)
    assert after_row["app_dir"] == row["app_dir"]                       # same path → same $APP_DATA_DIR
    assert _tree(row["app_dir"]) == _tree(str(c.work / "shape-v2"))      # exactly the new version
    assert _tree(data) == before                                         # data untouched
    assert out["data"] == {"path": "$APP_DATA_DIR", "files_before": 2, "files_after": 2,
                           "bytes_before": out["data"]["bytes_after"], "bytes_after": out["data"]["bytes_after"]}
    assert "was not touched: 2 files" in out["note"]
    # no leftovers beside it
    parent = os.path.dirname(row["app_dir"])
    assert sorted(os.listdir(parent)) == sorted({os.path.basename(row["app_dir"]), os.path.basename(data)})
    # served as the new version, its icon file discovered (the emoji is still set)
    served = await c.get(f"/apps/{row['id']}/", headers=HEADERS)
    assert "v2" in served.text
    assert out["application"]["icon_src"] == "icon.svg" and out["application"]["icon"] == "📉"
    assert out["application"]["status"] == "ready"


@pytest.mark.asyncio
async def test_the_backend_is_stopped_for_the_swap_and_restarts_after(client, monkeypatch):
    c = client
    row = await _made(c)
    calls = []

    async def stop(app_id):
        calls.append(("stop", app_id, os.path.exists(os.path.join(row["app_dir"], "app.js"))))

    async def on_rebuild(app_id, app_dir):
        calls.append(("rebuild", app_id, os.path.exists(os.path.join(app_dir, "lib", "calc.py"))))

    monkeypatch.setattr(backend_supervisor, "stop", stop)
    monkeypatch.setattr(backend_supervisor, "on_rebuild", on_rebuild)
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--from", _v2(c))
    assert code == 0, err
    # stopped while the old code was still there, re-armed once the new code is
    assert calls == [("stop", row["id"], True), ("rebuild", row["id"], True)]


@pytest.mark.asyncio
async def test_the_emoji_is_set_and_cleared(client):
    c = client
    row = await _made(c)
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--icon", "🎯")
    assert code == 0, err
    assert out["application"]["icon"] == "🎯" and out["changed"] == ["icon"] and out["data"] is None
    code, out, err = await run_octo(c, c.maker_bearer, "apps", "update", row["id"], "--no-icon")
    assert code == 0, err
    assert out["application"]["icon"] is None and "own icon file shows" in out["note"]
    assert (await c.db.get_application(row["id"], user_id=None))["icon"] is None
    # --icon and --no-icon together is a usage error, not a guess
    with pytest.raises(SystemExit):
        await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--icon", "🎯", "--no-icon")


@pytest.mark.asyncio
async def test_the_web_apps_patch_clears_the_emoji_on_null(client):
    """The person's route the UI uses: an explicit null clears, leaving it out keeps."""
    c = client
    row = await _made(c)
    r = await c.patch(f"/api/applications/{row['id']}", json={"name": "Shape"}, headers=HEADERS)
    assert r.status_code == 200 and r.json()["icon"] == "📉"
    r = await c.patch(f"/api/applications/{row['id']}", json={"icon": None}, headers=HEADERS)
    assert r.status_code == 200 and r.json()["icon"] is None


@pytest.mark.asyncio
async def test_name_description_and_code_together(client):
    c = client
    row = await _made(c)
    code, out, err = await run_octo(
        c, c.maker_bearer, "apps", "update", "Shape", "--from", _v2(c), "--description", "Trend toward the goal band",
        "--no-icon",
    )
    assert code == 0, err
    assert out["changed"] == ["code", "description", "icon"]
    got = await c.db.get_application(row["id"], user_id=None)
    assert got["description"] == "Trend toward the goal band" and got["icon"] is None


@pytest.mark.asyncio
async def test_any_agent_that_makes_apps_updates_any_app(client):
    """Not only the app's own Agent (Archer, 2026-12-13): an app one Agent
    built is often another's daily work."""
    c = client
    row = await _made(c)
    other = await AgentManager(c.db).create_agent(name="Other", capabilities=["create_apps"], user_id=None)
    s = await session_manager.create_session(agent_id=other["id"], name="o", working_dir=str(c.work))
    _v2(c)
    code, out, err = await run_octo(c, mint(s.id, None, None), "apps", "update", "Shape", "--from", "shape-v2", "--name", "Mine")
    assert code == 0, err
    got = await c.db.get_application(row["id"], user_id=None)
    assert got["name"] == "Mine"
    assert open(os.path.join(row["app_dir"], "index.html")).read() == "<title>v2</title>"
    # Without the capability its person gave it, not at all.
    code, _, err = await run_octo(c, c.plain_bearer, "apps", "update", "Mine", "--no-icon")
    assert code == 4


@pytest.mark.asyncio
async def test_confined_to_the_sessions_work_and_never_the_apps_own_dirs(client, tmp_path):
    c = client
    row = await _made(c)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "index.html").write_text("not yours")
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--from", str(outside))
    assert code != 0 and "outside" in err
    os.symlink(outside, c.work / "sneaky")
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--from", "sneaky")
    assert code != 0 and "outside" in err
    # a session working in the app's own directory cannot "update" it from itself or its data
    s = await session_manager.create_session(
        agent_id=c.maker["id"], name="in-app", working_dir=os.path.dirname(row["app_dir"])
    )
    for src in (row["app_dir"], row["app_dir"] + ".data"):
        code, _, err = await run_octo(c, mint(s.id, None, None), "apps", "update", "Shape", "--from", src)
        assert code != 0 and "overlaps" in err, err
    assert open(os.path.join(row["app_dir"], "app.js")).read() == "v1"


@pytest.mark.asyncio
async def test_a_failed_copy_leaves_the_app_as_it_was(client, monkeypatch):
    c = client
    row = await _made(c)
    data_before, code_before = _tree(row["app_dir"] + ".data"), _tree(row["app_dir"])
    rt = get_runtime()
    real_copy = rt.copy

    async def broken_copy(tenant, src, dst):
        await real_copy(tenant, src, dst)       # a partial tree is left behind…
        raise OSError("disk full")

    monkeypatch.setattr(rt, "copy", broken_copy)
    stopped = []

    async def stop(app_id):
        stopped.append(app_id)

    monkeypatch.setattr(backend_supervisor, "stop", stop)
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--from", _v2(c))
    assert code != 0 and "disk full" in err and "unchanged" in err
    assert _tree(row["app_dir"]) == code_before and _tree(row["app_dir"] + ".data") == data_before
    assert stopped == []                                  # the running backend was never interrupted
    parent = os.path.dirname(row["app_dir"])
    assert not [n for n in os.listdir(parent) if ".update-" in n or ".replaced-" in n]  # …and cleaned up


@pytest.mark.asyncio
async def test_bundled_building_and_nothing_to_change_are_refused(client):
    c = client
    row = await _made(c)
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape")
    assert code != 0 and "Nothing to change" in err
    await c.db.update_application(row["id"], status="building")
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--from", _v2(c))
    assert code != 0 and "being built" in err
    await c.db.update_application(row["id"], status="ready")
    await c.db.conn.execute("UPDATE applications SET bundled = ? WHERE id = ?", ("artifacts", row["id"]))
    await c.db.conn.commit()
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--no-icon")
    assert code != 0 and "ships with Octopus" in err


@pytest.mark.asyncio
async def test_a_version_that_cannot_be_opened_is_refused_before_anything_moves(client):
    """An update must not turn a working app into a broken one."""
    c = client
    row = await _made(c)
    code_before, data_before = _tree(row["app_dir"]), _tree(row["app_dir"] + ".data")
    broken = c.work / "no-entry"
    broken.mkdir()
    (broken / "app.js").write_text("v2")
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--from", "no-entry")
    assert code != 0 and "index.html" in err and "left as it is" in err
    assert _tree(row["app_dir"]) == code_before and _tree(row["app_dir"] + ".data") == data_before
    assert (await c.db.get_application(row["id"], user_id=None))["status"] == "ready"


@pytest.mark.asyncio
async def test_a_failed_move_aside_leaves_the_app_as_it_was(client, monkeypatch):
    c = client
    row = await _made(c)
    code_before = _tree(row["app_dir"])
    rt = get_runtime()
    real_rename = rt.rename

    async def rename(tenant, src, dst):
        if src.rstrip("/") == row["app_dir"].rstrip("/"):
            raise OSError("busy")
        await real_rename(tenant, src, dst)

    monkeypatch.setattr(rt, "rename", rename)
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--from", _v2(c))
    assert code != 0 and "busy" in err and "unchanged" in err
    assert _tree(row["app_dir"]) == code_before
    parent = os.path.dirname(row["app_dir"])
    assert not [n for n in os.listdir(parent) if ".update-" in n or ".replaced-" in n]


@pytest.mark.asyncio
async def test_the_build_session_is_let_go_or_waited_for(client, monkeypatch):
    """Its CLI, held open in the app directory, would go on in the old one after
    the swap: an idle one is let go; a turn running there refuses the update."""
    c = client
    row = await _made(c)
    asked: list[str] = []
    busy = {"now": True}

    async def release(session_id):
        asked.append(session_id)
        return not busy["now"]

    monkeypatch.setattr(session_manager, "release_held_process", release)
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--from", _v2(c))
    assert code != 0 and "working right now" in err
    assert asked == [row["session_id"]]
    assert "v1" in open(os.path.join(row["app_dir"], "index.html")).read()
    busy["now"] = False
    code, _, err = await run_octo(c, c.maker_bearer, "apps", "update", "Shape", "--from", _v2(c, "shape-v3"))
    assert code == 0, err
    assert "v2" in open(os.path.join(row["app_dir"], "index.html")).read()


@pytest.mark.asyncio
async def test_releasing_a_held_process(client):
    """`release_held_process` stops an idle held CLI and forgets it; with a turn
    running it touches nothing and says so."""
    import asyncio

    c = client
    session = await session_manager.create_session(agent_id=c.maker["id"], name="held", working_dir=str(c.work))
    stopped: list[bool] = []

    class Held:
        async def stop(self):
            stopped.append(True)

    session._backend = Held()
    running = asyncio.get_running_loop().create_future()
    session._active_task = running
    assert await session_manager.release_held_process(session.id) is False
    assert session._backend is not None and stopped == []
    running.set_result(None)
    assert await session_manager.release_held_process(session.id) is True
    assert stopped == [True] and session._backend is None
    assert await session_manager.release_held_process("no-such-session") is True

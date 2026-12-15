"""Which shell calls are `octox` commands, and what the turn is told about
`octox` (octo-cli.md §8.4, §8.5).

The conversation's cards — a bg chip, an app link, an artifact, an app tool's
card, a delegation — key on `message.octo`, which the harness works out from a
shell tool call: live on the tool-use frame, and on every stored row as it is
read back. What has to hold:

  * a command is recognised exactly when it is an `octox` call whose output is
    the call's result — and only then (no pipe, no redirect, no second
    command after it);
  * it is read with `octox`'s own parser, so the args are what `octox` ran with;
  * each CLI's shell call is unwrapped by its own profile (Claude's `Bash` is
    the command; Codex reports `/bin/bash -lc '<script>'`);
  * a stored row gets the same answer on every read, whichever CLI wrote it;
  * the guide says only what the agent may do;
  * the rewind classifier counts `octox` calls by what they do.
"""

from __future__ import annotations

import json
import shlex
from types import SimpleNamespace

import pytest

from server import fork_helpers as fh
from server.capabilities import CAPABILITIES
from server.database import Database
from server.harness import octo_call
from server.harness.claude_code import CLAUDE_CODE
from server.harness.codex import CODEX
from server.harness.octo_guide import render_octo_guide
from server.harness.registry import all_profiles

# ------------------------------------------------------------- recognize


@pytest.mark.parametrize(
    ("command", "noun", "verb"),
    [
        ("octox bg list", "bg", "list"),
        ("octox whoami", "whoami", None),
        ("cd /work/repo && octox bg run pytest -q", "bg", "run"),
        ("OCTO_X=1 octox sessions list", "sessions", "list"),
        ("octox apps list 2>&1", "apps", "list"),
        ("/home/a/.local/bin/octo agents list", "agents", "list"),
        ("octox --human ledger list", "ledger", "list"),
        # The last command of a script: what ran before printed first.
        ("true && octox bg list", "bg", "list"),
        ("ls | wc -l; octox bg list", "bg", "list"),
        ("octox bg list;", "bg", "list"),
        ("octox bg list\n\n", "bg", "list"),
        ("octox artifacts publish \\\n  report.md --title R", "artifacts", "publish"),
        ("if [ -f a ]; then echo hi; fi\nocto artifacts publish a.md", "artifacts", "publish"),
        # Codex's shape: one script that writes a file, then publishes it — a
        # heredoc with an apostrophe in it does not make the call unreadable.
        (
            "cat MEMORY.md 2>/dev/null || true\n"
            "cat > report.md <<'EOF'\nIt's the report.\nEOF\n"
            "octox artifacts publish report.md --title 'The report'",
            "artifacts",
            "publish",
        ),
    ],
)
def test_an_octo_call_is_recognised(command, noun, verb):
    got = octo_call.recognize(command)
    assert got is not None and (got["noun"], got["verb"]) == (noun, verb)


@pytest.mark.parametrize(
    "command",
    [
        "",
        None,
        "ls -la",
        "octopus serve",
        "echo octox bg list",
        "octox bg list | jq .",
        "octox bg list > out.json",
        "octox bg list; rm -rf x",
        "octox bg list && echo done",
        "octox bg list &",
        "(octox bg list)",
        "octox bg list; ls",
        "octox bg list\nls",
        "true && octox bg list | jq .",
        "octox bg list 2>&1 &",
        "octox bg run 'unclosed",
        "octox --help",
        "octox bg --help",
        "octox nosuchnoun",
        "octox bg run",
        "octox artifacts publish",
    ],
)
def test_anything_else_is_not(command):
    """Its output would not be `octox`'s, or `octox` would refuse it: nothing
    came of it for a card to draw."""
    assert octo_call.recognize(command) is None


def test_the_args_are_what_octo_ran_with():
    got = octo_call.recognize(
        "octox bg run pytest -q tests/x.py --description 'the suite'"
    )
    assert got == {
        "noun": "bg",
        "verb": "run",
        "args": {"command": ["pytest", "-q", "tests/x.py"], "description": "the suite"},
    }
    asked = octo_call.recognize(
        "octox agents ask Weber 'Review the PR.' --file a.md --file b.md"
    )
    assert asked is not None and asked["args"]["agent"] == "Weber"
    assert asked["args"]["request"] == "Review the PR."
    assert asked["args"]["file"] == ["a.md", "b.md"]
    called = octo_call.recognize("""octox apps call Sapphire search_notes --json '{"q": "x"}'""")
    assert called is not None
    assert (called["args"]["app"], called["args"]["tool"]) == ("Sapphire", "search_notes")
    # A flag left off is not in the args; one set false is not either.
    listed = octo_call.recognize("octox artifacts list")
    assert listed is not None and "everywhere" not in listed["args"]


def test_reading_a_command_prints_nothing(capsys):
    """argparse writes to stderr when it refuses; recognising a command must
    not leak that into the server's own output."""
    assert octo_call.recognize("octox bg run") is None
    assert octo_call.recognize("octox --help") is None
    out, err = capsys.readouterr()
    assert out == "" and err == ""


# --------------------------------------------------- each CLI's shell call


def test_claudes_bash_command_is_the_command():
    assert CLAUDE_CODE.shell_command("Bash", {"command": "octox bg list"}) == "octox bg list"
    assert CLAUDE_CODE.shell_command("Read", {"command": "octox bg list"}) is None
    assert CLAUDE_CODE.shell_command("Bash", {"command": 7}) is None
    assert CLAUDE_CODE.shell_command("Bash", "octox bg list") is None


@pytest.mark.parametrize(
    "wrapped",
    [
        "/bin/bash -lc 'octox bg list'",
        "bash -c 'octox bg list'",
        "/usr/bin/zsh -lc 'octox bg list'",
        "sh -c 'octox bg list'",
    ],
)
def test_codex_reports_the_script_inside_its_shell(wrapped):
    assert CODEX.shell_command("Bash", {"command": wrapped}) == "octox bg list"


@pytest.mark.parametrize(
    "command",
    ["octox bg list", "/bin/bash -x 'octox bg list'", "python -c 'octox bg list'", "/bin/bash -lc 'a' extra", "/bin/bash -lc 'x"],
)
def test_codex_reads_only_its_own_wrapper(command):
    assert CODEX.shell_command("Bash", {"command": command}) is None


def test_a_codex_script_with_quotes_round_trips():
    script = """octox agents ask Weber "It's done — check it" --file 'my notes.md'"""
    wrapped = "/bin/bash -lc " + shlex.quote(script)
    got = octo_call.recognize(CODEX.shell_command("Bash", {"command": wrapped}))
    assert got is not None
    assert got["args"]["request"] == "It's done — check it"
    assert got["args"]["file"] == ["my notes.md"]


def test_a_live_event_is_read_by_its_own_profile():
    event = SimpleNamespace(type="tool_use", tool_name="Bash", tool_input={"command": "octox bg list"})
    assert octo_call.of_event(CLAUDE_CODE, event)["noun"] == "bg"
    # Codex never reports an unwrapped command; its profile does not guess.
    assert octo_call.of_event(CODEX, event) is None
    assert octo_call.of_event(CLAUDE_CODE, SimpleNamespace(type="assistant_text")) is None


@pytest.mark.parametrize(
    "command", ["octox bg list", "/bin/bash -lc 'octox bg list'"]
)
def test_a_stored_row_is_read_whichever_cli_wrote_it(command):
    assert octo_call.of_message("Bash", {"command": command})["verb"] == "list"
    assert octo_call.of_message("Bash", "not a dict") is None
    assert octo_call.of_message("mcp__bg__run", {"command": "octox bg list"}) is None


def test_every_profile_says_how_its_shell_calls_read():
    assert {p.backend for p in all_profiles()} >= {"claude-code", "codex"}
    for profile in all_profiles():
        assert callable(profile.shell_command)
        assert isinstance(profile.shell_note, str)


# ------------------------------------------------------ the stored history


@pytest.fixture
async def db():
    d = Database(":memory:")
    await d.initialize()
    agent = await d.get_system_agent(user_id=None)
    await d.save_session(
        session_id="s", name="S", working_dir="/tmp",
        created_at="2026-12-08T00:00:00+00:00", agent_id=agent["id"], user_id=None,
    )
    try:
        yield d
    finally:
        await d.close()


async def _append(db, seq, role, type, **kw):
    await db.append_message(session_id="s", seq=seq, role=role, type=type, **kw)
    await db.flush()


async def test_a_row_read_back_carries_its_octo_call_and_nothing_is_stored(db):
    await _append(db, 0, "assistant", "tool_use", tool_name="Bash",
                  tool_input={"command": "octox artifacts publish report.md --title R"},
                  tool_use_id="t1")
    await _append(db, 1, "assistant", "tool_use", tool_name="Bash",
                  tool_input={"command": "/bin/bash -lc 'octox apps open Sapphire'"},
                  tool_use_id="t2")
    await _append(db, 2, "assistant", "tool_use", tool_name="Bash",
                  tool_input={"command": "pytest -q"}, tool_use_id="t3")
    await _append(db, 3, "tool", "tool_result", content="{}", tool_use_id="t1")
    rows = await db.load_messages("s")
    by_seq = {m["seq"]: m for m in rows}
    assert by_seq[0]["octo"] == {
        "noun": "artifacts", "verb": "publish", "args": {"path": "report.md", "title": "R"},
    }
    assert by_seq[1]["octo"]["args"]["app"] == "Sapphire"
    assert by_seq[2]["octo"] is None
    assert by_seq[3]["octo"] is None
    # Worked out on read, so the stored row is the tool call as it was.
    from server.models import MessageContent

    assert MessageContent(**by_seq[0]).octo == by_seq[0]["octo"]


# ---------------------------------------------------------------- guide


def test_the_guide_has_a_section_for_each_capability_and_none_for_the_rest():
    markers = {
        "bg": "octox bg run",
        "schedule": "octox schedule create",
        "delegate": "octox agents ask",
        "ask": "octox ask \"<question>\"",
        "artifacts": "octox artifacts publish",
        "apps": "octox apps open",
        "skills": "octox skills write",
        "create_agents": "octox agents create",
        "create_apps": "octox apps create",
        "act_for_you": "octox api routes",
    }
    assert set(markers) == set(CAPABILITIES)
    full = render_octo_guide(CAPABILITIES)
    assert all(m in full for m in markers.values())
    for cap, marker in markers.items():
        alone = render_octo_guide([cap])
        assert marker in alone, cap
        assert "[1] " in alone and "[2] " not in alone
        others = [m for c, m in markers.items() if c != cap]
        assert not any(m in alone for m in others), cap
    none = render_octo_guide([])
    assert "may read through `octox` but not act through it" in none
    assert not any(m in none for m in markers.values())
    # Reads are always there.
    assert "octox sessions list" in none and "octox ledger list" in none


def test_the_guide_numbers_in_canonical_order_and_ignores_unknown_names():
    text = render_octo_guide(["apps", "bg", "research"])
    assert text.index("[1] Background tasks") < text.index("[2] Applications")


def test_the_shell_note_rides_the_background_section_only():
    with_bg = render_octo_guide(["bg", "ask"], shell_note="NOTE-X")
    assert with_bg.count("NOTE-X") == 1
    assert with_bg.index("NOTE-X") < with_bg.index("[2] ")
    assert "NOTE-X" not in render_octo_guide(["ask"], shell_note="NOTE-X")
    # Claude has one to say; Codex nothing.
    assert CLAUDE_CODE.shell_note and CODEX.shell_note == ""


def test_the_guide_names_no_mcp_tool_of_octopus_own():
    text = render_octo_guide(CAPABILITIES, shell_note=CLAUDE_CODE.shell_note)
    for retired in ("mcp__bg__", "mcp__ask__", "mcp__ask_agent__", "mcp__schedule__", "mcp__apps__", "mcp__artifacts__"):
        assert retired not in text


# -------------------------------------------------------- rewind classifier


async def test_rewind_counts_octo_calls_by_what_they_do(db):
    calls = [
        "octox bg run pytest -q --description suite",          # a bg task
        "octox sessions list",                                  # a read
        "octox ask 'Which?' --option 'a: x' --option 'b: y'",   # the conversation
        "octox agents ask Weber 'Review it'",                   # the conversation
        "octox delegations follow-up abc 'more'",               # the conversation
        "octox schedule create --prompt p --every 1h",          # a change
        "octox apps call Sapphire set_item --json '{}'",        # a change
        "octox artifacts publish a.md",                         # a change
    ]
    seq = 0
    for i, command in enumerate(calls):
        await _append(db, seq, "assistant", "tool_use", tool_name="Bash",
                      tool_input={"command": command}, tool_use_id=f"t{i}")
        seq += 1
    # Codex's shell output: an exit-code header ahead of `octox`'s JSON line.
    await _append(db, seq, "tool", "tool_result", tool_use_id="t0",
                  content="Exit code: 0\nOutput:\n" + json.dumps({"id": "abc123def", "status": "running"}))
    await db.create_bg_task("abc123def", "s", "pytest -q", "suite", "/tmp", "2026-12-08T00:00:00+00:00")

    summary = await fh.classify_side_effects(db, "s", 0)
    assert [t["task_id"] for t in summary["bg_tasks"]] == ["abc123def"]
    assert summary["bg_tasks"][0]["status"] == "running"
    labels = {o["label"] for o in summary["other_tools"]}
    assert labels == {"octox schedule create calls", "octox apps call calls", "octox artifacts publish calls"}
    assert summary["file_edits"] == []


@pytest.mark.parametrize(
    ("content", "task_id"),
    [
        ('{"id": "abc123", "status": "running"}', "abc123"),
        ('Exit code: 0\nOutput:\n{"id": "abc123"}\n', "abc123"),
        ("warning: x\n" + '{"id": "abc123"}', "abc123"),
        ("Started bg task `facade00beef` (ls)", "facade00beef"),
        ([{"type": "text", "text": "Started bg task `facade00beef` (ls)"}], "facade00beef"),
        ('{"error": {"status": 403, "message": "no"}}', None),
        (None, None),
    ],
)
def test_a_bg_task_id_is_read_from_either_eras_result(content, task_id):
    assert fh._parse_bg_task_id(content) == task_id


# ------------------------------------------- `octox bg run`, quoted or not


@pytest.mark.parametrize(
    ("argv", "command", "description"),
    [
        (["bg", "run", "pytest", "-q", "tests/", "--description", "suite"], ["pytest", "-q", "tests/"], "suite"),
        (["bg", "run", "--description", "suite", "pytest", "-q"], ["pytest", "-q"], "suite"),
        (["bg", "run", "pytest -q tests/", "--description=suite"], ["pytest -q tests/"], "suite"),
        (["--human", "bg", "run", "ls", "-la"], ["ls", "-la"], None),
        (["bg", "run", "--", "echo", "--description", "x"], ["echo", "--description", "x"], None),
    ],
)
def test_bg_run_takes_its_command_as_written(argv, command, description):
    """A command's own options are the command's: only `--description` and
    `--session` are `octox`'s, wherever they stand, unless a `--` says
    otherwise."""
    from server.octo.cli import parse_args

    args = parse_args(argv)
    assert args.command == command and args.description == description


def test_bg_run_help_and_a_missing_command_are_still_refused(capsys):
    from server.octo.cli import parse_args

    for argv in (["bg", "run", "--help"], ["bg", "run"], ["bg", "run", "--description", "x"]):
        with pytest.raises(SystemExit):
            parse_args(argv)
    capsys.readouterr()


def test_an_unquoted_bg_run_is_recognised_as_octo_runs_it():
    got = octo_call.recognize("octox bg run pytest -q tests/ --description suite")
    assert got is not None and got["args"]["command"] == ["pytest", "-q", "tests/"]


@pytest.mark.parametrize("command", ["octo bg list", "/opt/octopus/server/octo/bin/octo bg list"])
def test_a_call_under_the_old_name_is_still_read(command):
    """Transcripts keep the commands they ran before the rename (§8.9), and
    their cards are recomputed on every read."""
    got = octo_call.recognize(command)
    assert got is not None and (got["noun"], got["verb"]) == ("bg", "list")


@pytest.mark.parametrize("command", ["octoxx bg list", "xocto bg list", "octopus bg list"])
def test_a_command_that_only_looks_like_it_is_not_a_call(command):
    assert octo_call.recognize(command) is None


def test_the_guide_says_what_octox_is_and_is_not():
    """Weber read a vanished `mcp__*` tool as a lost capability, and "Octo"
    as the agent of that name (§8.9): the guide's head answers both."""
    guide = render_octo_guide([])
    assert "the same one for every agent" in guide
    assert "not the agent called Octo" in guide
    assert "It replaces Octopus's own MCP" in guide
    assert "the command once called `octo`" in guide
    assert "never its database or files directly" in guide


def test_the_guide_says_a_card_comes_only_from_a_command_left_whole():
    """A card is drawn from the call's own output (`octo_call.recognize`): an
    `octox artifacts publish … >/dev/null && …` showed the person nothing
    (2026-12-10 with `bg run | head`, 2026-12-15 with two publishes chained).
    Archer, 2026-12-15: every agent's, in the guide."""
    for capabilities in ([], ["artifacts"], list(CAPABILITIES)):
        guide = render_octo_guide(capabilities)
        assert "a card made \nfrom that command's own output" not in guide  # one line, not two
        assert "a card made from that command's own output" in guide
        assert "not piped, not redirected" in guide
        assert "one per call even for several" in guide


def test_the_guide_has_every_agent_show_its_files_as_artifacts():
    """Archer, 2026-12-15: every agent uses Artifacts unasked to show what it
    made; a path in a reply is nothing the person can open."""
    guide = render_octo_guide(["artifacts"])
    assert "a path named in your reply is nothing they can open" in guide
    assert "publish it, unasked" in guide


def test_the_guide_says_whose_clock_a_schedule_runs_on():
    guide = render_octo_guide(["schedule"])
    assert "Clock times are the person's own" in guide

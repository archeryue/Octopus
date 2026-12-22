# Skills: what an Agent knows how to do, in its person's hands

> **Status:** shipped — Each skill an Agent's own, managed in that Agent's config; the same skill on every engine, shown before one from outside is added, and an Agent's own changes told to its person and undone in one click.

Roadmap item 5 (Archer, 2026-12-10: "let users manage their **Skills of the
agents** explicitly", with the Agent's three-dots menu and its Config as the way
in). §2.1 was first built as an account library given to Agents, read as an open
question; Archer settled it on 2026-12-13 — a skill is an Agent's own, in its
config, and not under Manage — and the build was changed to that before it was
released.

> Besides its own, every Agent is given the skills Octopus ships — see `platform-skills.md`.

## 1. What a skill is

A skill is a directory with a `SKILL.md`: YAML front matter (`name`,
`description`) and Markdown instructions, with any files beside it (scripts,
references) that the instructions name. The model sees each skill's name and
description, and reads the rest only when it decides the skill applies.

All three engines read this one format (checked against the installed CLIs,
2026-12-12: Claude Code 2.1.332, codex-cli 0.164.0, agy 1.5.26). Where each looks
for skills differs (§5), and that difference is the harness's business.

## 2. Decisions

1. **A skill belongs to one Agent, and is managed in that Agent's config**
   (Archer, 2026-12-13). There is no account library and no Skills page under
   Manage. Two Agents can each have a skill of the same name; each is its own.
2. **An Agent may add or change its own skills, and its person is told.** It
   writes through `octox skills …` (a seventh capability, `skills`, on by
   default for every Agent since 2026-12-22, octo-cli.md §8.14). A new skill is the writing Agent's.
   An Agent may change only its own skills an Agent wrote; one its person wrote
   or brought in from outside it may only propose (§6). Every change is a
   version, shown in the conversation as a card with **Undo**.
3. **Skills an engine brings with it are shown, not managed.** Codex's system
   skills, a working directory's `.claude/skills` or `.agents/skills`: the page
   lists them under where they come from, read-only, so a person sees everything
   the Agent may use and which of it is theirs.
4. **One from outside is shown before it is added.** A skill imported from a URL
   or a file is opened in a review: every file listed, `SKILL.md` rendered, and
   scripts shown in full, with "This runs with the Agent's access" stated. It is
   added only from there.

## 3. What a person can do

In the Agent's config (its row's three-dots menu → **Config**, or its name in a
conversation's header), the **Skills** section:

- **See** the Agent's skills, who wrote each (you, the Agent, imported from
  where) and its version; its engine's own, read only; archived ones folded away.
- **Read** one: `SKILL.md` rendered, its files listed and opened in the file
  viewer.
- **Add**: write one in a form (name, description, instructions, files), or
  import from a URL (a GitHub directory or a raw `SKILL.md`) or an uploaded zip,
  through the review in §2.4.
- **Edit** in the same form; every save is a version.
- **Turn off** a skill without archiving it (kept in the list, not given to the
  engine), from the list or from the skill's page.
- **Decide** what the Agent proposed: listed in the section, reviewed as a diff.
- **Remove** a skill: archived, never deleted (the sidebar-pins rule), and
  restored from the section's Archived list.
- **History**: a skill's versions, a diff between any two, and restore.

## 4. Data

- `skills`: `id`, `user_id`, `agent_id` (whose skill it is), `name` (unique per
  Agent among live rows, the `name` of the front matter), `description`,
  `origin` (`person` | `agent` | `import`), `origin_detail` (the Agent's id, or
  the URL), `enabled`, `archived`, `created_at`, `updated_at`.
- `skill_versions`: `skill_id`, `version`, `author` (`person` or an Agent id),
  `created_at`, and the files, stored in the account's runtime under
  `<skills_dir>/<skill id>/v<version>/` through the runtime's file ops (never
  `open()` on the server). The newest version is what Agents get.
- `agent_skills`: legacy, from the build where skills were a library given to
  Agents; read once by the move below, never written.
- `agents.capabilities` gains `skills`.
- Migrations only add tables, columns and a capability value, so the previous
  release starts on the new database. A database from the library build is
  moved once (`SkillManager.migrate_per_agent`, at startup): each skill becomes
  the Agent's it was given to, copied with its files for each further Agent, and
  one given to nobody is archived.

## 5. One skill on every engine

The harness gives an Agent's skills to its engine per turn, from one directory
Octopus prepares: `<agent state dir>/skills/<name>/`, the enabled skills' newest
versions, rewritten when they change (`RuntimeProfile.skills` says how the
engine is pointed at it). An Agent that changes engine keeps its skills, because
the directory is the Agent's, not the engine's.

Confirmed on real runs (step 1, 2026-12-12; each asked for a word only a skill
held — `ctr/scripts/skills-probe*.sh`):

| Engine | How it is given the Agent's skills | What was seen |
|---|---|---|
| Claude Code | `--plugin-dir <dir>`, the directory laid out as a plugin (`.claude-plugin/plugin.json` + `skills/<name>/SKILL.md`) | Used by description, unprompted; nothing without it. Listing the skills in the system prompt instead does not work: it will not read a file outside its working directory. |
| Codex | Listed in `developer_instructions` (the run's system prompt): each skill's name, description and the absolute path of its `SKILL.md`, with the rule "read it first when it applies" | 3 of 3 runs, as the harness runs Codex (`--dangerously-bypass-approvals-and-sandbox`, `-C`): read the file, answered. Its own skills are read only from `$CODEX_HOME/skills`, shared by every Agent on the sign-in, and only when named (`$name`); `-c skills.config`, `skills.extra_roots`/`roots`/`paths`/`dirs`, `--add-dir`, `$HOME/.agents/skills` and `<cwd>/.agents/skills` did nothing. |
| Antigravity | Listed the same way, in the system-prompt append (`_meta.antigravity.systemPrompt.append`) | Read the file, answered. Its own skills are read from `<gemini dir>/config/skills` (shared by the sign-in) and `<cwd>/.agents/skills` (the person's), so neither is used. |

Listing is how skills work natively anyway: the model sees a name and a
description, and reads the rest only when it applies. So `RuntimeProfile.skills`
is `plugin_dir` (Claude Code) or `listed` (Codex, Antigravity), and both point at
the same per-Agent directory.

Nothing is written into a shared home or a working directory: a skill one
Agent was given must never reach another. A future engine with neither way
has `skills = None`, and the Agent's config says it cannot be given skills.

What is already there (§2.3) is read by each profile too: `listed_skills(home,
working_dir)` returns the engine's own and the working directory's, by source.

## 6. An Agent's own skills

`octox skills list [--agent …] | show <name> [--agent …] | write <dir> |
propose <dir>`:

- `list` and `show` read the Agent's own skills; `--agent` names another, whose
  skills are its work, read through `Caller.may_read_agent`.
- `write` makes a new skill of the Agent's or a new version of one of its own
  it may change (§2.2). The answer is `{skill, version, card}`; the conversation
  draws it as a card: the skill's name, "new" or "changed", a diff link, and
  **Undo**, which restores the version before and is itself a version.
- `propose` is for a skill of its own the Agent may not change: it waits in the
  Agent's Skills section for its person (the review an import uses), who accepts
  or not.
- Reads need no capability; `write` and `propose` need `skills`.

## 7. The way into an Agent's config

As Archer set it on 2026-12-10: each Agent row in the sidebar gets one
three-dots button at its right, opening **New chat**, **Config** and **Unpin**
(**Pin** on a row shown only because it needs you; absent for the system Agent):
most used first (Archer, 2026-12-13). It
replaces the hover pin and "+" and the double-click, and stays while the Agent
runs. On a touch screen it shows on the Agent that is unfolded and on no folded
one, as an application row's shows only on the app that is open: a column of
dots down every row was noise (Archer, 2026-12-13). Config opens the Agent's form, where its
**Skills** are (§3). This is also the interaction review's §2.11.

## 8. Tests

- **Hermetic:** an Agent's skills (versions, on/off, archive, restore, a name
  per Agent, reached only through its own Agent, tenant isolation of every
  route), import review (a URL, a zip, a script shown in full, a path that leaves
  the skill refused, a review for the Agent it was opened for), the per-turn
  directory (only enabled, newest, rewritten on change, removed when switched
  off), each profile's flags, `octox skills` (scopes, what an Agent may and may
  not change, another Agent's skills as its work), the move from the library
  build.
- **Real tier:** on each engine an Agent uses a skill of its own on a task whose
  answer only the skill holds; an Agent writes a skill and a later turn uses it.
- **Frontend unit and e2e:** the Agent's Skills section and a skill's page, the
  review, the card's Undo, the three-dots menu on a desk and a phone.

## 9. Order of work

1. Confirm §5's table on real turns of each engine. Write what was seen here.
2. An Agent's skills: tables, routes, the Agent's Skills section, import review.
3. Skills to engines: the per-turn directory and each profile.
4. `octox skills` and the card.
5. The three-dots menu into the Agent's config.
6. Every tier; docs; the A2A announcement to every Agent.

## Built (2026-12-12, per Agent 2026-12-13)

- **An Agent's skills:** `server/skills.py` (`SkillManager`: check, versions in the
  account's runtime at `<skills>/<id>/v<n>/`, restore as a new version, on/off,
  archive, import from a URL — a GitHub folder, a SKILL.md, a zip — or an upload,
  through a review held 30 min for the Agent it was opened for; every address
  checked by `connectors/egress`, Octopus's own network for an admin only),
  `server/db/skills.py` (`skills` with `agent_id` and `enabled`,
  `skill_versions`, `skill_proposals`; `agent_skills` legacy), `skills_dir` in
  `DATA_DIR_LAYOUT` and `UserPaths.skills`. The person's routes are
  `/api/agents/{agent}/skills…` (`server/routers/skills.py`); an Agent's are
  `server/api_v1/skills.py` (`skills:read` for every session — its own Agent's,
  another's through `Caller.may_read_agent`; `skills:write` from the seventh
  capability, its own skills only).
- **To engines:** `SessionManager.skill_library` lays an Agent's enabled skills out
  per turn under `<agent state>/skills/` (a plugin: `.claude-plugin/plugin.json`
  + `skills/<name>/`), rewritten only when the stamp of (skill, version) pairs
  changes, under one lock per Agent. `RuntimeProfile.skills` is `plugin_dir`
  (Claude Code: `--plugin-dir`) or `listed` (Codex, Antigravity:
  `assembly.render_skills_blurb` in the system prompt); the skills' versions are
  in `spawn_signature`, so a held process that loaded old ones is replaced.
  `RuntimeProfile.own_skill_dirs` / `workdir_skills` say where each engine finds
  its own, shown read-only.
- **`octox skills list | show [--agent] | write | propose`**, the `skills`
  capability (on for every Agent by default since 2026-12-22, octo-cli.md §8.14), and
  a section of the guide.
- **Browser:** the Agent's config has a **Skills** section (`AgentSkills.tsx`):
  its skills with a switch each, New skill, Import, its proposals, Archived, and
  its engine's own; a skill opens as a page of the Agent's config
  (`SkillView.tsx`, the Agent in its breadcrumb). The card an Agent's write or
  proposal draws (Undo archives a new skill or restores the version before;
  Review and Open go to the Agent's config). Each Agent row's three-dots menu
  (New chat, Config, Pin/Unpin) replaced the hover icons and the double-click.
- **Tests:** `tests/test_skills.py` (with the move from the library build), the
  visibility sweep in `tests/test_ledger_api.py`, `tests/test_skills_real.py`
  (each engine uses a skill of its own; an Agent keeps one and uses it next
  turn), vitest for the section, the skill's page and the card, and
  `web/e2e/skills.spec.ts`.

## 10. What this defers

- Sharing a skill between Agents or accounts, or a public catalogue: a skill is
  one Agent's (Archer, 2026-12-13); a second Agent that should know one writes
  it or imports it.

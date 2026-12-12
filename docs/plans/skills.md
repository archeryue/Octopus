# Skills: what an Agent knows how to do, in its person's hands

> **Status:** planned — An account's skills in one library, given to Agents one by one, the same skill on every engine, shown before one from outside is added, and an Agent's own changes told to its person and undone in one click.

Roadmap item 5 (Archer, 2026-12-10). Archer was asked the two choices in §2 on
2026-12-12 and did not answer in the session; the recommended option of each was
taken and is marked so. Either is a small change if he chooses the other.

## 1. What a skill is

A skill is a directory with a `SKILL.md`: YAML front matter (`name`,
`description`) and Markdown instructions, with any files beside it (scripts,
references) that the instructions name. The model sees each skill's name and
description, and reads the rest only when it decides the skill applies.

All three engines read this one format (checked against the installed CLIs,
2026-12-12: Claude Code 2.1.332, codex-cli 0.164.0, agy 1.5.26). Where each looks
for skills differs (§5), and that difference is the harness's business.

## 2. Decisions

1. **An account's skills are one library, and each Agent is given the ones it
   uses** (recommended option; Archer's to confirm). One skill can be given to
   several Agents; editing it changes it for all of them. An Agent's config lists
   the library with a switch per skill.
2. **An Agent may add or change skills, and its person is told** (recommended
   option; Archer's to confirm). It writes through `octox skills …` (a seventh
   capability, `skills`, off by default for new Agents and on for Octo). A new
   skill is given to the Agent that wrote it and to no other. An Agent may change
   only a skill that is given to it and was not written by the person or
   brought in from outside; those it may only propose (§6). Every change
   is a version, shown in the conversation as a card with **Undo**.
3. **Skills an engine brings with it are shown, not managed.** Codex's system
   skills, a working directory's `.claude/skills` or `.agents/skills`: the page
   lists them under where they come from, read-only, so a person sees everything
   the Agent may use and which of it is theirs.
4. **One from outside is shown before it is added.** A skill imported from a URL
   or a file is opened in a review: every file listed, `SKILL.md` rendered, and
   scripts shown in full, with "This runs with the Agent's access" stated. It is
   added only from there.

## 3. What a person can do

On the **Skills** page (Manage, beside Connectors) and in an Agent's config:

- **See** every skill in the library, which Agents have it, who wrote it (you,
  an Agent, imported from where) and when it last changed.
- **Read** one: `SKILL.md` rendered, its files listed and opened in the file
  viewer.
- **Add**: write one in a form (name, description, instructions, files), or
  import from a URL (a GitHub directory or a raw `SKILL.md`) or an uploaded zip,
  through the review in §2.4.
- **Edit** in the same form; every save is a version.
- **Give** a skill to an Agent, or take it away, from either side: the skill's
  page (its Agents) or the Agent's config (its skills).
- **Turn off** a skill for an Agent without taking it away (kept in the list,
  not given to the engine).
- **Remove** a skill: archived, never deleted (the sidebar-pins rule), and
  restored from the page's Archived section.
- **History**: a skill's versions, a diff between any two, and restore.

## 4. Data

- `skills`: `id`, `user_id`, `name` (unique per account among live rows, the
  `name` of the front matter), `description`, `origin` (`person` | `agent` |
  `import`), `origin_detail` (the Agent's id, or the URL), `archived_at`,
  `created_at`, `updated_at`.
- `skill_versions`: `skill_id`, `version`, `author` (`person` or an Agent id),
  `created_at`, and the files, stored in the account's runtime under
  `<skills_dir>/<skill id>/v<version>/` through the runtime's file ops (never
  `open()` on the server). The newest version is what Agents get.
- `agent_skills`: `agent_id`, `skill_id`, `enabled`. A skill given and turned off
  stays a row with `enabled = 0`.
- `agents.capabilities` gains `skills`.
- Migrations only add tables and a capability value, so the previous release
  starts on the new database.

## 5. One skill on every engine

The harness gives an Agent's skills to its engine per turn, from one directory
Octopus prepares: `<agent state dir>/skills/<name>/`, the enabled skills' newest
versions, rewritten when they change (`RuntimeProfile.skills` says how the
engine is pointed at it). An Agent that changes engine keeps its skills, because
the directory is the Agent's, not the engine's.

| Engine | How it is pointed at the Agent's skills | To confirm on a real turn (step 1) |
|---|---|---|
| Claude Code | `--plugin-dir <dir>`, the directory laid out as a plugin (`.claude-plugin/plugin.json` + `skills/`) | that a plugin's skills appear under their own names and are used in `-p` / stream-json; that it adds to, not replaces, the user's own |
| Codex | not `$CODEX_HOME/skills`: one `CODEX_HOME` is shared by every Agent on the same sign-in. Candidates: `skills/extraRoots/set` (app-server), a `-c` key for extra roots, or a plugin in a per-turn plugin root | which of these `codex exec` honours |
| Antigravity | not `~/.gemini/config/skills`: shared by the sign-in, like Codex. Candidates: an ACP `session/new` parameter, or a customization root | which of these agy honours over ACP |

If an engine offers no per-run way, its profile says `skills = None`, the
Agent's config says "This engine cannot be given skills" for that engine, and
nothing is written into a shared home or a working directory: a skill one Agent
was given must never reach another.

What is already there (§2.3) is read by each profile too: `listed_skills(home,
working_dir)` returns the engine's own and the working directory's, by source.

## 6. An Agent's own skills

`octox skills list | show <name> | write <name> --file <SKILL.md> [--add <file>…]
| propose <name> --file …`:

- `write` makes a new skill (given to this Agent only) or a new version of one
  it may change (§2.2). The answer is `{skill, version, card}`; the conversation
  draws it as a card: the skill's name, "new" or "changed", a diff link, and
  **Undo**, which restores the version before and is itself a version.
- `propose` is for a skill the Agent may not change: it opens a review for its
  person (the same one an import uses), who accepts or not.
- Reads need no capability; `write` and `propose` need `skills`.

## 7. The way into an Agent's config

As the roadmap says (Archer, 2026-12-10): each Agent row in the sidebar gets one
three-dots button at its right, opening **New chat**, **Unpin** (**Pin** on a row
shown only because it needs you; absent for the system Agent) and **Config**. It
replaces the hover pin and "+" and the double-click, stays while the Agent runs,
and always shows on a touch screen. Config opens the Agent's form, which gains a
**Skills** tab. This is also the interaction review's §2.11.

## 8. Tests

- **Hermetic:** the library (versions, give/take, turn off, archive, restore,
  name per account, tenant isolation of every route), import review (a URL, a
  zip, a script shown in full, a path that leaves the skill refused), the
  per-turn directory (only enabled, newest, rewritten on change, removed when
  taken away), each profile's flags, `octox skills` (scopes, what an Agent may
  and may not change, the card's Undo).
- **Real tier:** on each engine an Agent given a skill uses it on a task whose
  answer only the skill holds; an Agent writes a skill and a later turn uses it.
- **Frontend unit and e2e:** the Skills page, the Agent's Skills tab, the review,
  the card's Undo, the three-dots menu on a desk and a phone.

## 9. Order of work

1. Confirm §5's table on real turns of each engine. Write what was seen here.
2. The library: tables, routes, the Skills page, import review.
3. Skills to engines: the per-turn directory and each profile.
4. `octox skills` and the card.
5. The three-dots menu and the Agent's Skills tab.
6. Every tier; docs; the A2A announcement to every Agent.

## 10. What this defers

- Sharing a skill between accounts, or a public catalogue: needs a second
  account that wants one.

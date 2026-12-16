# Platform skills: what every Agent is given

> **Status:** shipped — Skills that ship with Octopus, given to every Agent of every account, on until its person switches one off; the browser first.

Archer, 2026-12-15: "I'm tired to tell the agents that they have browser to
use", then: "we should provide the basic skills and tools for all agents of
all users in this platform", and "install the browser for all agents as
default, meanwhile also give user the rights to close it".

The machine an Agent's turns run on has had a headless Chromium since the
image was first built (`/opt/ms-playwright`, for the e2e suite), but nothing
told an Agent so, and the `playwright` npm package is not installed
globally — so an Agent that tried `import "playwright"` concluded it had no
browser. A skill written for five Agents of one account (2026-12-15) fixed it
for them, and for nobody else: a skill was always one Agent's own
(`skills.md`), so another account's Agents, and every Agent made later, did
without.

## 1. What it is

A **platform skill** ships with Octopus, like a bundled application
(`apps-in-the-conversation.md` §7):

* Its source is in the repository at `skills/<name>/` (a `SKILL.md` and its
  files), listed in `BUNDLED_SKILLS` (`server/bundled_skills.py`), copied into
  the image, and read from the install through `InstallFiles` — never from an
  account's runtime, so no account can change it. It changes when Octopus is
  upgraded.
* **Every Agent of every account has it**, from its first turn: nothing is
  installed, and an Agent made tomorrow has it too.
* **On by default; its person switches it off for one Agent.** Only an off is
  stored (`agent_builtin_skills_off`: agent, name), so a skill a later release
  adds reaches every Agent without a row being made for it.
* **Given only where it can work.** A skill names what it needs of the machine
  the Agent's turns run on (`BundledSkill.requires`); the browser needs
  `chromium`. `bundled_skills.has` asks the account's runtime — the directory
  `PLAYWRIGHT_BROWSERS_PATH` names there, else Playwright's default under the
  runtime's home, holding a `chromium-<revision>` — and trusts the answer for
  five minutes. A runtime that cannot be asked has nothing. Telling an Agent on
  a runtime without a browser that it has one would be worse than silence.
* **An own copy stands in for it.** Read only in the Agent's config; to change
  it, "Make it this Agent's own" copies it into an ordinary skill of that
  Agent's (`origin = import`, "copied from Octopus's built-in browser"). While
  that copy is live the built-in one is not given; archiving the copy brings it
  back. An Agent that writes a skill of the same name with `octox skills write`
  does the same.

## 2. How a turn gets it

`SkillManager.lay_out` lays out the Agent's own enabled skills and the
built-in ones it is given in the same plugin directory, so every engine takes
them the way it already takes an Agent's skills (`skills.md` §5: Claude Code's
`--plugin-dir`; Codex and Antigravity told each skill and its SKILL.md path).
A built-in skill is in the layout's stamp by a digest of its files, so an
upgrade that changes it rewrites the layout as a new version of an own skill
does; its listed version is `built in`.

## 3. Where a person sees it

The Agent's config, Skills tab: a **Built in** section after its own skills —
each with its switch, "every Agent has it · updated with Octopus", or why it is
not given here (what the machine lacks), or that the Agent's own copy is used
instead. A row opens the skill read only (`BuiltinSkill.tsx`): its SKILL.md,
its files (scripts marked "runs"), and "Make it this Agent's own".

Routes, under the Agent's skills (`server/routers/skills.py`): the listing's
`builtin`; `GET /builtin/{name}`; `PATCH /builtin/{name}` `{enabled}`; `POST
/builtin/{name}/copy`. An Agent reads its own with `octox skills list` (origin
`built in`, `you_may_change: false`, on only where given) and `octox skills
show <name>`.

## 4. The first one: `browser`

`skills/browser/`: SKILL.md (use it instead of saying there is no browser;
get Playwright; a one-command screenshot; scripts; look at every screenshot
before describing it, publish the ones worth seeing; ask before anything
behind the user's sign-in, and before buying, sending, posting or deleting),
`scripts/ensure.sh` (installs the Playwright that drives the image's
Chromium — `$PLAYWRIGHT_VERSION`, which the image exports — into
`~/.cache/octopus-playwright/<version>` under a lock, never a browser, and
says so when the versions disagree), `scripts/shot.mjs` (a screenshot, a
phone, clicks first).

The five per-Agent copies made on 2026-12-15 were archived once this shipped,
so those Agents take the built-in one and its upgrades.

## 5. Tests

* `tests/test_builtin_skills.py` (`@pytest.mark.builtin_skills`; every other
  hermetic test sees no built-in skill, `tests/conftest.py`, so none depends on
  the box having a Chromium): the shipped skill is a skill; every Agent of
  every account, and one made later, has it on and laid out; off for one Agent
  only, and on again; not given without a Chromium, saying what is missing; an
  own copy stands in until archived; an upgrade rewrites the layout; read
  here, never changed; `octox skills list/show`; the Chromium check reads the
  runtime (its env, its home, a runtime that cannot answer).
* `tests/test_builtin_skills_real.py`: a new Agent on Claude Code, Codex and
  Antigravity, told nothing of a browser, screenshots a page whose heading only
  its JavaScript writes, reads it, and did so through the skill's scripts.
* `components/AgentSkills.test.tsx`: the section, its switch, why one is not
  given, the copy standing in; read and made the Agent's own.
* `e2e/skills.spec.ts` "Built-in skills": in a real browser, a new Agent's
  config.

## 10. What this defers

Nothing. Which other skills every Agent should have is decided one skill at a
time, by adding a directory to `skills/` and a line to `BUNDLED_SKILLS`.

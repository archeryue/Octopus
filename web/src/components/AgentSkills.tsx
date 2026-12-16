/**
 * An Agent's skills, in its config (skills.md §3): a skill is the Agent's own
 * (Archer, 2026-12-13). Each is on or off for its engine; one opens to be read,
 * changed, its versions compared and put back; new ones are written here or
 * imported through a review; what the Agent proposed waits here for its person;
 * archived ones are kept. The skills Octopus gives every Agent are listed as
 * built in, each on or off for this Agent (platform-skills.md). The skills its
 * engine has of its own are shown and not managed (§2.3).
 */

import { useCallback, useEffect, useState } from "react";
import { IconPlus, IconUpload } from "@tabler/icons-react";

import {
  agentSkills,
  switchBuiltinSkill,
  switchSkill,
  type AgentSkills as Skills,
  type BuiltinSkill,
  type SkillInfo,
} from "../api/skills";
import { formatWhen } from "../lib/formatWhen";
import { useSessionStore } from "../stores/sessionStore";
import { BuiltinSkillDialog } from "./BuiltinSkill";
import { SkillDialogs, SkillView, origin, type SkillOpen } from "./SkillView";
import { Button } from "./ui/button";
import { Label } from "./ui/label";

const EMPTY: Skills = { skills: [], builtin: [], archived: [], proposals: [], engine: { skills: [], workdir: "" } };

/** Read defensively: a section of the Agent's form must not take the form
 * down over an answer it did not expect. */
function shaped(raw: unknown): Skills {
  const r = (raw ?? {}) as Partial<Skills>;
  return {
    skills: Array.isArray(r.skills) ? r.skills : [],
    builtin: Array.isArray(r.builtin) ? r.builtin : [],
    archived: Array.isArray(r.archived) ? r.archived : [],
    proposals: Array.isArray(r.proposals) ? r.proposals : [],
    engine:
      r.engine && Array.isArray(r.engine.skills)
        ? { skills: r.engine.skills, workdir: r.engine.workdir ?? "" }
        : EMPTY.engine,
  };
}

export function AgentSkills({ agentId }: { agentId: string }) {
  const token = useSessionStore((s) => s.token);
  const agents = useSessionStore((s) => s.agents);
  const openAgentSkill = useSessionStore((s) => s.openAgentSkill);
  // A card in a conversation may open one of this Agent's proposals here.
  const target = useSessionStore((s) => s.agentSkill);
  const [has, setHas] = useState<Skills>(EMPTY);
  const [open, setOpen] = useState<SkillOpen | null>(
    target?.agentId === agentId && target.proposal ? { what: "proposal", id: target.proposal } : null
  );
  const [showArchived, setShowArchived] = useState(false);
  const [builtinOpen, setBuiltinOpen] = useState<string | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    if (target?.agentId === agentId && target.proposal) openAgentSkill(agentId, null);
  }, [target, agentId, openAgentSkill]);

  const load = useCallback(async () => {
    try {
      setHas(shaped(await agentSkills(token, agentId)));
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Its skills could not be loaded.");
    }
  }, [token, agentId]);

  useEffect(() => {
    let live = true;
    agentSkills(token, agentId)
      .then((r) => {
        if (!live) return;
        setHas(shaped(r));
        setError("");
      })
      .catch((e: unknown) => live && setError(e instanceof Error ? e.message : "Its skills could not be loaded."));
    return () => {
      live = false;
    };
  }, [token, agentId]);

  const agentName = useCallback(
    (id: string | null) => agents.find((a) => a.id === id)?.name ?? "an Agent",
    [agents]
  );

  // Shown at once, then the server's answer; put back if it refuses.
  const toggle = async (skill: SkillInfo, enabled: boolean) => {
    const before = has;
    setHas({ ...has, skills: has.skills.map((s) => (s.id === skill.id ? { ...s, enabled } : s)) });
    try {
      await switchSkill(token, agentId, skill.id, enabled);
      setError("");
    } catch (e) {
      setHas(before);
      setError(e instanceof Error ? e.message : "That did not work.");
    }
  };

  // A built-in skill is on for every Agent; its person may switch it off for
  // this one. Shown at once, put back if the server refuses.
  const toggleBuiltin = async (skill: BuiltinSkill, enabled: boolean) => {
    const before = has;
    setHas({ ...has, builtin: has.builtin.map((b) => (b.name === skill.name ? { ...b, enabled } : b)) });
    try {
      const r = await switchBuiltinSkill(token, agentId, skill.name, enabled);
      setHas((now) => ({ ...now, builtin: Array.isArray(r.builtin) ? r.builtin : now.builtin }));
      setError("");
    } catch (e) {
      setHas(before);
      setError(e instanceof Error ? e.message : "That did not work.");
    }
  };

  const builtinNote = (b: BuiltinSkill): string => {
    if (b.replaced_by) return "Built into Octopus · its own copy is used instead";
    if (!b.available) return `Built into Octopus · not given here: needs ${b.needs.join(", ")}`;
    return "Built into Octopus · every Agent has it · updated with Octopus";
  };

  const builtinRow = (b: BuiltinSkill) => (
    <div key={b.name} className="skill-row builtin-skill-row flex items-center gap-3 px-4 py-2.5" data-builtin={b.name}>
      <input
        type="checkbox"
        aria-label={`${b.name} on`}
        className="size-4 accent-[hsl(var(--primary-600))]"
        checked={b.enabled}
        disabled={b.replaced_by !== null}
        onChange={(e) => void toggleBuiltin(b, e.target.checked)}
      />
      <button type="button" className="btn-builtin-open min-w-0 flex-1 text-left" onClick={() => setBuiltinOpen(b.name)}>
        <span className="flex items-center gap-2">
          <span className="font-mono text-[13px] text-gray-900 hover:underline">{b.name}</span>
          <span className="pill pill-neutral">built in</span>
        </span>
        <span className="block truncate text-[12px] text-gray-700">{b.description}</span>
        <span className="block text-[11.5px] text-muted-foreground">{builtinNote(b)}</span>
      </button>
    </div>
  );

  const row = (s: SkillInfo, archived: boolean) => (
    <div key={s.id} className="skill-row flex items-center gap-3 px-4 py-2.5" data-skill={s.name}>
      {!archived && (
        <input
          type="checkbox"
          aria-label={`${s.name} on`}
          className="size-4 accent-[hsl(var(--primary-600))]"
          checked={s.enabled}
          onChange={(e) => void toggle(s, e.target.checked)}
        />
      )}
      <button
        type="button"
        className="btn-skill-open min-w-0 flex-1 text-left"
        onClick={() => openAgentSkill(agentId, { skill: s.id })}
      >
        <span className="flex items-center gap-2">
          <span className="font-mono text-[13px] text-gray-900 hover:underline">{s.name}</span>
          <span className="pill pill-neutral">v{s.version}</span>
        </span>
        <span className="block truncate text-[12px] text-gray-700">{s.description}</span>
        <span className="block text-[11.5px] text-muted-foreground">{origin(s, agentName)}</span>
      </button>
    </div>
  );

  return (
    <div className="agent-skills space-y-2" data-testid="agent-skills">
      <div className="flex flex-wrap items-center gap-2">
        <Label>
          Skills
          <span className="ml-2 font-normal text-gray-700">instructions it uses when a task matches</span>
        </Label>
        <div className="ml-auto flex gap-2">
          <Button size="sm" variant="outline" className="btn-skill-import" onClick={() => setOpen({ what: "import" })}>
            <IconUpload size={15} /> Import
          </Button>
          <Button size="sm" className="btn-skill-new" onClick={() => setOpen({ what: "edit", skill: null })}>
            <IconPlus size={15} /> New skill
          </Button>
        </div>
      </div>
      {has.proposals.length > 0 && (
        <div className="skill-proposals card px-4 py-3" data-testid="skill-proposals">
          <p className="text-[13px] font-semibold text-gray-950">Proposed by {agentName(agentId)}</p>
          <ul className="mt-2 flex flex-col gap-1.5">
            {has.proposals.map((p) => (
              <li key={p.id} className="flex items-center gap-3 text-[13px]">
                <span className="min-w-0 flex-1 truncate">
                  <span className="font-mono">{p.name}</span>
                  <span className="text-muted-foreground">
                    {" "}
                    · {p.skill_id ? "a change" : "a new skill"} · {formatWhen(p.created_at)}
                  </span>
                </span>
                <Button size="sm" variant="outline" onClick={() => setOpen({ what: "proposal", id: p.id })}>
                  Review
                </Button>
              </li>
            ))}
          </ul>
        </div>
      )}
      <div className="card divide-y divide-gray-300">
        {has.skills.length === 0 && (
          <p className="px-4 py-3 text-[13px] text-gray-700">
            No skills of its own yet. Write one, or import one someone published.
          </p>
        )}
        {has.skills.map((s) => row(s, false))}
      </div>
      {has.builtin.length > 0 && (
        <div className="space-y-1.5" data-testid="builtin-skills">
          <p className="text-[12.5px] font-medium text-gray-800">Built in</p>
          <div className="card divide-y divide-gray-300">{has.builtin.map(builtinRow)}</div>
        </div>
      )}
      {has.archived.length > 0 && (
        <div>
          <button
            type="button"
            className="btn-skills-archived text-[12.5px] text-gray-700 underline-offset-2 hover:underline"
            aria-expanded={showArchived}
            onClick={() => setShowArchived(!showArchived)}
          >
            {showArchived ? "Hide archived" : `Archived (${has.archived.length})`}
          </button>
          {showArchived && (
            <div className="card mt-2 divide-y divide-gray-300" data-testid="skills-archived">
              {has.archived.map((s) => row(s, true))}
            </div>
          )}
        </div>
      )}
      {has.engine.skills.length > 0 && (
        <div className="card divide-y divide-gray-300" data-testid="engine-skills">
          {has.engine.skills.map((s) => (
            <div key={`${s.source}:${s.name}`} className="px-4 py-2">
              <span className="block font-mono text-[13px] text-gray-900">{s.name}</span>
              <span className="block truncate text-[12px] text-gray-700">{s.description}</span>
              <span className="block text-[11.5px] text-muted-foreground">{s.source} · not managed here</span>
            </div>
          ))}
        </div>
      )}
      <p className="text-[12px] text-gray-700">
        Those switched on are given to its engine each turn; an engine change keeps them.
        {has.engine.workdir && (
          <> A working directory's own <code>{has.engine.workdir}</code> are used too.</>
        )}
      </p>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <SkillDialogs
        agentId={agentId}
        open={open}
        onClose={() => setOpen(null)}
        onSaved={(id) => {
          setOpen(null);
          void load();
          if (id) openAgentSkill(agentId, { skill: id });
        }}
        agentName={agentName}
      />
      <BuiltinSkillDialog
        agentId={agentId}
        name={builtinOpen}
        replaced={has.builtin.some((b) => b.name === builtinOpen && b.replaced_by !== null)}
        onClose={() => setBuiltinOpen(null)}
        onCopied={(id) => {
          setBuiltinOpen(null);
          void load();
          openAgentSkill(agentId, { skill: id });
        }}
      />
    </div>
  );
}

/** One of the Agent's skills, as a page of its config: back is the Agent. */
export function AgentSkillPage({
  agentId,
  skillId,
  onToggleSidebar,
}: {
  agentId: string;
  skillId: string;
  onToggleSidebar: () => void;
}) {
  const agents = useSessionStore((s) => s.agents);
  const openAgentSkill = useSessionStore((s) => s.openAgentSkill);
  const [open, setOpen] = useState<SkillOpen | null>(null);
  // Moved on by every save, so the page reads the skill again.
  const [revision, setRevision] = useState(0);
  const agentName = useCallback(
    (id: string | null) => agents.find((a) => a.id === id)?.name ?? "an Agent",
    [agents]
  );
  return (
    <SkillView
      key={`${skillId}:${revision}`}
      id={skillId}
      agentId={agentId}
      agentName={agentName}
      onBack={() => openAgentSkill(agentId, null)}
      onEdit={(skill) => setOpen({ what: "edit", skill })}
      onToggleSidebar={onToggleSidebar}
      dialog={
        <SkillDialogs
          agentId={agentId}
          open={open}
          onClose={() => setOpen(null)}
          onSaved={(id) => {
            setOpen(null);
            if (id && id !== skillId) openAgentSkill(agentId, { skill: id });
            else setRevision((r) => r + 1);
          }}
          agentName={agentName}
        />
      }
    />
  );
}

/**
 * The card for an Agent's `octox skills write` or `propose` (skills.md §6),
 * read from the call's own result: the skill it kept or changed, with Undo,
 * or what it proposed, with Review. Undo writes no history away: a new skill
 * is archived, a change is undone by restoring the version before, which is
 * itself kept as a version.
 */

import { useEffect, useState } from "react";
import { IconAlertTriangle, IconBook2 } from "@tabler/icons-react";

import { archiveSkill, restoreSkill } from "../api/skills";
import { refreshSkills } from "../lib/refreshSkills";
import { skillOutcome } from "../lib/skillOutcome";
import { cn } from "../lib/utils";
import { useSessionStore, type Message } from "../stores/sessionStore";
import { useResultOf } from "./AppLinkCard";
import { SessionFrame } from "./SessionFrame";
import { Button } from "./ui/button";

const CARD = "skill-card flex h-16 w-full max-w-md items-center gap-3 rounded-xl border border-gray-300 bg-card px-3";

export function SkillForToolUse({ sessionId, message }: { sessionId: string; message: Message }) {
  // The page a skill opens on is not the conversation's, so nothing here goes
  // beside the chat: Open and Review move to the Skills page.
  const outcome = skillOutcome(useResultOf(sessionId, message));
  const token = useSessionStore((s) => s.token);
  const openSkills = useSessionStore((s) => s.openSkills);
  const [undone, setUndone] = useState<string | null>(null);
  const [error, setError] = useState("");

  // A skill kept or proposed changes what the Skills row counts.
  const settled = outcome.kind === "written" || outcome.kind === "proposed";
  useEffect(() => {
    if (settled) void refreshSkills();
  }, [settled]);

  if (outcome.kind === "pending") {
    return (
      <SessionFrame className={cn(CARD, "text-muted-foreground")} testId="skill-card-pending">
        <IconBook2 size={20} className="shrink-0" />
        <span className="text-[13px]">Keeping a skill…</span>
      </SessionFrame>
    );
  }
  if (outcome.kind === "refused") {
    return (
      <SessionFrame className={CARD} testId="skill-card-refused">
        <IconAlertTriangle size={18} className="shrink-0 text-warn-foreground" />
        <div className="min-w-0 text-[12.5px] leading-snug">
          <div className="font-medium text-foreground">No skill kept</div>
          <div className="truncate text-muted-foreground" title={outcome.reason}>
            {outcome.reason}
          </div>
        </div>
      </SessionFrame>
    );
  }
  if (outcome.kind === "proposed") {
    return (
      <SessionFrame className={CARD} testId="skill-card-proposed" data={{ "data-skill": outcome.name }}>
        <IconBook2 size={20} className="shrink-0 text-primary" />
        <div className="min-w-0 flex-1 text-[12.5px] leading-snug">
          <div className="truncate font-medium text-foreground">
            Proposed {outcome.change === "new" ? "a new skill" : "a change to"} <span className="font-mono">{outcome.name}</span>
          </div>
          <div className="text-muted-foreground">Nothing changes until you accept it.</div>
        </div>
        <Button size="sm" className="btn-skill-review" onClick={() => openSkills({ proposal: outcome.proposal })}>
          Review
        </Button>
      </SessionFrame>
    );
  }

  const { skill, change, version, previous } = outcome;
  const undo = async () => {
    setError("");
    try {
      if (change === "new") {
        await archiveSkill(token, skill.id);
        setUndone("Archived; restore it from the Skills page.");
      } else if (previous) {
        const back = await restoreSkill(token, skill.id, previous);
        setUndone(`Back to v${previous}, kept as v${back.version}.`);
      }
      void refreshSkills();
    } catch (e) {
      setError(e instanceof Error ? e.message : "It could not be undone.");
    }
  };

  return (
    <SessionFrame className={CARD} testId="skill-card" data={{ "data-skill": skill.name, "data-change": change }}>
      <IconBook2 size={20} className="shrink-0 text-primary" />
      <button
        type="button"
        className="min-w-0 flex-1 text-left text-[12.5px] leading-snug"
        onClick={() => openSkills({ skill: skill.id })}
        title="Open it on the Skills page"
      >
        <div className="truncate font-medium text-foreground">
          {change === "new" ? "Kept a new skill" : change === "changed" ? `Changed to v${version}` : "Already this"}:{" "}
          <span className="font-mono">{skill.name}</span>
        </div>
        <div className="truncate text-muted-foreground">
          {error || undone || (change === "new" ? "Given to this Agent alone." : "Loaded from its next turn.")}
        </div>
      </button>
      {change !== "unchanged" && !undone && (
        <Button size="sm" variant="outline" className="btn-skill-undo" onClick={() => void undo()}>
          Undo
        </Button>
      )}
    </SessionFrame>
  );
}

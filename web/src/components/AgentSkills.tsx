/**
 * An Agent's skills, in its settings (skills.md §3, §2.3): those given to it
 * from the library, each on or off, more to give, and those its engine has of
 * its own, which are shown and not managed.
 */

import { useEffect, useState } from "react";

import { agentSkills, giveSkill, listSkills, type AgentSkills as Given, type SkillListed } from "../api/skills";
import { useSessionStore } from "../stores/sessionStore";
import { Button } from "./ui/button";
import { Label } from "./ui/label";

export function AgentSkills({ agentId }: { agentId: string }) {
  const token = useSessionStore((s) => s.token);
  const openManage = useSessionStore((s) => s.openManage);
  const [has, setHas] = useState<Given | null>(null);
  const [library, setLibrary] = useState<SkillListed[]>([]);
  const [error, setError] = useState("");

  useEffect(() => {
    let live = true;
    Promise.all([agentSkills(token, agentId), listSkills(token)])
      .then(([mine, all]) => {
        if (!live) return;
        setHas(mine);
        setLibrary(all);
        setError("");
      })
      .catch((e: unknown) => live && setError(e instanceof Error ? e.message : "Its skills could not be loaded."));
    return () => {
      live = false;
    };
  }, [token, agentId]);

  // Shown at once, then the server's answer; put back if it refuses.
  const set = async (skillId: string, given: boolean, enabled = true) => {
    const before = has;
    if (has && Array.isArray(has.given)) {
      setHas({
        ...has,
        given: given
          ? has.given.map((s) => (s.id === skillId ? { ...s, enabled } : s))
          : has.given.filter((s) => s.id !== skillId),
      });
    }
    try {
      setHas(await giveSkill(token, agentId, skillId, given, enabled));
      setError("");
    } catch (e) {
      setHas(before);
      setError(e instanceof Error ? e.message : "That did not work.");
    }
  };

  // Read defensively: a section of the Agent's form must not take the form
  // down over an answer it did not expect.
  const given = Array.isArray(has?.given) ? has.given : [];
  const engine = has?.engine && Array.isArray(has.engine.skills) ? has.engine : { skills: [], workdir: "" };
  const more = (Array.isArray(library) ? library : []).filter((s) => !given.some((g) => g.id === s.id));

  return (
    <div className="agent-skills space-y-2" data-testid="agent-skills">
      <Label>
        Skills
        <span className="ml-2 font-normal text-gray-700">instructions it uses when a task matches</span>
      </Label>
      <div className="card divide-y divide-gray-300">
        {given.length === 0 && (
          <p className="px-4 py-3 text-[13px] text-gray-700">None given yet.</p>
        )}
        {given.map((s) => (
          <div key={s.id} className="flex items-center gap-3 px-4 py-2.5" data-skill={s.name}>
            <input
              type="checkbox"
              aria-label={`${s.name} on`}
              className="size-4 accent-[hsl(var(--primary-600))]"
              checked={s.enabled}
              onChange={(e) => void set(s.id, true, e.target.checked)}
            />
            <span className="min-w-0 flex-1">
              <span className="block font-mono text-[13px] text-gray-900">{s.name}</span>
              <span className="block truncate text-[12px] text-gray-700">{s.description}</span>
            </span>
            <Button size="sm" variant="outline" onClick={() => void set(s.id, false)}>
              Take away
            </Button>
          </div>
        ))}
        {more.length > 0 && (
          <div className="flex flex-wrap items-center gap-2 px-4 py-2.5">
            <span className="text-[12.5px] text-gray-700">Give:</span>
            {more.map((s) => (
              <Button key={s.id} size="sm" variant="secondary" className="font-mono" onClick={() => void set(s.id, true)}>
                {s.name}
              </Button>
            ))}
          </div>
        )}
      </div>
      {engine.skills.length > 0 && (
        <div className="card divide-y divide-gray-300" data-testid="engine-skills">
          {engine.skills.map((s) => (
            <div key={`${s.source}:${s.name}`} className="px-4 py-2">
              <span className="block font-mono text-[13px] text-gray-900">{s.name}</span>
              <span className="block truncate text-[12px] text-gray-700">{s.description}</span>
              <span className="block text-[11.5px] text-muted-foreground">{s.source} · not managed here</span>
            </div>
          ))}
        </div>
      )}
      <p className="text-[12px] text-gray-700">
        Its engine reads these from your library each turn; an engine change keeps them.
        {engine.workdir && (
          <> A working directory's own <code>{engine.workdir}</code> are used too.</>
        )}{" "}
        <button type="button" className="underline" onClick={() => openManage("skills")}>
          Open the Skills page
        </button>
      </p>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}

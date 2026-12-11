import { useState } from "react";
import { IconPencil } from "@tabler/icons-react";
import type { ChannelAgent } from "../api";
import { describeAgent } from "../api/agents";
import { refreshChannels } from "../lib/refreshChannels";
import { useSessionStore, type Agent } from "../stores/sessionStore";
import { Button } from "./ui/button";

/** Which Agents a Channel reaches, with what each lets a Channel read. Shared
 * by the Channels page and the page that lets an app in, so both say the same
 * thing about the same Agent. */
export function ChannelAgentPicker({
  agents,
  chosen,
  onChange,
}: {
  agents: Agent[];
  chosen: string[];
  onChange: (ids: string[]) => void;
}) {
  return (
    <div className="channel-agent-picker max-h-64 divide-y divide-gray-300 overflow-y-auto rounded-xl border border-gray-400">
      {agents.map((a) => (
        <label key={a.id} className="flex cursor-pointer items-center gap-3 px-4 py-2.5">
          <input
            type="checkbox"
            className="size-4 shrink-0 accent-[hsl(var(--primary-600))]"
            checked={chosen.includes(a.id)}
            onChange={(e) =>
              onChange(e.target.checked ? [...chosen, a.id] : chosen.filter((id) => id !== a.id))
            }
          />
          <span className="tile tile-plain" aria-hidden>
            {a.avatar || "🐙"}
          </span>
          <span className="min-w-0 flex-1">
            <span className="block truncate text-[13.5px] text-gray-900">{a.name}</span>
            {a.description && (
              <span className="agent-about line-clamp-2 text-[12.5px] leading-snug text-gray-800">
                {a.description}
              </span>
            )}
            <span className="block text-[12px] text-gray-700">{readingOf(a.channels_may_read)}</span>
          </span>
        </label>
      ))}
      {agents.length === 0 && (
        <p className="px-4 py-3 text-[13px] text-gray-700">You have no Agents yet.</p>
      )}
    </div>
  );
}

/** One of a Channel's Agents, as a connected app is told about it. What it is
 * for is written here as well as on the Agent's own page, because this is where
 * a missing one shows: the app cannot tell whom to ask. */
export function ChannelAgentRow({ agent }: { agent: ChannelAgent }) {
  const [editing, setEditing] = useState(false);
  return (
    <li className="channel-agent" data-agent={agent.name}>
      <div className="flex flex-wrap items-baseline gap-x-2 text-[13px]">
        <span className="font-medium text-gray-950">{agent.name}</span>
        <span className="text-[12.5px] text-gray-700">{readingOf(agent.may_read)}</span>
      </div>
      {editing ? (
        <DescriptionForm agent={agent} onDone={() => setEditing(false)} />
      ) : agent.description ? (
        <div className="flex items-start gap-1">
          <p className="agent-about min-w-0 break-words text-[13px] leading-relaxed text-gray-900">
            {agent.description}
          </p>
          <button
            type="button"
            className="btn-describe inline-flex size-6 shrink-0 items-center justify-center rounded-md text-gray-700 transition-colors hover:bg-gray-100 hover:text-gray-950"
            title={`Change what ${agent.name} is for`}
            aria-label={`Change what ${agent.name} is for`}
            onClick={() => setEditing(true)}
          >
            <IconPencil size={13} />
          </button>
        </div>
      ) : (
        <p className="agent-undescribed text-[13px] leading-relaxed text-warn-foreground">
          No description, so a connected app cannot tell what it is for.{" "}
          <button
            type="button"
            className="btn-describe font-medium text-primary underline-offset-2 hover:underline"
            aria-label={`Describe ${agent.name}`}
            onClick={() => setEditing(true)}
          >
            Describe it
          </button>
        </p>
      )}
    </li>
  );
}

function DescriptionForm({ agent, onDone }: { agent: ChannelAgent; onDone: () => void }) {
  const token = useSessionStore((s) => s.token);
  const [text, setText] = useState(agent.description);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      useSessionStore.getState().upsertAgent(await describeAgent(token, agent.id, text.trim()));
      await refreshChannels();
      onDone();
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };

  return (
    <form
      className="describe-agent mt-1.5 grid max-w-xl gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        if (!busy) void save();
      }}
    >
      <textarea
        aria-label={`What ${agent.name} is for`}
        className="min-h-16 w-full rounded-lg border border-gray-400 bg-card px-3 py-2 text-[13.5px] leading-relaxed text-gray-900 outline-none transition-colors placeholder:text-gray-600 focus:border-primary focus:ring-[3px] focus:ring-primary/10"
        value={text}
        autoFocus
        placeholder="Reads my email and calendar, and plans the week"
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Escape") onDone();
        }}
      />
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <div className="flex gap-2">
        <Button type="submit" size="sm" disabled={busy}>
          {busy ? "Saving…" : "Save"}
        </Button>
        <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={onDone}>
          Cancel
        </Button>
      </div>
    </form>
  );
}

export function readingOf(mayRead: boolean): string {
  return mayRead ? "Past work can be read" : "Past work is private";
}

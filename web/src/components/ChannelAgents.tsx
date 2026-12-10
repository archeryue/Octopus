import type { Agent } from "../stores/sessionStore";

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

export function readingOf(mayRead: boolean): string {
  return mayRead ? "Past work can be read" : "Past work is private";
}

import { IconChevronDown, IconChevronRight, IconLoader2 } from "@tabler/icons-react";

import { failedSteps, latestStep, summarizeSteps, type StepsItem } from "../lib/foldSteps";
import type { Message } from "../stores/sessionStore";

/**
 * A run of an Agent's routine steps — commands, reads, edits — as one line
 * (interaction-review.md §2.16, `lib/foldSteps`). Folded, it says what was
 * done and whether any of it failed, and while the turn is still working,
 * what it is doing now. Opened, it is the same rows the transcript always
 * drew, in order.
 */
export function StepsRow({
  item,
  open,
  working,
  onToggle,
  renderStep,
}: {
  item: StepsItem;
  open: boolean;
  /** The turn is running and this is where it is. */
  working: boolean;
  onToggle: () => void;
  renderStep: (message: Message, index: number) => React.ReactNode;
}) {
  const failed = failedSteps(item);
  const now = working ? latestStep(item) : null;
  return (
    <div className="msg msg-steps" data-testid="steps-row">
      <button
        type="button"
        className="steps-header flex w-full min-w-0 items-center gap-2 rounded-md px-2 py-1.5 pr-12 text-left text-[12.5px] text-muted-foreground transition-colors hover:bg-gray-100 hover:text-foreground"
        aria-expanded={open}
        onClick={onToggle}
      >
        <span className="shrink-0">
          {open ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
        </span>
        {working && <IconLoader2 size={13} className="shrink-0 animate-spin text-primary" aria-label="working" />}
        <span className="steps-summary shrink-0">{summarizeSteps(item)}</span>
        {failed > 0 && (
          <span className="steps-failed shrink-0 rounded-full bg-destructive/10 px-1.5 text-[11px] text-destructive">
            {failed === 1 ? "1 failed" : `${failed} failed`}
          </span>
        )}
        {now && !open && (
          <code className="steps-now min-w-0 truncate font-mono text-[11.5px] text-gray-700">{now}</code>
        )}
      </button>
      {open && (
        <div className="steps-body mt-1 space-y-2 border-l-2 border-gray-200 pl-3">
          {item.messages.map((m, i) => (
            <div key={m.tool_use_id ? `${m.type}-${m.tool_use_id}` : i}>{renderStep(m, i)}</div>
          ))}
        </div>
      )}
    </div>
  );
}

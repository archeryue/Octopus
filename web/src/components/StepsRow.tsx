import { IconChevronDown, IconChevronRight, IconLoader2, IconTool } from "@tabler/icons-react";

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
    /* The frame of the other cards for work an Agent does on its own — a
       background task's (`BgTaskChip`) and a sub-agent's (`SubagentCard`):
       one line that opens, tinted while it is still going. */
    <div
      className={`msg msg-steps overflow-hidden rounded-md border ${
        working ? "border-primary-100 bg-primary-50/50" : "border-border bg-muted/40"
      }`}
      data-testid="steps-row"
      data-working={working ? "true" : undefined}
    >
      {/* `pr-12` keeps the corner the message time is drawn in clear
          (`MessageTime`); the header's hover fill bleeds out only to the
          left, or it would sit under the time's edge. */}
      <div className="flex items-center gap-2 px-2.5 py-1.5 pr-12 text-xs">
        <button
          type="button"
          className="steps-header -ml-1 flex min-w-0 flex-1 items-center gap-2 rounded px-1 py-0.5 text-left transition-colors hover:bg-accent/40"
          aria-expanded={open}
          onClick={onToggle}
        >
          <span className="shrink-0 text-muted-foreground">
            {open ? <IconChevronDown size={12} /> : <IconChevronRight size={12} />}
          </span>
          {working ? (
            <IconLoader2 size={14} className="shrink-0 animate-spin text-primary" aria-label="working" />
          ) : (
            <IconTool size={14} className="shrink-0 text-muted-foreground" />
          )}
          <span className="steps-summary shrink-0 text-foreground">{summarizeSteps(item)}</span>
          {failed > 0 && (
            <span className="steps-failed shrink-0 rounded bg-destructive/10 px-1.5 py-0.5 font-mono text-[10px] text-destructive">
              {failed === 1 ? "1 failed" : `${failed} failed`}
            </span>
          )}
          {now && !open && (
            <code className="steps-now min-w-0 truncate font-mono text-muted-foreground">{now}</code>
          )}
        </button>
      </div>
      {open && (
        <div className="steps-body space-y-2 border-t border-border/60 bg-card px-3 py-2.5">
          {item.messages.map((m, i) => (
            <div key={m.tool_use_id ? `${m.type}-${m.tool_use_id}` : i}>{renderStep(m, i)}</div>
          ))}
        </div>
      )}
    </div>
  );
}

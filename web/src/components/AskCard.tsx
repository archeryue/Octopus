/**
 * An agent's `octox ask`, as the person meets it (interaction-review.md §2.7):
 * one line saying what it asked — the form to answer is drawn below — or why
 * the question could not be put. It stands in for the shell call and its JSON,
 * which are Octopus's wiring.
 */

import { IconAlertTriangle, IconMessageQuestion } from "@tabler/icons-react";

import { askOutcome } from "../lib/askOutcome";
import type { Message } from "../stores/sessionStore";
import { useResultOf } from "./AppLinkCard";

export function AskCard({
  sessionId,
  message,
  questions,
  agentName,
}: {
  sessionId: string;
  message: Message;
  questions: string[];
  agentName: string;
}) {
  const outcome = askOutcome(useResultOf(sessionId, message));
  const what = questions.filter(Boolean).join(" · ");
  if (outcome.kind === "refused") {
    return (
      <div className="ask-card flex items-start gap-2 text-[13px]" data-testid="ask-card" data-state="refused">
        <IconAlertTriangle size={16} className="mt-0.5 shrink-0 text-warn-foreground" />
        <div className="min-w-0">
          <div className="font-medium text-foreground">{agentName} couldn't ask you</div>
          <div className="text-muted-foreground">{outcome.reason}</div>
        </div>
      </div>
    );
  }
  return (
    <div
      className="ask-card flex items-start gap-2 text-[13px] text-muted-foreground"
      data-testid="ask-card"
      data-state={outcome.kind}
    >
      <IconMessageQuestion size={16} className="mt-0.5 shrink-0 text-primary" />
      <span className="min-w-0">
        {outcome.kind === "pending" ? `${agentName} is asking you` : `${agentName} asked you`}
        {what && (
          <>
            : <span className="text-foreground">{what}</span>
          </>
        )}
      </span>
    </div>
  );
}

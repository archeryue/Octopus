/**
 * An agent's `octox notify`, as the person meets it (agent-notify.md §5): one
 * line saying what it told them and where it went — or that it did not, and
 * why. It stands in for the shell call and its JSON, which are Octopus's
 * wiring.
 */

import { IconBell, IconBellOff } from "@tabler/icons-react";

import { notifyOutcome } from "../lib/notifyOutcome";
import type { Message } from "../stores/sessionStore";
import { useResultOf } from "./AppLinkCard";

export function NotifyCard({
  sessionId,
  message,
  title,
  agentName,
}: {
  sessionId: string;
  message: Message;
  title: string;
  agentName: string;
}) {
  const outcome = notifyOutcome(useResultOf(sessionId, message));
  if (outcome.kind === "held" || outcome.kind === "refused") {
    return (
      <div className="notify-card flex items-start gap-2 text-[13px]" data-testid="notify-card" data-state={outcome.kind}>
        <IconBellOff size={16} className="mt-0.5 shrink-0 text-muted-foreground" />
        <div className="min-w-0">
          <div className="text-muted-foreground">
            {agentName} didn't notify you{title && <>: <span className="text-foreground">{title}</span></>}
          </div>
          <div className="text-muted-foreground">{outcome.reason}</div>
        </div>
      </div>
    );
  }
  const where =
    outcome.kind === "sent"
      ? outcome.devices > 0
        ? ` · ${outcome.devices} device${outcome.devices === 1 ? "" : "s"}`
        : " · no device has notifications on"
      : "";
  return (
    <div
      className="notify-card flex items-start gap-2 text-[13px] text-muted-foreground"
      data-testid="notify-card"
      data-state={outcome.kind}
    >
      <IconBell size={16} className="mt-0.5 shrink-0 text-primary" />
      <span className="min-w-0">
        {outcome.kind === "pending" ? `${agentName} is notifying you` : `${agentName} notified you`}
        {title && (
          <>
            : <span className="text-foreground">{title}</span>
          </>
        )}
        {where}
      </span>
    </div>
  );
}

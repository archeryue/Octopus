/**
 * A message the person sent that Octopus has not shown back yet
 * (interaction-review.md §1.1): drawn as the message it will be, with where it
 * stands beneath it. A failed one keeps every word and offers Retry, or Edit,
 * which takes it back into the box.
 */

import { IconAlertCircle, IconClock, IconPencil, IconRefresh } from "@tabler/icons-react";

import { MessageBubble } from "./MessageBubble";
import type { OutboxEntry } from "../stores/outboxStore";

interface Props {
  entry: OutboxEntry;
  sessionId: string;
  onRetry: (clientId: string) => void;
  onEdit: (clientId: string) => void;
}

function statusOf(entry: OutboxEntry): string | null {
  if (entry.acked) return null; // Octopus has it; it looks sent because it is.
  switch (entry.state) {
    case "sending":
      return "Sending…";
    case "waiting":
      return "Waiting for the connection — it goes as soon as you're back online.";
    case "checking":
      return "Checking whether it was sent…";
    case "failed":
      return null; // said below, with what to do
  }
}

export function OutboxBubble({ entry, sessionId, onRetry, onEdit }: Props) {
  const failed = entry.state === "failed";
  const status = statusOf(entry);
  return (
    <div
      className="outbox-item px-0"
      data-testid="outbox-item"
      data-state={entry.acked ? "received" : entry.state}
      data-client-id={entry.clientId}
    >
      <div className={failed ? "opacity-80" : entry.acked ? "" : "opacity-70"}>
        <MessageBubble
          message={{
            role: "user",
            type: "text",
            content: entry.content,
            attachments: entry.attachments,
          }}
          sessionId={sessionId}
        />
      </div>
      {status && (
        <div className="outbox-status -mt-1 mb-2 flex justify-end gap-1 px-1 text-xs text-muted-foreground" role="status">
          <IconClock size={13} className="mt-px shrink-0" aria-hidden />
          <span>{status}</span>
        </div>
      )}
      {failed && (
        <div
          className="outbox-failed -mt-1 mb-2 flex flex-wrap items-center justify-end gap-x-3 gap-y-1 px-1 text-xs"
          role="alert"
        >
          <span className="inline-flex items-center gap-1 text-destructive">
            <IconAlertCircle size={14} className="shrink-0" aria-hidden />
            <span className="outbox-error">Not sent{entry.error && entry.error !== "Not sent." ? ` — ${entry.error}` : "."}</span>
          </span>
          <button
            type="button"
            className="btn-outbox-retry inline-flex min-h-8 items-center gap-1 rounded-md px-2 font-medium text-primary hover:bg-accent"
            onClick={() => onRetry(entry.clientId)}
          >
            <IconRefresh size={13} aria-hidden />
            Retry
          </button>
          <button
            type="button"
            className="btn-outbox-edit inline-flex min-h-8 items-center gap-1 rounded-md px-2 text-foreground hover:bg-accent"
            onClick={() => onEdit(entry.clientId)}
            title="Put it back in the message box"
          >
            <IconPencil size={13} aria-hidden />
            Edit
          </button>
        </div>
      )}
    </div>
  );
}

/**
 * A link into an Application, in the conversation
 * (apps-in-the-conversation.md §5.3).
 *
 * Click opens the app beside the chat at that page; ⌘/Ctrl-click or the
 * card's own "open full width" opens it in the main view. The card is one
 * fixed shape whatever it is showing — waiting for the call's result, the
 * link, a refusal, an app that has since gone — so a transcript reserves its
 * height before anything loads (chat-scroll.md §5) and never shows a broken
 * spinner.
 */

import type { MouseEvent } from "react";
import { IconAlertTriangle, IconAppWindow, IconMaximize } from "@tabler/icons-react";

import { appLinkOutcome, type AppLink } from "../lib/appLink";
import { cn } from "../lib/utils";
import { usePanelStore } from "../stores/panelStore";
import { useSessionStore, type Message } from "../stores/sessionStore";
import { AppIcon } from "./AppIcon";

const CARD = "app-link-card flex h-16 w-full max-w-md items-center gap-3 rounded-xl border px-3";

/** The card for one `mcp__apps__open` call, read from the call's own
 * tool_result (by `tool_use_id`) — the link Octopus validated. */
export function AppLinkForToolUse({ sessionId, message }: { sessionId: string; message: Message }) {
  const toolUseId = message.tool_use_id;
  const result = useSessionStore((s) =>
    toolUseId
      ? (s.messages[sessionId] || []).find((m) => m.type === "tool_result" && m.tool_use_id === toolUseId)
      : undefined
  );
  const outcome = appLinkOutcome(result);
  if (outcome.kind === "pending") {
    return (
      <div className={cn(CARD, "border-gray-300 bg-gray-50 text-muted-foreground")} data-testid="app-link-pending">
        <IconAppWindow size={20} className="shrink-0" />
        <span className="text-[13px]">Linking an app…</span>
      </div>
    );
  }
  if (outcome.kind === "refused") {
    return (
      <div className={cn(CARD, "border-gray-300 bg-gray-50")} data-testid="app-link-refused">
        <IconAlertTriangle size={18} className="shrink-0 text-warn-foreground" />
        <div className="min-w-0 text-[12.5px] leading-snug">
          <div className="font-medium text-foreground">No link to show</div>
          <div className="truncate text-muted-foreground" title={outcome.reason}>
            {outcome.reason}
          </div>
        </div>
      </div>
    );
  }
  return <AppLinkCard sessionId={sessionId} link={outcome.link} />;
}

export function AppLinkCard({ sessionId, link }: { sessionId: string; link: AppLink }) {
  const app = useSessionStore((s) => s.applications.find((a) => a.id === link.app)) ?? null;
  const target = link.target ?? "";

  if (!app || app.archived) {
    return (
      <div className={cn(CARD, "border-gray-300 bg-gray-50 text-muted-foreground")} data-testid="app-link-card" aria-disabled="true">
        <IconAppWindow size={20} className="shrink-0" />
        <div className="min-w-0 text-[12.5px] leading-snug">
          <div className="truncate font-medium">{link.title}</div>
          <div>This application is no longer available.</div>
        </div>
      </div>
    );
  }

  const openFull = () => useSessionStore.getState().openApplication(app.id, target);
  const open = (e: MouseEvent) => {
    if (e.metaKey || e.ctrlKey) {
      openFull();
      return;
    }
    usePanelStore.getState().open(sessionId, { ...link, target });
  };

  return (
    <div
      className={cn(CARD, "group border-gray-300 bg-card transition-colors hover:border-primary/60")}
      data-testid="app-link-card"
    >
      <button
        type="button"
        onClick={open}
        className="flex min-w-0 flex-1 items-center gap-3 self-stretch text-left focus:outline-none"
        title={`Open ${link.title} beside the conversation (⌘/Ctrl-click: full width)`}
        aria-label={`Open ${link.title} beside the conversation`}
      >
        <AppIcon app={app} className="shrink-0" />
        <span className="min-w-0 leading-snug">
          <span className="block truncate text-[13.5px] font-semibold text-gray-950">{link.title}</span>
          <span className="block truncate text-[12px] text-muted-foreground">
            {link.subtitle || app.name}
            {target && <span className="font-mono"> · {target}</span>}
          </span>
        </span>
      </button>
      <button
        type="button"
        onClick={openFull}
        className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg text-gray-600 opacity-0 transition-opacity hover:bg-gray-100 hover:text-gray-950 group-hover:opacity-100 focus-visible:opacity-100"
        title="Open full width"
        aria-label={`Open ${link.title} full width`}
      >
        <IconMaximize size={15} />
      </button>
    </div>
  );
}

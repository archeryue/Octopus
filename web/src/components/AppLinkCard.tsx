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
import { IconAlertTriangle, IconAppWindow, IconFileText, IconMaximize } from "@tabler/icons-react";

import { appLinkOutcome, artifactOutcome, type AppLink } from "../lib/appLink";
import { act } from "../lib/sessionAction";
import { cn } from "../lib/utils";
import { useSessionStore, type Message } from "../stores/sessionStore";
import { AppIcon } from "./AppIcon";
import { ArtifactCard } from "./ArtifactCard";
import { SessionFrame } from "./SessionFrame";

const CARD = "app-link-card flex h-16 w-full max-w-md items-center gap-3 rounded-xl border px-3";

/** The tool_result answering `message`'s call, by `tool_use_id`. */
export function useResultOf(sessionId: string, message: Message): Message | undefined {
  const toolUseId = message.tool_use_id;
  return useSessionStore((s) =>
    toolUseId
      ? (s.messages[sessionId] || []).find((m) => m.type === "tool_result" && m.tool_use_id === toolUseId)
      : undefined
  );
}

/** The card for one `octox apps open` call (or an older `mcp__apps__open`), read from the call's own
 * tool_result (by `tool_use_id`) — the link Octopus validated. */
export function AppLinkForToolUse({ sessionId, message }: { sessionId: string; message: Message }) {
  const outcome = appLinkOutcome(useResultOf(sessionId, message));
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

/** The card for one `octox artifacts publish` call (or an older `mcp__artifacts__publish`, §6.5): the artifact,
 * opened in the Artifacts app beside the chat. The same card as an app link,
 * captioned with the file's path rather than the app's page. */
export function ArtifactForToolUse({ sessionId, message }: { sessionId: string; message: Message }) {
  const outcome = artifactOutcome(useResultOf(sessionId, message));
  if (outcome.kind === "pending") {
    return (
      <div className={cn(CARD, "border-gray-300 bg-gray-50 text-muted-foreground")} data-testid="artifact-pending">
        <IconFileText size={20} className="shrink-0" />
        <span className="text-[13px]">Publishing an artifact…</span>
      </div>
    );
  }
  if (outcome.kind === "refused") {
    return (
      <div className={cn(CARD, "border-gray-300 bg-gray-50")} data-testid="artifact-refused">
        <IconAlertTriangle size={18} className="shrink-0 text-warn-foreground" />
        <div className="min-w-0 text-[12.5px] leading-snug">
          <div className="font-medium text-foreground">Not published</div>
          <div className="truncate text-muted-foreground" title={outcome.reason}>
            {outcome.reason}
          </div>
        </div>
      </div>
    );
  }
  if (outcome.artifact) {
    return <ArtifactCard sessionId={sessionId} artifact={outcome.artifact} link={outcome.link} />;
  }
  // An answer from before an artifact's description was in it: the link
  // card, captioned with the path.
  if (!outcome.link) {
    return (
      <div className={cn(CARD, "border-gray-300 bg-gray-50 text-muted-foreground")} data-testid="artifact-unlinked">
        <IconFileText size={20} className="shrink-0" />
        <div className="min-w-0 text-[12.5px] leading-snug">
          <div className="truncate font-medium text-foreground">{outcome.title}</div>
          <div className="truncate">
            Published · <span className="font-mono">{outcome.path}</span> · restore Artifacts to open it
          </div>
        </div>
      </div>
    );
  }
  return <AppLinkCard sessionId={sessionId} link={outcome.link} detail={outcome.path} />;
}

/** `detail` captions the card in place of the app's page — an artifact's
 * path says more than `#/a/<id>`. */
export function AppLinkCard({
  sessionId,
  link,
  detail,
}: {
  sessionId: string;
  link: AppLink;
  detail?: string;
}) {
  const app = useSessionStore((s) => s.applications.find((a) => a.id === link.app)) ?? null;
  const target = link.target ?? "";

  if (!app || app.archived) {
    return (
      <SessionFrame
        className={cn(CARD, "border-gray-300 bg-gray-50 text-muted-foreground")}
        testId="app-link-card"
        data={{ "aria-disabled": "true" }}
      >
        <IconAppWindow size={20} className="shrink-0" />
        <div className="min-w-0 text-[12.5px] leading-snug">
          <div className="truncate font-medium">{link.title}</div>
          <div>This application is no longer available.</div>
        </div>
      </SessionFrame>
    );
  }

  const openFull = () => void act({ do: "full", app: app.id, target }, { by: "person" });
  const open = (e: MouseEvent) => {
    if (e.metaKey || e.ctrlKey) {
      openFull();
      return;
    }
    void act({ do: "open", sessionId, entry: { ...link, target } }, { by: "person" });
  };

  return (
    <SessionFrame
      className={cn(CARD, "group border-gray-300 bg-card transition-colors hover:border-primary/60")}
      testId="app-link-card"
    >
      <button
        type="button"
        onClick={open}
        className="flex min-w-0 flex-1 items-center gap-3 self-stretch text-left focus:outline-none"
        title={`Open ${link.title} beside the conversation (⌘/Ctrl-click: full width)`}
        aria-label={`Open ${link.title} beside the conversation`}
      >
        <AppIcon app={app} className="shrink-0" />
        <span className="min-w-0 flex-1 leading-snug">
          <span className="block truncate text-[13.5px] font-semibold text-gray-950">{link.title}</span>
          <span className="block truncate text-[12px] text-muted-foreground">
            {link.subtitle || app.name}
            {(detail ?? target) && <span className="font-mono"> · {detail ?? target}</span>}
          </span>
        </span>
      </button>
      {/* The app as it is now (app-tools-and-cards.md §7.1), not as it was
          when the link was made: the applications store follows every
          build and failure. A ready app needs no word. */}
      {app.status !== "ready" && (
        <span
          className={cn(
            "inline-flex h-5 shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] font-medium",
            app.status === "failed"
              ? "border-danger-border bg-danger-bg text-destructive"
              : "border-running-border bg-running-bg text-primary"
          )}
          data-testid="app-link-status"
          title={app.status === "failed" ? "The app's last build failed" : "The app is being built"}
        >
          {app.status === "building" && (
            <span className="inline-block size-2.5 animate-spin rounded-full border-[1.5px] border-primary/30 border-t-primary" />
          )}
          {app.status === "failed" ? "Build failed" : "Building"}
        </span>
      )}
      <button
        type="button"
        onClick={openFull}
        className="btn-app-link-full inline-flex size-8 shrink-0 items-center justify-center rounded-lg text-gray-600 opacity-0 transition-opacity hover:bg-gray-100 hover:text-gray-950 group-hover:opacity-100 focus-visible:opacity-100"
        title="Open full width"
        aria-label={`Open ${link.title} full width`}
      >
        <IconMaximize size={15} />
      </button>
    </SessionFrame>
  );
}

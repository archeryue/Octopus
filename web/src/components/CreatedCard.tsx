/**
 * The card for an Agent's `octox agents create` or `octox apps create`
 * (octo-cli.md §8.10), read from the call's own result: the Agent or
 * application it made, opened with a click and taken back with Undo, or why
 * nothing was made. Undo archives, as everywhere in Octopus: the row and its
 * files are kept and restore from the page's Archived section.
 *
 * What the card says follows the account's lists, not the answer alone: an
 * app built from a brief says Building until its build ends, and something
 * archived anywhere (here or on its page) says so.
 */

import { useState, type MouseEvent } from "react";
import { IconAlertTriangle, IconAppWindow, IconRobot } from "@tabler/icons-react";

import { archiveAgent } from "../api/agents";
import { archiveApplication } from "../api/applications";
import { createdOutcome } from "../lib/createdOutcome";
import { act } from "../lib/sessionAction";
import { cn } from "../lib/utils";
import { useSessionStore, type Message } from "../stores/sessionStore";
import { AppIcon } from "./AppIcon";
import { useResultOf } from "./AppLinkCard";
import { SessionFrame } from "./SessionFrame";
import { Button } from "./ui/button";

const CARD = "created-card flex h-16 w-full max-w-md items-center gap-3 rounded-xl border border-gray-300 bg-card px-3";

export function CreatedForToolUse({
  sessionId,
  message,
  what,
}: {
  sessionId: string;
  message: Message;
  what: "agent" | "app";
}) {
  const outcome = createdOutcome(what, useResultOf(sessionId, message));
  const token = useSessionStore((s) => s.token);
  const openAgentForm = useSessionStore((s) => s.openAgentForm);
  const liveAgent = useSessionStore((s) =>
    outcome.kind === "agent" ? s.agents.find((a) => a.id === outcome.id) ?? null : null
  );
  const liveApp = useSessionStore((s) =>
    outcome.kind === "app" ? s.applications.find((a) => a.id === outcome.id) ?? null : null
  );
  // The live lists hold only what is in use, so once one has loaded (it
  // always holds Octo, or the bundled apps), absent means archived — by Undo
  // here or on its page.
  const listLoaded = useSessionStore((s) => (what === "agent" ? s.agents.length : s.applications.length) > 0);
  const [undone, setUndone] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  if (outcome.kind === "pending") {
    return (
      <SessionFrame className={cn(CARD, "text-muted-foreground")} testId="created-card-pending">
        {what === "agent" ? <IconRobot size={20} className="shrink-0" /> : <IconAppWindow size={20} className="shrink-0" />}
        <span className="text-[13px]">{what === "agent" ? "Making an Agent…" : "Making an application…"}</span>
      </SessionFrame>
    );
  }
  if (outcome.kind === "refused") {
    return (
      <SessionFrame className={CARD} testId="created-card-refused">
        <IconAlertTriangle size={18} className="shrink-0 text-warn-foreground" />
        <div className="min-w-0 text-[12.5px] leading-snug">
          <div className="font-medium text-foreground">{what === "agent" ? "No Agent made" : "No application made"}</div>
          <div className="truncate text-muted-foreground" title={outcome.reason}>
            {outcome.reason}
          </div>
        </div>
      </SessionFrame>
    );
  }

  const live = outcome.kind === "agent" ? liveAgent : liveApp && !liveApp.archived ? liveApp : null;
  const gone = undone || (listLoaded && !live);

  const undo = async () => {
    setBusy(true);
    setError("");
    try {
      if (outcome.kind === "agent") await archiveAgent(token, outcome.id);
      else await archiveApplication(token, outcome.id);
      setUndone(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : "It could not be undone.");
    } finally {
      setBusy(false);
    }
  };

  const status = outcome.kind === "app" ? liveApp?.status ?? outcome.status : null;
  const open = (e: MouseEvent) => {
    if (gone) return;
    if (outcome.kind === "agent") {
      openAgentForm(outcome.id);
      return;
    }
    if (status !== "ready") return;
    const full = e.metaKey || e.ctrlKey;
    void act(
      full
        ? { do: "full", app: outcome.id, target: "" }
        : { do: "open", sessionId, entry: { app: outcome.id, target: "", title: outcome.name } },
      { by: "person" }
    );
  };

  const name = live?.name ?? outcome.name;
  const said =
    error ||
    (gone
      ? `Archived; restore it from the ${outcome.kind === "agent" ? "Agents" : "Applications"} page.`
      : outcome.kind === "agent"
        ? outcome.description || "One of your Agents now. Its settings are yours to change."
        : status === "building"
          ? "Being built from the brief…"
          : status === "failed"
            ? liveApp?.error || "It cannot be opened."
            : outcome.description + (outcome.backend ? " · with a backend" : ""));

  return (
    <SessionFrame
      className={cn(CARD, gone && "text-muted-foreground")}
      testId="created-card"
      data={{ "data-kind": outcome.kind, "data-id": outcome.id, "data-gone": gone ? "true" : undefined }}
    >
      <button
        type="button"
        className="flex min-w-0 flex-1 items-center gap-3 self-stretch text-left focus:outline-none disabled:cursor-default"
        onClick={open}
        disabled={gone || (outcome.kind === "app" && status !== "ready")}
        title={
          outcome.kind === "agent"
            ? "Open its settings"
            : "Open it beside the conversation (⌘/Ctrl-click: full width)"
        }
      >
        {outcome.kind === "app" && liveApp ? (
          <AppIcon app={liveApp} className="shrink-0" />
        ) : outcome.kind === "agent" && outcome.avatar ? (
          <span className="flex size-8 shrink-0 items-center justify-center text-[20px]" aria-hidden>
            {outcome.avatar}
          </span>
        ) : outcome.kind === "agent" ? (
          <IconRobot size={20} className="shrink-0 text-primary" />
        ) : (
          <IconAppWindow size={20} className="shrink-0 text-primary" />
        )}
        <span className="min-w-0 flex-1 text-[12.5px] leading-snug">
          <span className="block truncate font-medium text-foreground">
            {outcome.kind === "agent" ? "Made the Agent " : "Made the application "}
            <span className="font-semibold">{name}</span>
          </span>
          <span className="block truncate text-muted-foreground" title={said}>
            {said}
          </span>
        </span>
      </button>
      {status === "building" && !gone && (
        <span
          className="inline-flex h-5 shrink-0 items-center gap-1 rounded-full border border-running-border bg-running-bg px-2 text-[11px] font-medium text-primary"
          data-testid="created-card-building"
        >
          <span className="inline-block size-2.5 animate-spin rounded-full border-[1.5px] border-primary/30 border-t-primary" />
          Building
        </span>
      )}
      {!gone && (
        <Button size="sm" variant="outline" className="btn-created-undo" disabled={busy} onClick={() => void undo()}>
          Undo
        </Button>
      )}
    </SessionFrame>
  );
}

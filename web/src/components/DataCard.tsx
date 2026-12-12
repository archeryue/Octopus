/**
 * An app tool's card in the conversation (app-tools-and-cards.md §6, §7).
 *
 * The app describes, Octopus draws: a card is data in a closed vocabulary —
 * four layouts, a header, up to three actions — rendered here and nowhere
 * else, so nothing an app writes is markup. Every height is computed from
 * the card's *shape* (the first version's layout, rows, fields, actions)
 * before anything renders, so a card takes its final size at once, and a
 * later version — `app_card_updated` — changes what it says, never where the
 * transcript under it sits (chat-scroll.md §5).
 */

import { useMemo, type CSSProperties, type MouseEvent } from "react";
import { IconAlertTriangle, IconAppWindow, IconMaximize, IconSend } from "@tabler/icons-react";

import { primeAppCookie } from "../api/applications";
import {
  appToolOutcome,
  cardRows,
  newest,
  percent,
  type AppCard,
  type AppCardRecord,
  type AppCardShape,
} from "../lib/appCard";
import { act } from "../lib/sessionAction";
import { cn } from "../lib/utils";
import { useSessionStore, type Application, type Message } from "../stores/sessionStore";
import { AppIcon } from "./AppIcon";
import { SessionFrame } from "./SessionFrame";

/** One body row: a list item, a field, the progress bar's line. */
export const ROW_PX = 28;
const FRAME = "app-data-card w-full max-w-md overflow-hidden rounded-xl border bg-card";

type Tone = "ok" | "warn" | "error" | "busy" | "muted";

const TONE: Record<Tone, string> = {
  ok: "border-success-border bg-success-bg text-success-foreground",
  warn: "border-warn-border bg-warn-bg text-warn-foreground",
  error: "border-danger-border bg-danger-bg text-destructive",
  busy: "border-running-border bg-running-bg text-primary",
  muted: "border-gray-300 bg-gray-50 text-muted-foreground",
};

function StatusPill({ label, tone }: { label: string; tone: Tone }) {
  return (
    <span
      className={cn(
        "inline-flex h-5 max-w-[9rem] shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] font-medium",
        TONE[tone]
      )}
      data-testid="card-status"
      data-tone={tone}
    >
      {tone === "busy" && (
        <span className="inline-block size-2.5 shrink-0 animate-spin rounded-full border-[1.5px] border-primary/30 border-t-primary" />
      )}
      <span className="truncate">{label}</span>
    </span>
  );
}

/** Title, a subtitle line that is always reserved, and the status. */
function Header({
  app,
  title,
  subtitle,
  status,
}: {
  app: Application | null;
  title: string;
  subtitle: string;
  status: { label: string; tone: Tone } | null;
}) {
  return (
    <div className="flex h-14 items-center gap-3 px-3" data-testid="card-header">
      {app ? (
        <AppIcon app={app} className="shrink-0" />
      ) : (
        <span className="tile tile-plain shrink-0">
          <IconAppWindow size={16} />
        </span>
      )}
      <span className="min-w-0 flex-1 leading-snug">
        <span className="block truncate text-[13.5px] font-semibold text-gray-950" data-testid="card-title">
          {title}
        </span>
        <span className="block h-[18px] truncate text-[12px] text-muted-foreground" data-testid="card-subtitle">
          {subtitle}
        </span>
      </span>
      {status && <StatusPill label={status.label} tone={status.tone} />}
    </div>
  );
}

/** Body height in px: the rows, the list's or fields' padding, and the
 *  rule above them. Zero for a body with no rows; a media box is 16:9 of the
 *  card's width instead. */
function bodyHeight(shape: AppCardShape): number {
  const rows = cardRows(shape);
  return rows ? rows * ROW_PX + 8 + 1 : 0;
}

/** The whole card's height in px, from its shape alone — null for a media
 *  card, whose box is a ratio of its width. Exported so the tests can pin
 *  that every version of a card is the same height. */
export function cardHeight(shape: AppCardShape): number | null {
  if (shape.layout === "media") return null;
  const frame = 2;
  const header = 56;
  const actions = shape.actions ? 41 : 0;
  return frame + header + bodyHeight(shape) + actions;
}

function Body({
  card,
  shape,
  app,
  onItem,
  onSend,
}: {
  card: AppCard;
  shape: AppCardShape;
  app: Application | null;
  onItem: (target: string, title: string, e: MouseEvent) => void;
  onSend?: (text: string) => void;
}) {
  if (shape.layout === "media") {
    return <MediaBox card={card} app={app} />;
  }
  const rows = cardRows(shape);
  if (!rows) return null;
  const box: CSSProperties = { height: bodyHeight(shape) };

  if (shape.layout === "list") {
    const items = card.items ?? [];
    return (
      <ul className="border-t border-gray-200 py-1" style={box} data-testid="card-body">
        {Array.from({ length: rows }, (_, i) => {
          const item = items[i];
          if (!item) return <li key={i} style={{ height: ROW_PX }} aria-hidden />;
          const line = (
            <>
              <span className="truncate text-[12.5px] font-medium text-gray-900">{item.title}</span>
              {item.subtitle && (
                <span className="min-w-0 truncate text-[11.5px] text-muted-foreground">{item.subtitle}</span>
              )}
            </>
          );
          return (
            <li key={i} style={{ height: ROW_PX }} data-testid="card-item">
              {item.send != null && app ? (
                <button
                  type="button"
                  className="flex h-full w-full items-center gap-2 px-3 text-left hover:bg-gray-50 focus-visible:bg-gray-50 focus:outline-none disabled:cursor-not-allowed disabled:opacity-60"
                  onClick={() => onSend?.(item.send ?? "")}
                  disabled={!onSend}
                  title={`Sends: ${item.send}`}
                  data-item-send
                >
                  {line}
                </button>
              ) : item.target != null && app ? (
                <button
                  type="button"
                  className="flex h-full w-full items-center gap-2 px-3 text-left hover:bg-gray-50 focus-visible:bg-gray-50 focus:outline-none"
                  onClick={(e) => onItem(item.target ?? "", item.title, e)}
                  title={`Open ${item.title} beside the conversation (⌘/Ctrl-click: full width)`}
                >
                  {line}
                </button>
              ) : (
                <span className="flex h-full items-center gap-2 px-3">{line}</span>
              )}
            </li>
          );
        })}
      </ul>
    );
  }

  const fields = card.fields ?? [];
  const pct = shape.layout === "progress" ? percent(card.progress?.value) : null;
  return (
    <div className="border-t border-gray-200 py-1" style={box} data-testid="card-body">
      {shape.layout === "progress" && (
        <div className="flex items-center gap-3 px-3" style={{ height: ROW_PX }}>
          <div
            className="relative h-1.5 flex-1 overflow-hidden rounded-full bg-gray-200"
            role="progressbar"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={pct ?? undefined}
            aria-label={card.progress?.label || card.title}
          >
            {pct === null ? (
              <span className="card-progress-indeterminate absolute inset-y-0 w-1/3 rounded-full bg-primary/70" />
            ) : (
              <span className="absolute inset-y-0 left-0 rounded-full bg-primary transition-[width]" style={{ width: `${pct}%` }} />
            )}
          </div>
          <span className="w-28 shrink-0 truncate text-right text-[11.5px] text-muted-foreground">
            {card.progress?.label || (pct === null ? "" : `${pct}%`)}
          </span>
        </div>
      )}
      {Array.from({ length: shape.fields }, (_, i) => {
        const f = fields[i];
        return (
          <div key={i} className="flex items-center gap-3 px-3 text-[12.5px]" style={{ height: ROW_PX }} data-testid="card-field">
            <span className="w-28 shrink-0 truncate text-muted-foreground">{f?.label}</span>
            <span className="min-w-0 truncate text-gray-900" title={f?.value}>
              {f?.value}
            </span>
          </div>
        );
      })}
    </div>
  );
}

/** A 16:9 box with the app's image contained in it, and the caption over
 *  its foot. The box is the size whether the image has loaded or not. */
function MediaBox({ card, app }: { card: AppCard; app: Application | null }) {
  const token = useSessionStore((s) => s.token);
  // The image is one of the app's own files, served under /apps/{id}/ with
  // the app cookie — an <img> carries no Authorization header (AppIcon).
  useMemo(() => {
    if (card.image && token) primeAppCookie(token);
  }, [card.image, token]);
  return (
    <div className="relative aspect-video border-t border-gray-200 bg-gray-100" data-testid="card-body">
      {card.image && app && (
        <img
          src={`/apps/${app.id}/${card.image}`}
          alt={card.caption || card.title}
          className="absolute inset-0 size-full object-contain"
          data-testid="card-image"
        />
      )}
      {card.caption && (
        <span className="absolute inset-x-0 bottom-0 truncate bg-gradient-to-t from-black/60 to-transparent px-3 pb-1.5 pt-4 text-[12px] text-white">
          {card.caption}
        </span>
      )}
    </div>
  );
}

/** One card, at the newest version Octopus has of it. */
export function DataCard({
  sessionId,
  record,
  onSend,
}: {
  sessionId: string;
  record: AppCardRecord;
  onSend?: (text: string) => void;
}) {
  const live = useSessionStore((s) => s.cards[record.id]);
  const current = newest(live, record) ?? record;
  const card = current.card;
  const shape = current.shape;
  const app = useSessionStore((s) => s.applications.find((a) => a.id === current.app)) ?? null;
  if (!card || !shape) return null;

  const gone = !app || !!app.archived;
  const status: { label: string; tone: Tone } | null = gone
    ? { label: "App unavailable", tone: "muted" }
    : current.state === "error"
      ? { label: "Failed", tone: "error" }
      : card.status
        ? { label: card.status.label, tone: card.status.tone }
        : null;

  const openTarget = (target: string, title: string, e?: MouseEvent) => {
    if (gone || !app) return;
    if (e && (e.metaKey || e.ctrlKey)) {
      void act({ do: "full", app: app.id, target }, { by: "person" });
      return;
    }
    void act(
      { do: "open", sessionId, entry: { app: app.id, target, title, subtitle: app.name } },
      { by: "person" }
    );
  };

  return (
    <SessionFrame
      className={cn(FRAME, gone ? "border-gray-300 opacity-70" : "border-gray-300")}
      height={cardHeight(shape) ?? undefined}
      testId="app-data-card"
      data={{
        "data-card-id": current.id,
        "data-version": current.version,
        "data-layout": shape.layout,
        "aria-disabled": gone || undefined,
      }}
    >
      <Header
        app={app}
        title={card.title}
        subtitle={gone ? "This application is no longer available." : card.subtitle ?? ""}
        status={status}
      />
      <Body
        card={card}
        shape={shape}
        app={gone ? null : app}
        onItem={(t, title, e) => openTarget(t, title, e)}
        onSend={onSend && ((text) => void act({ do: "send", text, deliver: onSend }, { by: "person" }))}
      />
      {shape.actions && (
        <div className="flex h-[41px] items-center gap-1.5 border-t border-gray-200 px-2" data-testid="card-actions">
          {(card.actions ?? []).map((a, i) => {
            const icon = a.full != null ? <IconMaximize size={13} /> : a.send != null ? <IconSend size={13} /> : null;
            const title =
              a.send != null
                ? `Sends: ${a.send}`
                : a.full != null
                  ? `Open ${a.label} full width`
                  : `Open ${a.label} beside the conversation`;
            return (
              <button
                key={i}
                type="button"
                disabled={gone || (a.send != null && !onSend)}
                className="inline-flex h-7 max-w-[11rem] items-center gap-1.5 rounded-md border border-gray-300 bg-card px-2.5 text-[12px] font-medium text-gray-800 transition-colors hover:border-primary/60 hover:text-gray-950 disabled:cursor-not-allowed disabled:opacity-50"
                title={title}
                data-testid="card-action"
                onClick={(e) => {
                  if (a.send != null && onSend) void act({ do: "send", text: a.send, deliver: onSend }, { by: "person" });
                  else if (a.full != null && app) void act({ do: "full", app: app.id, target: a.full }, { by: "person" });
                  else if (a.open != null) openTarget(a.open, card.title, e);
                }}
              >
                {icon}
                <span className="truncate">{a.label}</span>
              </button>
            );
          })}
        </div>
      )}
    </SessionFrame>
  );
}

/** The card for one app-tool call, read from the call's own tool_result:
 *  the header while it runs, the card the app drew, or the failure. A call
 *  answered with text alone draws nothing — its result row says it. */
export function AppToolCard({
  sessionId,
  message,
  app,
  tool,
  onSend,
}: {
  sessionId: string;
  message: Message;
  /** The app and tool the call named (`lib/octoCall.ts`). */
  app: string;
  tool: string;
  onSend?: (text: string) => void;
}) {
  const toolUseId = message.tool_use_id;
  const result = useSessionStore((s) =>
    toolUseId
      ? (s.messages[sessionId] || []).find((m) => m.type === "tool_result" && m.tool_use_id === toolUseId)
      : undefined
  );
  const outcome = appToolOutcome(result);
  const label = tool.replace(/_/g, " ") || "app tool";

  if (outcome.kind === "card") {
    return <DataCard sessionId={sessionId} record={outcome.card} onSend={onSend} />;
  }
  if (outcome.kind === "text") return null;
  if (outcome.kind === "pending") {
    return (
      <div className={cn(FRAME, "border-gray-300")} data-testid="app-data-card-pending">
        <Header app={null} title={label} subtitle={`${app} app`} status={{ label: "Running", tone: "busy" }} />
      </div>
    );
  }
  return (
    <div className={cn(FRAME, "border-gray-300")} data-testid="app-data-card-failed">
      <div className="flex h-14 items-center gap-3 px-3">
        <IconAlertTriangle size={18} className="shrink-0 text-warn-foreground" />
        <span className="min-w-0 flex-1 leading-snug">
          <span className="block truncate text-[13.5px] font-semibold text-gray-950">{label}</span>
          <span className="block h-[18px] truncate text-[12px] text-muted-foreground" title={outcome.reason}>
            {outcome.reason}
          </span>
        </span>
        <StatusPill label="Failed" tone="error" />
      </div>
    </div>
  );
}

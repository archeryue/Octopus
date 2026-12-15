import { useMemo, useState } from "react";
import {
  IconChevronDown,
  IconChevronRight,
  IconTool,
  IconFile,
  IconDownload,
  IconArrowBarToRight,
  IconGitFork,
  IconRobot,
} from "@tabler/icons-react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import rehypeKatex from "rehype-katex";
import "katex/dist/katex.min.css";
import {
  useSessionStore,
  type AttachmentMetadata,
  type Message,
} from "../stores/sessionStore";
import { BgTaskChip, BgTaskChipNotStarted, BgTaskChipPlaceholder } from "./BgTaskChip";
import { bgRunOutcome } from "../lib/bgRunOutcome";
import { viewerUrls, type ViewerSource } from "../lib/viewerSource";
import { cn } from "../lib/utils";
import { MARKDOWN_IMAGE_HEIGHT, THUMB_MIN_FRAME, thumbnailBox } from "../lib/thumbnailBox";
import {
  AgentDelegationEventCard,
  parseDelegationEvent,
} from "./AgentDelegationEventCard";
import { AgentDelegationRequestCard } from "./AgentDelegationRequestCard";
import { SubagentCard } from "./SubagentCard";
import { AppLinkForToolUse, ArtifactForToolUse, useResultOf } from "./AppLinkCard";
import { NotifyCard } from "./NotifyCard";
import { AskCard } from "./AskCard";
import { connectorTool, connectorToolLabel, type ConnectorTool } from "../lib/connectorTool";
import { unwrap } from "../lib/octoCall";
import { SkillForToolUse } from "./SkillCard";
import { CreatedForToolUse } from "./CreatedCard";
import { AppToolCard } from "./DataCard";
import { InlinePluginView } from "./PluginView";
import { useViewStore } from "../stores/viewStore";
import { viewsByCall } from "../lib/pluginViews";
import type { PluginViewInfo } from "../api/views";
import { cardedCall } from "../lib/octoCall";

// Marker the backend prepends to the synthesized user message it
// injects when a bg task completes. Used to render those messages
// with a distinct "auto" badge so the user knows they didn't type it.
// Source of truth: server/bg_tasks.py render_delivery_prompt.
const BG_TASK_RESULT_PREFIX = "[bg-task-result]";

interface MessageBubbleProps {
  message: Message;
  sessionId: string;
  // Send text as the user's next message — an app card's `send` action
  // (app-tools-and-cards.md §6). Absent where nothing can be sent (a
  // partial answer, a read-only view), which disables those actions.
  onSend?: (text: string) => void;
  // Name + avatar of the agent that owns this session, used to label
  // assistant turns. Falls back to a harness-neutral "Assistant" when the
  // session has no owning agent.
  agentName?: string;
  agentAvatar?: string | null;
  // Render the body as plain text instead of markdown. Used for text that is
  // still streaming (inline-steering.md §12): re-parsing a growing string
  // through remark-gfm + remark-math on every 50ms flush is O(n²) work on a
  // long answer and janks the main thread, and half-written markdown (an
  // unclosed code fence, a lone table row) renders broken while it arrives.
  // The completed block that replaces it renders as markdown normally.
  plain?: boolean;
  // "Fork from here" affordance (session-rewind.md §6.1): rendered on
  // user messages when set + the message has a known seq. Called with the
  // rewind target seq.
  onFork?: (seq: number) => void;
}

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

/** A markdown image's size is unknown until it loads, so it renders in a fixed
 * frame (chat-scroll.md §5.2) — at its natural size it could be anything, and
 * the message would grow when it arrived. Click opens the full image. */
function MarkdownImage({ src, alt }: { src?: string; alt?: string }) {
  if (!src) return null;
  return (
    <a
      href={src}
      target="_blank"
      rel="noreferrer"
      className="md-image my-2 block w-full overflow-hidden rounded-md border border-border bg-muted/30"
      style={{ height: MARKDOWN_IMAGE_HEIGHT }}
    >
      <img src={src} alt={alt ?? ""} className="block h-full w-full object-contain" />
    </a>
  );
}

const MARKDOWN_COMPONENTS = {
  img: ({ src, alt }: { src?: string | Blob; alt?: string }) => (
    <MarkdownImage src={typeof src === "string" ? src : undefined} alt={alt} />
  ),
};

/** The files a user sent with a message. A click opens the viewer on it
 * (apps-in-the-conversation.md §3.1) with the message's other files as its
 * siblings; saving is the small download button revealed on hover or focus
 * — never the click. On touch there is no hover: the tap opens the viewer,
 * whose header has Download (`.attachment-download` is hidden there,
 * index.css). */
function AttachmentList({
  attachments,
  sessionId,
}: {
  attachments: AttachmentMetadata[];
  sessionId: string;
}) {
  const token = useSessionStore((s) => s.token);
  const sources = useMemo<ViewerSource[]>(
    () =>
      attachments.map((a) => ({ kind: "attachment", sessionId, attachmentId: a.id })),
    [attachments, sessionId]
  );
  return (
    <div className="msg-attachments mt-2 flex flex-wrap gap-2">
      {attachments.map((a, i) => {
        const source = sources[i];
        const urls = viewerUrls(source, token);
        const open = () => useSessionStore.getState().openViewerAt(source, sources);
        const label = `${a.filename} (${formatBytes(a.size)})`;
        const download = (placement: string) => (
          <a
            href={urls.download}
            download={a.filename}
            className={cn(
              "attachment-download flex items-center justify-center size-6 rounded-md opacity-0 transition-opacity group-hover:opacity-100 focus-visible:opacity-100",
              placement
            )}
            title={`Download ${a.filename}`}
            aria-label={`Download ${a.filename}`}
          >
            <IconDownload size={14} />
          </a>
        );
        if (a.mime_type.startsWith("image/")) {
          const box = thumbnailBox(a.width, a.height);
          return (
            <div
              key={a.id}
              className="attachment-thumb group relative rounded-md border border-border overflow-hidden bg-muted/40 hover:border-primary/60 focus-within:border-primary/60 transition-colors"
            >
              <button
                type="button"
                onClick={open}
                className="flex items-center justify-center focus:outline-none"
                style={{ minWidth: THUMB_MIN_FRAME, minHeight: THUMB_MIN_FRAME }}
                title={label}
                aria-label={`Open ${a.filename}`}
              >
                {/* Sized before it loads (chat-scroll.md §5.1): a thumbnail
                    that grows when it arrives pushes the newest message off
                    screen. */}
                <img
                  src={urls.bytes}
                  alt={a.filename}
                  width={box.width}
                  height={box.height}
                  style={{ width: box.width, height: box.height }}
                  className="block object-contain"
                />
              </button>
              {download("absolute right-1 top-1 bg-black/55 text-white hover:bg-black/70")}
            </div>
          );
        }
        return (
          <div
            key={a.id}
            className="attachment-chip group inline-flex items-center rounded-md border border-border bg-muted/40 text-xs text-foreground hover:border-primary/60 focus-within:border-primary/60 transition-colors"
          >
            <button
              type="button"
              onClick={open}
              className="inline-flex min-w-0 items-center gap-2 py-1.5 pl-2.5 pr-1 focus:outline-none"
              title={label}
              aria-label={`Open ${a.filename}`}
            >
              <IconFile size={14} className="text-muted-foreground shrink-0" />
              <span className="font-medium truncate max-w-[12rem]">{a.filename}</span>
              <span className="text-muted-foreground">{formatBytes(a.size)}</span>
            </button>
            {download("mr-1 text-muted-foreground hover:text-foreground hover:bg-accent")}
          </div>
        );
      })}
    </div>
  );
}

export function MessageBubble({
  message,
  sessionId,
  agentName,
  agentAvatar,
  plain = false,
  onFork,
  onSend,
}: MessageBubbleProps) {
  const assistantLabel = agentName || "Assistant";
  // Mirror the header's avatar treatment: show the agent's emoji, falling
  // back to the default octopus when an agent exists but set no avatar.
  const assistantAvatar = agentName ? agentAvatar || "🐙" : null;
  switch (message.type) {
    case "text":
      if (message.role === "user") {
        const isBgResult =
          typeof message.content === "string" &&
          message.content.startsWith(BG_TASK_RESULT_PREFIX);
        if (isBgResult) {
          return (
            <BgTaskResultMessage
              content={message.content as string}
              sessionId={sessionId}
            />
          );
        }
        // Agent-to-agent delegation injection (reply / question /
        // error). The DelegationManager injects these as user-message
        // turns starting with a `[agent-…:<name> delegation=…]` prefix.
        const delegationEvent = parseDelegationEvent(
          typeof message.content === "string" ? message.content : undefined
        );
        if (delegationEvent) {
          return <AgentDelegationEventCard event={delegationEvent} />;
        }
        return (
          /* No "You" label: the design says who spoke with the bubble's side
             and fill, and a label on every turn doubles the vertical noise in
             a long transcript. Rewind stays, revealed on hover. */
          <div className="msg msg-user group flex justify-end">
            <div className="max-w-[64%] space-y-1">
              {onFork && typeof message.seq === "number" && (
                /* `pr-12` reserves the corner the hover timestamp occupies —
                   the two used to overlap, with the time drawn over the label. */
                <div className="flex justify-end pr-12">
                  <button
                    type="button"
                    data-testid="fork-from-here"
                    className="fork-from-here inline-flex items-center gap-1 text-[11px] text-gray-700 opacity-0 transition-opacity hover:text-primary group-hover:opacity-100"
                    title="Rewind to this message and redo it"
                    onClick={() => onFork(message.seq as number)}
                  >
                    <IconGitFork size={12} />
                    Rewind to here
                  </button>
                </div>
              )}
              <div className="msg-content inline-block whitespace-pre-wrap break-words rounded-[14px] rounded-br-[4px] bg-primary px-4 py-3 text-[14px] leading-relaxed text-white">
                {message.content}
              </div>
              {message.steered && (
                /* Sent INTO the turn that was already running, rather than
                 * queued behind it (inline-steering.md §12). Worth saying so:
                 * the two look identical in the transcript but behave very
                 * differently, and knowing which you got is the whole point of
                 * having pressed enter mid-turn. */
                <div className="msg-steered-marker flex justify-end">
                  <span className="inline-flex items-center gap-1 font-mono text-[10.5px] text-primary-300">
                    <IconArrowBarToRight size={11} />
                    sent to the running turn
                  </span>
                </div>
              )}
              {message.attachments && message.attachments.length > 0 && (
                <AttachmentList
                  attachments={message.attachments}
                  sessionId={sessionId}
                />
              )}
            </div>
          </div>
        );
      }
      return (
        /* The agent speaks as the page: an identity tile in the left gutter
           and plain prose beside it — no card, no name row. */
        <div className="msg msg-assistant flex gap-3">
          <span
            className="tile tile-lg tile-plain mt-0.5"
            title={assistantLabel}
            aria-label={assistantLabel}
          >
            {assistantAvatar || "🐙"}
          </span>
          {/* `pr-12`: the hover timestamp sits in the row's top-right corner, so
              the first line of prose stops before it instead of running under it. */}
          <div className="msg-content markdown min-w-0 flex-1 pr-12 text-[14px] leading-[1.65] text-gray-900">
            {plain ? (
              <div className="msg-streaming-text whitespace-pre-wrap break-words">
                {message.content || ""}
              </div>
            ) : (
              <Markdown
                remarkPlugins={[remarkGfm, remarkMath]}
                rehypePlugins={[rehypeKatex]}
                components={MARKDOWN_COMPONENTS}
              >
                {message.content || ""}
              </Markdown>
            )}
          </div>
        </div>
      );

    case "tool_use":
      return (
        <ToolUseBlock message={message} sessionId={sessionId} onSend={onSend} agentName={assistantLabel} />
      );

    case "tool_result":
      return <ToolResultBlock message={message} />;

    case "tool_approval_request":
    case "question_request":
      return null; // handled by ToolApproval / QuestionPrompt component

    case "question_answer":
      if (message.auto) {
        // Nobody gave this answer (interaction-review.md §1.3): one line,
        // with what the Agent was told folded away.
        return (
          <div className="msg msg-system msg-auto-answer flex justify-center py-1">
            <details className="max-w-[85%] text-center text-xs text-muted-foreground">
              <summary className="cursor-pointer list-none">
                No one answered in time, so {assistantLabel} chose.{" "}
                <span className="underline decoration-dotted">What it was told</span>
              </summary>
              <div className="mt-2 whitespace-pre-wrap break-words rounded-md bg-muted px-3 py-2 text-left">
                {message.content}
              </div>
            </details>
          </div>
        );
      }
      return (
        <div className="msg msg-user flex justify-end">
          <div className="max-w-[85%] space-y-1">
            <div className="msg-label text-xs font-semibold text-muted-foreground text-right">
              You
            </div>
            <div className="msg-content msg-question-answer inline-block whitespace-pre-wrap break-words rounded-[14px] rounded-br-[4px] bg-primary px-4 py-3 text-[14px] italic leading-relaxed text-white">
              {message.content}
            </div>
          </div>
        </div>
      );

    case "result":
      return (
        <div className="msg msg-system flex justify-center py-1">
          <span className="result-badge rounded-full bg-gray-100 px-3 py-1 font-mono text-[11px] uppercase tracking-wider text-gray-700">
            Done{message.cost != null ? ` · $${message.cost.toFixed(4)}` : ""}
          </span>
        </div>
      );

    // Ephemeral, client-side system note (e.g. the /schedule command's
    // confirmation or a parse-error hint). Centered pill, not attributed to
    // the user or to Claude. Not persisted — clears on reload.
    case "notice":
      return (
        <div className="msg msg-notice flex justify-center py-1">
          <span
            className={`notice-pill max-w-[85%] rounded-full border px-3 py-1 text-xs ${
              message.is_error
                ? "border-destructive/30 bg-destructive/10 text-destructive"
                : "border-border bg-muted text-muted-foreground"
            }`}
          >
            {message.content}
          </span>
        </div>
      );

    // A question that will never be answered, and why — its form is gone.
    case "question_withdrawn":
      return (
        <div className="msg msg-notice flex justify-center py-1" data-testid="question-withdrawn">
          <span className="notice-pill max-w-[85%] rounded-full border border-border bg-muted px-3 py-1 text-xs text-muted-foreground">
            No longer waiting for an answer: {message.content}
          </span>
        </div>
      );

    case "error":
      return (
        <div className="msg msg-error space-y-1">
          <div className="msg-label text-xs font-semibold text-destructive">
            Error
          </div>
          <div className="msg-content whitespace-pre-wrap break-words rounded-xl border border-danger-border bg-danger-bg px-4 py-3 text-[13.5px] text-destructive">
            {message.content}
          </div>
        </div>
      );

    default:
      return null;
  }
}

const NO_VIEWS: PluginViewInfo[] = [];
const NO_MESSAGES: Message[] = [];

function PageForToolUse({ sessionId, message }: { sessionId: string; message: Message }) {
  const views = useViewStore((s) => s.views[sessionId]) ?? NO_VIEWS;
  const messages = useSessionStore((s) => s.messages[sessionId]) ?? NO_MESSAGES;
  if (!views.length || !message.tool_use_id) return null;
  const view = viewsByCall(messages, views).get(message.tool_use_id);
  return view ? <InlinePluginView sessionId={sessionId} view={view} /> : null;
}

function ToolUseBlock({
  message,
  sessionId,
  onSend,
  agentName,
}: {
  message: Message;
  sessionId: string;
  onSend?: (text: string) => void;
  agentName: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const asked = cardedCall(message);
  // A question to the person is the card alone: its shell call and JSON are
  // Octopus's wiring, and the form to answer is drawn below.
  if (asked?.kind === "ask_user") {
    return <AskCard sessionId={sessionId} message={message} questions={asked.questions} agentName={agentName} />;
  }
  // So is telling the person: what it said, and where it went.
  if (asked?.kind === "notify") {
    return <NotifyCard sessionId={sessionId} message={message} title={asked.title} agentName={agentName} />;
  }
  const viaConnector = connectorTool(message.tool_name);
  if (viaConnector) {
    return <ConnectorCallBlock message={message} sessionId={sessionId} call={viaConnector} />;
  }
  const inputStr = message.tool_input
    ? JSON.stringify(message.tool_input, null, 2)
    : "";
  const preview = (() => {
    const input = message.tool_input;
    if (input && "command" in input) return String(input.command).slice(0, 80);
    if (input && "file_path" in input) return String(input.file_path);
    return null;
  })();

  // The card this call draws, if any: an `octox` command the server read off
  // the shell call, or an older transcript's MCP call (`lib/octoCall.ts`).
  // What each card shows is read from the call's own tool_result.
  const call = cardedCall(message);

  return (
    <div className="space-y-1.5">
      <div className="msg msg-tool overflow-hidden rounded-lg border border-gray-300 bg-gray-50">
        <button
          type="button"
          /* `pr-12`, like every other shape: the hover timestamp lives in
             this corner, and a long tool argument would run under it. */
          className="tool-header flex w-full items-center gap-2 px-3 py-2 pr-12 text-left font-mono text-[12px] transition-colors hover:bg-gray-100"
          onClick={() => setExpanded(!expanded)}
        >
          <span className="tool-icon text-muted-foreground shrink-0">
            {expanded ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
          </span>
          <IconTool size={14} className="text-primary shrink-0" />
          <span className="tool-name shrink-0 font-medium text-primary">
            {message.tool_name}
          </span>
          {preview && (
            <code className="tool-preview truncate text-xs text-muted-foreground font-mono">
              {preview}
            </code>
          )}
        </button>
        {expanded && (
          <pre className="tool-detail max-h-80 overflow-x-auto overflow-y-auto whitespace-pre-wrap break-words border-t border-gray-300 bg-card px-4 py-2.5 font-mono text-[11.5px] text-gray-900">
            {inputStr}
          </pre>
        )}
      </div>
      {call?.kind === "bg_run" && (
        <BgChipForToolUse sessionId={sessionId} message={message} command={call.command} />
      )}
      {call?.kind === "apps_open" && <AppLinkForToolUse sessionId={sessionId} message={message} />}
      {(call?.kind === "skills_write" || call?.kind === "skills_propose") && (
        <SkillForToolUse sessionId={sessionId} message={message} />
      )}
      {call?.kind === "agents_create" && <CreatedForToolUse sessionId={sessionId} message={message} what="agent" />}
      {call?.kind === "apps_create" && <CreatedForToolUse sessionId={sessionId} message={message} what="app" />}
      {call?.kind === "artifacts_publish" && (
        <ArtifactForToolUse sessionId={sessionId} message={message} />
      )}
      {call?.kind === "app_tool" && (
        <AppToolCard
          sessionId={sessionId}
          message={message}
          app={call.app}
          tool={call.tool}
          onSend={onSend}
        />
      )}
      {/* Native sub-agents (native-subagents.md). Deliberately NOT matched on
        * the tool's name: Claude Code has called it `Task` and now `Agent`,
        * and Codex's is `subagent:<tool>`. The run is keyed by tool_use_id,
        * so the card renders exactly when there is a run to show and nothing
        * otherwise — no name list to keep in step with two CLIs. */}
      <SubagentCard sessionId={sessionId} toolUseId={message.tool_use_id} />
      {/* A Connector's page (mcp-apps-host.md §7): matched to this call by id
        * where its CLI named it, else in order (lib/pluginViews.ts). */}
      <PageForToolUse sessionId={sessionId} message={message} />
      {call?.kind === "delegate" && call.agent && call.request && (
        <AgentDelegationRequestCard
          sessionId={sessionId}
          toolUseId={message.tool_use_id}
          agentName={call.agent}
          request={call.request}
          files={call.files}
        />
      )}
    </div>
  );
}

/**
 * Bridges a background-task call (`octox bg run`, or `mcp__bg__run` in an
 * older transcript) → the live BgTaskChip.
 *
 * The task id is the server's, so the tool_use cannot carry it; the call's
 * own tool_result (same `tool_use_id`) does — the task `octox` printed — or
 * says no task was started, for a call the model got wrong or Octopus
 * refused (`bgRunOutcome`). That is what this follows, so a rejected call
 * says so instead of waiting for a task that will never register, and two
 * runs of the same command each find their own task.
 *
 * Before the result arrives — the moment between the call and its answer —
 * the newest `bg_started` task with this command stands in, so the chip is
 * live as soon as the task is.
 */
function BgChipForToolUse({
  sessionId,
  message,
  command,
}: {
  sessionId: string;
  message: Message;
  /** The task's command, as the server records it. */
  command: string;
}) {
  const toolUseId = message.tool_use_id;
  // The message object itself: a stable store reference, so the selector
  // returns the same value until the result actually changes.
  const result = useSessionStore((s) =>
    toolUseId
      ? (s.messages[sessionId] || []).find(
          (m) => m.type === "tool_result" && m.tool_use_id === toolUseId
        )
      : undefined
  );
  const outcome = bgRunOutcome(result);
  const startedByCommand = useSessionStore((s) => {
    if (outcome.kind !== "pending" || !command) return null;
    const tasks = s.bgTasks[sessionId] || [];
    return [...tasks].reverse().find((t) => t.command === command)?.id ?? null;
  });
  if (outcome.kind === "not_started") {
    return <BgTaskChipNotStarted reason={outcome.reason} />;
  }
  const taskId = outcome.kind === "started" ? outcome.taskId : startedByCommand;
  if (!taskId) {
    return <BgTaskChipPlaceholder label="Waiting for bg task to register…" />;
  }
  return <BgTaskChip sessionId={sessionId} taskId={taskId} />;
}

function BgTaskResultMessage({
  content,
  sessionId: _sessionId,
}: {
  content: string;
  sessionId: string;
}) {
  const [expanded, setExpanded] = useState(false);
  // Strip the marker for display — it's only a routing hint, not part
  // of the human-facing text.
  const stripped = content.startsWith(BG_TASK_RESULT_PREFIX)
    ? content.slice(BG_TASK_RESULT_PREFIX.length).trimStart()
    : content;
  // Show only the first line collapsed; that line is the "finished
  // with status …" summary which is the most-important info.
  const firstLine = stripped.split("\n", 1)[0];
  return (
    <div className="msg msg-bg-result flex justify-end">
      <div className="max-w-[85%] space-y-1">
        <div className="msg-label text-xs font-semibold text-muted-foreground text-right flex items-center justify-end gap-1.5">
          <IconRobot size={12} className="text-muted-foreground" />
          <span>Auto · bg-task result</span>
        </div>
        <button
          type="button"
          onClick={() => setExpanded((e) => !e)}
          className="msg-content w-full text-left inline-block rounded-lg border border-dashed border-border bg-muted/30 px-4 py-3 text-sm text-foreground hover:bg-muted/50 transition-colors"
          title={expanded ? "Collapse" : "Expand full result"}
          aria-expanded={expanded}
        >
          <div className="flex items-start gap-2">
            <span className="text-muted-foreground shrink-0 mt-0.5">
              {expanded ? <IconChevronDown size={12} /> : <IconChevronRight size={12} />}
            </span>
            {expanded ? (
              <pre className="m-0 flex-1 font-mono text-xs whitespace-pre-wrap break-words">
                {stripped}
              </pre>
            ) : (
              <span className="flex-1">{firstLine}</span>
            )}
          </div>
        </button>
      </div>
    </div>
  );
}

/**
 * A Connector's tool call with its answer in one row (interaction-review.md
 * §2.7): named "Lamp House · pick", its answer unwrapped from the content
 * blocks the model was handed and previewed on the row, the arguments and the
 * whole answer under it when opened. Its page, if it brought one, is drawn
 * below as before.
 */
function ConnectorCallBlock({
  message,
  sessionId,
  call,
}: {
  message: Message;
  sessionId: string;
  call: ConnectorTool;
}) {
  const [expanded, setExpanded] = useState(false);
  const installations = useSessionStore((s) => s.connectorInstallations);
  const catalog = useSessionStore((s) => s.connectorCatalog);
  const result = useResultOf(sessionId, message);
  const label = connectorToolLabel(call, installations, catalog);
  const raw = typeof result?.content === "string" ? result.content : result?.content != null ? JSON.stringify(result.content) : "";
  const body = raw ? unwrap(raw) : "";
  const answer = typeof body === "string" ? body : JSON.stringify(body, null, 2);
  const errored = !!result?.is_error;
  const args = message.tool_input && Object.keys(message.tool_input).length ? JSON.stringify(message.tool_input, null, 2) : "";
  return (
    <div className="space-y-1.5">
      <div
        className={`msg msg-tool msg-connector-call overflow-hidden rounded-lg border ${
          errored ? "border-destructive/50 bg-destructive/5" : "border-gray-300 bg-gray-50"
        }`}
        data-testid="connector-call"
      >
        <button
          type="button"
          className="tool-header flex w-full items-center gap-2 px-3 py-2 pr-12 text-left text-[12.5px] transition-colors hover:bg-gray-100"
          onClick={() => setExpanded(!expanded)}
          title={message.tool_name}
        >
          <span className="tool-icon shrink-0 text-muted-foreground">
            {expanded ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
          </span>
          <IconTool size={14} className="shrink-0 text-primary" />
          <span className="connector-call-name shrink-0 font-medium text-primary">{label}</span>
          {!expanded && (
            <span className={`connector-call-preview truncate ${errored ? "text-destructive" : "text-muted-foreground"}`}>
              {result ? answer.split("\n").find((l) => l.trim()) ?? "" : "…"}
            </span>
          )}
        </button>
        {expanded && (
          <div className="border-t border-gray-300 bg-card px-4 py-2.5 text-[12px]">
            {args && (
              <>
                <div className="mb-1 text-[11px] font-medium text-muted-foreground">Asked with</div>
                <pre className="mb-2.5 max-h-48 overflow-auto whitespace-pre-wrap break-words font-mono text-[11.5px] text-gray-900">
                  {args}
                </pre>
              </>
            )}
            <div className="mb-1 text-[11px] font-medium text-muted-foreground">
              {errored ? "It failed" : "Its answer"}
            </div>
            <div
              className={`connector-call-answer max-h-80 overflow-auto whitespace-pre-wrap break-words ${
                errored ? "text-destructive" : "text-gray-900"
              }`}
            >
              {result ? answer || "(nothing)" : "Waiting for its answer…"}
            </div>
          </div>
        )}
      </div>
      <PageForToolUse sessionId={sessionId} message={message} />
    </div>
  );
}

function ToolResultBlock({ message }: { message: Message }) {
  const [expanded, setExpanded] = useState(false);
  const content = message.content || "";
  const previewStr =
    typeof content === "string" ? content.slice(0, 120) : String(content);
  const errored = !!message.is_error;

  return (
    <div
      className={`msg msg-tool-result rounded-lg border overflow-hidden ${
        errored
          ? "error border-destructive/50 bg-destructive/5"
          : "border-border bg-card"
      }`}
    >
      <button
        type="button"
        /* `pr-12` — the same reserved corner. */
        className="tool-header w-full flex items-center gap-2 px-3 py-2 pr-12 text-left text-sm hover:bg-accent/50 transition-colors"
        onClick={() => setExpanded(!expanded)}
      >
        <span className="tool-icon text-muted-foreground shrink-0">
          {expanded ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
        </span>
        <span
          className={`tool-result-label text-xs font-semibold uppercase tracking-wider shrink-0 ${
            errored ? "text-destructive" : "text-green-700"
          }`}
        >
          {errored ? "Error" : "Result"}
        </span>
        {!expanded && (
          <code className="tool-preview truncate text-xs text-muted-foreground font-mono">
            {previewStr}
          </code>
        )}
      </button>
      {expanded && (
        <pre
          className={`tool-detail border-t px-4 py-2.5 text-xs font-mono whitespace-pre-wrap break-words max-h-80 overflow-y-auto ${
            errored
              ? "border-destructive/30 bg-destructive/5 text-destructive"
              : "border-border bg-muted/40 text-foreground"
          }`}
        >
          {content}
        </pre>
      )}
    </div>
  );
}

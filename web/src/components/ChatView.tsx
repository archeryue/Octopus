import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  IconArrowUp,
  IconFile,
  IconMenu2,
  IconPaperclip,
  IconPlayerStop,
  IconX,
} from "@tabler/icons-react";
import { Virtuoso, type ListProps, type VirtuosoHandle } from "react-virtuoso";
import {
  useSessionStore,
  type AttachmentMetadata,
  type Message,
  type PendingQuestion,
  type SessionInfo,
} from "../stores/sessionStore";
import { ErrorBoundary } from "./ErrorBoundary";
import { MessageCrashed } from "./Crashed";
import { ForkDialog } from "./ForkDialog";
import { MessageBubble } from "./MessageBubble";
import { StepsRow } from "./StepsRow";
import { OutboxBubble } from "./OutboxBubble";
import { scheduleFromText } from "../api/schedules";
import { entriesFor, useOutboxStore } from "../stores/outboxStore";
import { retry as retryOutbox, takeBack } from "../lib/outbox";
import { readDraft, writeDraft } from "../lib/drafts";
import { MessageTime, minuteOf } from "./MessageTime";
import { ModelPickerDialog } from "./ModelPickerDialog";
import { isImeComposing } from "../lib/composerKeys";
import { isAutoInjectedPrompt } from "../lib/injectedTurns";
import {
  IDLE as HISTORY_IDLE,
  caretWantsHistory,
  historyFromMessages,
  recallNext,
  recallPrev,
} from "../lib/composerHistory";
import { OctopusLogo } from "./OctopusLogo";
import { CredentialPicker } from "./CredentialPicker";
import { EngineBanner } from "./EngineBanner";
import { PageHeader } from "./PageHeader";
import { QuestionPrompt, type AnswerPayload } from "./QuestionPrompt";
import { ToolApproval } from "./ToolApproval";
import {
  SlashCommandMenu,
  buildRememberPrompt,
  filterSlashCommands,
  type SlashCommand,
} from "./SlashCommandMenu";
import { Button } from "./ui/button";
import { isSessionBusy } from "../lib/deferredFork";
import { loadOlderMessages } from "../lib/transcript";
import { chatItems, isSteps, stepIds, subagentCalls, type ChatItem } from "../lib/foldSteps";
import { useStickToBottom } from "../hooks/useStickToBottom";

const EMPTY_MESSAGES: Message[] = [];

// Mirror of server/attachments.py MAX_ATTACHMENTS_PER_MESSAGE. Kept as a
// constant rather than a contract type because it's a UX cap (so we can
// disable the file picker once full), not a wire shape.
const MAX_ATTACHMENTS_PER_MESSAGE = 10;
// Virtuoso's estimate for a message it has not measured yet (chat-scroll.md
// §3.4): the median rendered height of 300 real messages — the latest 100 of
// the three longest sessions on the deployed install, measured at 1280×900 on
// 2026-11-27 (p25 45, median 46, p75 48; the mean, 104, is a few long replies).
// Most messages are short — collapsed thinking, tool cards, one-line results.
const DEFAULT_MESSAGE_HEIGHT = 46;
const MAX_FILE_BYTES = 25 * 1024 * 1024;

/** True on a device whose primary input can't hover — a phone or tablet.
 *
 * Read at the moment of the keystroke rather than cached in state: a tablet
 * with a keyboard attached mid-session changes the answer, and this is cheap.
 */
function isTouchDevice(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(hover: none)").matches
  );
}

// A file the user picked but hasn't sent yet. Lives in the composer
// only — once the WS send_message fires, the server's user_message
// broadcast carries the AttachmentMetadata into the chat history.
interface PendingAttachment {
  // Stable id used as React key + remove-target. Independent from the
  // server-assigned attachment id (which only exists after upload).
  uid: string;
  file: File;
  status: "uploading" | "ready" | "error";
  meta?: AttachmentMetadata;
  error?: string;
}

interface Props {
  sendMessage: (
    sessionId: string,
    content: string,
    attachmentIds?: string[],
    attachments?: AttachmentMetadata[]
  ) => void;
  interrupt: (sessionId: string) => void;
  approveTool: (sessionId: string, toolUseId: string) => void;
  denyTool: (sessionId: string, toolUseId: string) => void;
  answerQuestion: (
    sessionId: string,
    questionId: string,
    answers: AnswerPayload[]
  ) => void;
  connected: boolean;
  onToggleSidebar: () => void;
  // Open the all-agents Schedules overview (App owns the dialog). Used by the
  // bare `/schedule` command.
  onOpenSchedules: () => void;
}

const EMPTY_QUEUE: string[] = [];
const EMPTY_QUESTIONS: PendingQuestion[] = [];

export function ChatView({
  sendMessage,
  interrupt,
  approveTool,
  denyTool,
  answerQuestion,
  connected,
  onToggleSidebar,
  onOpenSchedules,
}: Props) {
  // What is in the box, kept per conversation and across a reload
  // (lib/drafts): a long message is never lost to a switch or a closed tab.
  const [input, setInputState] = useState(() =>
    readDraft(useSessionStore.getState().activeSessionId)
  );
  const [pendingAttachments, setPendingAttachments] = useState<PendingAttachment[]>([]);
  const [isDragOver, setIsDragOver] = useState(false);
  // Fork dialog (session-rewind.md §6.1-6.2). `null` = closed; `{}` = the
  // /fork picker; `{ seq }` = the per-message "Fork from here" confirm step.
  const [forkDialog, setForkDialog] = useState<{ seq?: number } | null>(null);
  const [modelPickerOpen, setModelPickerOpen] = useState(false);
  // Slash-command autocomplete: which item is highlighted, and whether the
  // user dismissed the menu with Esc (re-opens as soon as they type again).
  const [slashIndex, setSlashIndex] = useState(0);
  // Composer history (shell-style ArrowUp/ArrowDown).
  const [history, setHistory] = useState(HISTORY_IDLE);
  const [slashDismissed, setSlashDismissed] = useState(false);
  // Asks for the caret at the end of the box once the value it was set to is
  // in the DOM. A layout effect, not a later animation frame: a frame could
  // fire after the person (or a test) had already selected the text to
  // replace it, and collapse that selection, so what they typed was appended.
  const [caretToEnd, setCaretToEnd] = useState(0);
  useLayoutEffect(() => {
    if (!caretToEnd) return;
    const ta = textareaRef.current;
    if (!ta) return;
    ta.focus();
    const end = ta.value.length;
    ta.setSelectionRange(end, end);
  }, [caretToEnd]);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  // Counter for nested dragenter/dragleave events — without this the
  // overlay flickers as the cursor crosses child elements (textarea,
  // chips, etc.) because each crossing fires a leave on the parent.
  const dragCounter = useRef(0);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  // Every change to the box is that conversation's draft. The session is read
  // at the moment of the change, so the setter stays one stable function.
  const setInput = useCallback((text: string) => {
    setInputState(text);
    writeDraft(useSessionStore.getState().activeSessionId, text);
  }, []);
  // Another conversation opened: the box holds its own draft.
  const [draftSession, setDraftSession] = useState(activeSessionId);
  if (draftSession !== activeSessionId) {
    setDraftSession(activeSessionId);
    setInputState(readDraft(activeSessionId));
  }
  // What this person sent here that Octopus hasn't shown back yet.
  const outboxAll = useOutboxStore((s) => s.entries);
  const outboxEntries = useMemo(
    () => entriesFor(outboxAll, activeSessionId),
    [outboxAll, activeSessionId]
  );
  const messagesMap = useSessionStore((s) => s.messages);
  const streamingMap = useSessionStore((s) => s.streamingText);
  const messages = activeSessionId ? (messagesMap[activeSessionId] ?? EMPTY_MESSAGES) : EMPTY_MESSAGES;
  // What the list shows: a result its call's card already says, in full, is
  // left to the card (`lib/cardedTools`), and each run of routine steps is one
  // folded row (`lib/foldSteps`). A native sub-agent's call never folds.
  const subagentRuns = useSessionStore((s) => (activeSessionId ? s.subagents[activeSessionId] : undefined));
  const shown = useMemo(
    () => chatItems(messages, subagentCalls(subagentRuns)),
    [messages, subagentRuns]
  );
  // Which folded runs the reader opened, by their calls' ids: a run that
  // grows while it is open stays open.
  const [openSteps, setOpenSteps] = useState<ReadonlySet<string>>(() => new Set());
  const toggleSteps = useCallback((ids: string[]) => {
    setOpenSteps((cur) => {
      const next = new Set(cur);
      const isOpen = ids.some((id) => cur.has(id));
      for (const id of ids) {
        if (isOpen) next.delete(id);
        else next.add(id);
      }
      return next;
    });
  }, []);
  const streamingText = activeSessionId ? (streamingMap[activeSessionId] ?? "") : "";
  const sessions = useSessionStore((s) => s.sessions);
  const archivedSessions = useSessionStore((s) => s.archivedSessions);
  const agents = useSessionStore((s) => s.agents);
  const activeSession = useMemo(
    () =>
      sessions.find((s) => s.id === activeSessionId) ??
      archivedSessions.find((s) => s.id === activeSessionId),
    [sessions, archivedSessions, activeSessionId]
  );
  const activeAgent = useMemo(
    () => agents.find((a) => a.id === activeSession?.agent_id),
    [agents, activeSession?.agent_id]
  );
  // Display name for assistant attribution throughout the chat. Harness-
  // neutral fallback when the session has no owning agent.
  const agentLabel = activeAgent?.name || "Assistant";
  // Who the home screen's "New session" is with: the Agent picked in the
  // sidebar if its row is there to open the form in, else the system Agent.
  const pickedAgentId = useSessionStore((s) => s.activeAgentId);
  const homeAgent = useMemo(
    () =>
      agents.find((a) => a.id === pickedAgentId && (a.pinned || a.is_system)) ??
      agents.find((a) => a.is_system) ??
      agents[0],
    [agents, pickedAgentId]
  );
  const isArchived = !!activeSession?.archived;
  const pendingQueueMap = useSessionStore((s) => s.pendingQueue);
  const pendingQueue = activeSessionId
    ? (pendingQueueMap[activeSessionId] ?? EMPTY_QUEUE)
    : EMPTY_QUEUE;
  const pendingQuestionsMap = useSessionStore((s) => s.pendingQuestions);
  const pendingQuestions = activeSessionId
    ? (pendingQuestionsMap[activeSessionId] ?? EMPTY_QUESTIONS)
    : EMPTY_QUESTIONS;
  const pendingForksMap = useSessionStore((s) => s.pendingForks);
  // Forks whose POST is currently in flight — guards the watcher against
  // double-firing the same deferred fork across re-renders.
  const forksInFlight = useRef<Set<string>>(new Set());
  // Bounded backoff for the 409-race retry path: per-session attempt count +
  // outstanding retry timers, and a tick that re-runs the watcher when a
  // backoff elapses (the frontend may see the session as idle while the
  // backend is still briefly busy for a reason isSessionBusy can't see — an
  // active delegation, another tab's fork — so we can't rely on a store change
  // to re-trigger). See the deferred-fork watcher below.
  const forkAttempts = useRef<Map<string, number>>(new Map());
  const forkRetryTimers = useRef<Map<string, ReturnType<typeof setTimeout>>>(
    new Map()
  );
  const [forkRetryTick, setForkRetryTick] = useState(0);
  // Drop a session's deferred-fork backoff state (pending timer + attempt
  // count) — called whenever its intent is resolved or abandoned so a stale
  // timer can't re-fire it. Closes over stable refs; safe to recreate.
  const clearForkBackoff = (sid: string) => {
    const t = forkRetryTimers.current.get(sid);
    if (t !== undefined) {
      clearTimeout(t);
      forkRetryTimers.current.delete(sid);
    }
    forkAttempts.current.delete(sid);
  };
  const virtuosoRef = useRef<VirtuosoHandle>(null);
  // Anchored to the newest message while the reader is there
  // (docs/plans/chat-scroll.md): any height change — an image arriving, a
  // card filling in, streamed text — keeps the bottom on screen.
  const stick = useStickToBottom(activeSessionId, messages[messages.length - 1], virtuosoRef);
  const { jumpToLatest } = stick;

  // Scroll-back over a windowed transcript (polish-2026-09.md §4 B2). An open
  // returns the most recent 200 messages; reaching the top asks for the page
  // before them. Prepending has to leave the view exactly where it was, which
  // Virtuoso does through `firstItemIndex`: the list is addressed from a large
  // start index that decreases by the number of items added in front. It resets
  // per session, because each carries its own window.
  // The store moves the start back in the same update that prepends the page
  // (`headShift`), so the list never renders the longer data with the old start.
  const START_INDEX = 1_000_000;
  const headShift = useSessionStore((s) => (activeSessionId ? (s.headShift[activeSessionId] ?? 0) : 0));
  const firstItemIndex = START_INDEX - headShift;
  const [loadingOlder, setLoadingOlder] = useState(false);
  // Whether the list is scrolled to its top, and whether the last automatic
  // load there came back empty (a failed fetch). The second stops a failure
  // from retrying in a tight loop; leaving the top clears it, so coming back
  // tries again — and the header's button always works.
  const [atTop, setAtTop] = useState(false);
  const [olderStalled, setOlderStalled] = useState(false);
  const hasOlder = useSessionStore((s) =>
    activeSessionId ? Boolean(s.hasMoreMessages[activeSessionId]) : false
  );
  useEffect(() => {
    setLoadingOlder(false);
    setAtTop(false);
    setOlderStalled(false);
  }, [activeSessionId]);
  const loadOlder = useCallback(() => {
    const sid = activeSessionId;
    if (!sid) return;
    setLoadingOlder(true);
    void loadOlderMessages(sid).then((added) => {
      setLoadingOlder(false);
      if (added === 0) setOlderStalled(true);
    });
  }, [activeSessionId]);

  // Page back while the reader is at the top. A *state*, not Virtuoso's
  // `startReached` event: that fires once, at the moment the top is reached,
  // and it used to be ignored until Virtuoso had also reported the bottom —
  // a report that can land after the reader has already scrolled up, so the
  // one event passed with nothing listening and the older messages never
  // came. Here the top is a state, armed once the view has reached the bottom
  // after opening (`stick.settled`; that also clears whatever the mount-time
  // scroll 0 left behind), so an "at the top" after that is always the
  // reader's, and loads.
  const settled = stick.settled;
  useEffect(() => {
    if (settled) setAtTop(false);
  }, [settled]);
  useEffect(() => {
    if (atTop && settled && hasOlder && !loadingOlder && !olderStalled) {
      loadOlder();
    }
  }, [atTop, settled, hasOlder, loadingOlder, olderStalled, loadOlder]);


  // Prefilled chat input on fork open (session-rewind.md §6.1). When the
  // active session carries a non-null fork_prefilled_prompt (the rewound user
  // message text, set in fork_metadata until the first turn), populate the
  // input once. The ref keeps us from clobbering the user's edits, and once
  // they send, the backend clears fork_metadata so it won't re-prefill.
  const prefilledForRef = useRef<string | null>(null);
  useEffect(() => {
    const prompt = activeSession?.fork_prefilled_prompt;
    if (
      activeSessionId &&
      prompt &&
      prefilledForRef.current !== activeSessionId
    ) {
      prefilledForRef.current = activeSessionId;
      setInput(prompt);
    }
  }, [activeSessionId, activeSession?.fork_prefilled_prompt, setInput]);

  const isRunning = activeSession?.status === "running";
  // Whether a message typed right now goes INTO the running turn or queues
  // behind it. A harness capability the server reports per session
  // (inline-steering.md §12) — the button must not promise one and do the
  // other. Attachments always queue, so the label follows that too.
  const canSteer =
    !!activeSession?.can_steer && pendingAttachments.length === 0;

  // The body per message shape. Wrapped by `renderMessage` below, which is
  // where the hover-revealed timestamp is attached — one place, so every shape
  // gets it rather than each branch of MessageBubble growing its own.
  const renderMessageBody = useCallback(
    (_index: number, msg: Message) => {
      if (msg.type === "tool_approval_request") {
        return (
          <ToolApproval
            message={msg}
            onApprove={(id) =>
              activeSessionId && approveTool(activeSessionId, id)
            }
            onDeny={(id) => activeSessionId && denyTool(activeSessionId, id)}
          />
        );
      }
      if (msg.type === "question_request") {
        const pending = pendingQuestions.find(
          (q) => q.question_id === msg.tool_use_id
        );
        if (pending && activeSessionId) {
          return (
            <QuestionPrompt
              question={pending}
              agentName={agentLabel}
              onSubmit={(id, answers) =>
                answerQuestion(activeSessionId, id, answers)
              }
            />
          );
        }
        // Already answered or no live state — render a compact summary so the
        // chat history shows what was asked.
        const questions =
          (msg.tool_input?.questions as PendingQuestion["questions"]) || [];
        return (
          <div className="msg msg-question msg-question-done rounded-lg border-[0.7px] border-dashed border-border bg-muted/30 overflow-hidden opacity-75">
            <div className="question-header flex items-center gap-2 px-3 py-2 text-sm text-muted-foreground">
              <span aria-hidden className="text-xs">?</span>
              <strong>{agentLabel} asked</strong>
            </div>
            <div className="question-body px-3 pb-3 space-y-1">
              {questions.map((q, i) => (
                <div className="question-item" key={i}>
                  <div className="question-text text-sm text-foreground leading-relaxed">
                    {q.question}
                  </div>
                </div>
              ))}
            </div>
          </div>
        );
      }
      return (
        <MessageBubble
          message={msg}
          sessionId={activeSessionId ?? ""}
          agentName={activeAgent?.name}
          agentAvatar={activeAgent?.avatar}
          onFork={(seq) => setForkDialog({ seq })}
          onSend={(text) => {
            if (!activeSessionId) return;
            // As if typed and sent: back to the conversation's end, queued
            // behind a running turn the way a typed message is.
            jumpToLatest();
            sendMessage(activeSessionId, text);
          }}
        />
      );
    },
    [
      activeSessionId,
      approveTool,
      denyTool,
      answerQuestion,
      pendingQuestions,
      activeAgent?.name,
      activeAgent?.avatar,
      agentLabel,
      sendMessage,
      jumpToLatest,
    ]
  );

  // The messages in the same minute as the one before them: their time is
  // the run's, and a phone shows it once.
  const repeatedMinute = useMemo(() => {
    const out = new Set<ChatItem>();
    let last: string | null = null;
    for (const m of shown) {
      const minute = minuteOf(isSteps(m) ? m.messages[0].created_at : m.created_at);
      if (minute && minute === last) out.add(m);
      if (minute) last = minute;
    }
    return out;
  }, [shown]);

  const lastItem = shown[shown.length - 1];
  const renderMessage = useCallback(
    (index: number, item: ChatItem) => {
      if (isSteps(item)) {
        const ids = stepIds(item);
        return (
          <div className="msg-row group/msg relative">
            <ErrorBoundary label={`steps ${index}`} resetKey={item} fallback={() => <MessageCrashed />}>
              <StepsRow
                item={item}
                open={ids.some((id) => openSteps.has(id))}
                working={isRunning && item === lastItem}
                onToggle={() => toggleSteps(ids)}
                renderStep={(m, i) => renderMessageBody(i, m)}
              />
            </ErrorBoundary>
            <MessageTime iso={item.messages[0].created_at} repeat={repeatedMinute.has(item)} />
          </div>
        );
      }
      const msg = item;
      const body = renderMessageBody(index, msg);
      if (body === null) return body;
      return (
        <div className="msg-row group/msg relative">
          <ErrorBoundary label={`message ${index}`} resetKey={msg} fallback={() => <MessageCrashed />}>
            {body}
          </ErrorBoundary>
          <MessageTime iso={msg.created_at} repeat={repeatedMinute.has(msg)} />
        </div>
      );
    },
    [renderMessageBody, repeatedMinute, openSteps, toggleSteps, isRunning, lastItem]
  );

  // ---- attachments: upload, paste, drop, picker, chips ------------------

  const uploadOne = useCallback(
    async (sessionId: string, file: File): Promise<AttachmentMetadata> => {
      const token = useSessionStore.getState().token;
      const form = new FormData();
      form.append("file", file, file.name);
      const res = await fetch(
        `${window.location.origin}/api/sessions/${encodeURIComponent(
          sessionId
        )}/attachments`,
        {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
          body: form,
        }
      );
      if (!res.ok) {
        const text = await res.text();
        throw new Error(text || `upload failed (${res.status})`);
      }
      return (await res.json()) as AttachmentMetadata;
    },
    []
  );

  const addFiles = useCallback(
    (files: File[]) => {
      if (!activeSessionId || files.length === 0) return;
      // Cap total at server's MAX_ATTACHMENTS_PER_MESSAGE; truncate the
      // overflow rather than rejecting so the user gets *some* attached.
      const room = MAX_ATTACHMENTS_PER_MESSAGE - pendingAttachments.length;
      if (room <= 0) return;
      const accepted = files.slice(0, room).filter((f) => {
        if (f.size > MAX_FILE_BYTES) {
          console.warn(`Attachment ${f.name} exceeds 25MB cap, skipping`);
          return false;
        }
        return true;
      });
      const newPending: PendingAttachment[] = accepted.map((file) => ({
        uid: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        file,
        status: "uploading",
      }));
      setPendingAttachments((prev) => [...prev, ...newPending]);
      // Kick off uploads in parallel; each one mutates its own slot.
      for (const p of newPending) {
        uploadOne(activeSessionId, p.file)
          .then((meta) => {
            setPendingAttachments((prev) =>
              prev.map((x) =>
                x.uid === p.uid ? { ...x, status: "ready", meta } : x
              )
            );
          })
          .catch((err: Error) => {
            setPendingAttachments((prev) =>
              prev.map((x) =>
                x.uid === p.uid
                  ? { ...x, status: "error", error: err.message }
                  : x
              )
            );
          });
      }
    },
    [activeSessionId, pendingAttachments.length, uploadOne]
  );

  const removeAttachment = useCallback((uid: string) => {
    setPendingAttachments((prev) => prev.filter((x) => x.uid !== uid));
  }, []);

  const handlePaste = useCallback(
    (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
      // Don't preventDefault on text pastes — only intercept when files
      // are present (clipboard images, copied files).
      const files = Array.from(e.clipboardData?.files ?? []);
      if (files.length === 0) return;
      e.preventDefault();
      addFiles(files);
    },
    [addFiles]
  );

  const handleDrop = useCallback(
    (e: React.DragEvent) => {
      e.preventDefault();
      dragCounter.current = 0;
      setIsDragOver(false);
      const files = Array.from(e.dataTransfer?.files ?? []);
      if (files.length > 0) addFiles(files);
    },
    [addFiles]
  );

  const handleDragEnter = useCallback((e: React.DragEvent) => {
    // Only react to drags that actually carry files, otherwise we'd
    // flash the overlay when the user is just rearranging text.
    if (!e.dataTransfer?.types?.includes("Files")) return;
    e.preventDefault();
    dragCounter.current += 1;
    setIsDragOver(true);
  }, []);

  const handleDragLeave = useCallback((e: React.DragEvent) => {
    if (!e.dataTransfer?.types?.includes("Files")) return;
    e.preventDefault();
    dragCounter.current -= 1;
    if (dragCounter.current <= 0) {
      dragCounter.current = 0;
      setIsDragOver(false);
    }
  }, []);

  const handleDragOver = useCallback((e: React.DragEvent) => {
    if (!e.dataTransfer?.types?.includes("Files")) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
  }, []);

  const hasUploadInFlight = pendingAttachments.some(
    (a) => a.status === "uploading"
  );
  const readyAttachments = pendingAttachments
    .filter((a) => a.status === "ready" && a.meta)
    .map((a) => a.meta!);
  const readyAttachmentIds = readyAttachments.map((a) => a.id);

  // While a turn runs: the text the model is producing right now, or the
  // loading dots when it hasn't produced any yet (it's thinking, or running a
  // tool). Rendered through MessageBubble so a partial answer looks exactly
  // like the finished one and doesn't jump when it's replaced — it carries no
  // `seq`, so the fork affordance stays off it.
  // What the top of a windowed transcript says. Silent when the whole thing is
  // loaded, so an ordinary short conversation looks exactly as it did.
  const headerRef = stick.headerRef;
  const olderHeader = useCallback(() => {
    // Always rendered, so the anchor can watch it (it sits above the list).
    if (!hasOlder) return <div ref={headerRef} />;
    return (
      <div ref={headerRef} className="chat-older-notice px-4 py-3 text-center text-xs text-muted-foreground">
        {loadingOlder ? (
          <span className="chat-older-loading">Loading earlier messages…</span>
        ) : (
          <button
            type="button"
            className="btn-load-older rounded-md px-2 py-1 hover:bg-accent hover:text-foreground"
            onClick={loadOlder}
          >
            Load earlier messages
          </button>
        )}
      </div>
    );
  }, [hasOlder, loadingOlder, loadOlder, headerRef]);

  // Virtuoso's item list, as Virtuoso renders it, with the anchor watching its
  // height too (`useStickToBottom` — `listRef`). Its identity changes only
  // with `listRef`, which is stable, so the list is never remounted.
  const listRef = stick.listRef;
  const observedList = useMemo(() => {
    function ObservedList({ ref, context, ...props }: ListProps & { context?: unknown }) {
      void context; // Virtuoso's, for its own components; not a DOM attribute
      const attach = useCallback(
        (el: HTMLDivElement | null) => {
          if (typeof ref === "function") ref(el);
          else if (ref) ref.current = el;
          listRef(el);
        },
        [ref]
      );
      return <div {...props} ref={attach} />;
    }
    return ObservedList;
  }, [listRef]);

  // Edit on a message that wasn't sent: back into the box, ahead of whatever
  // is being typed there now, with its files.
  const editUnsent = useCallback(
    (clientId: string) => {
      const entry = takeBack(clientId);
      if (!entry) return;
      const now = textareaRef.current?.value ?? "";
      setInput(now.trim() ? `${entry.content}\n\n${now}` : entry.content);
      if (entry.attachments?.length) {
        setPendingAttachments((prev) => [
          ...prev,
          ...entry.attachments!.map((meta) => ({
            uid: `${clientId}-${meta.id}`,
            file: new File([], meta.filename, { type: meta.mime_type }),
            status: "ready" as const,
            meta,
          })),
        ]);
      }
      requestAnimationFrame(() => textareaRef.current?.focus());
    },
    [setInput]
  );

  const footerRef = stick.footerRef;
  const stuck = stick.stuck;
  const footer = useCallback(() => {
    // Always rendered, so the anchor can watch it: what was just sent and
    // streamed text grow here, outside the list's own height.
    const unsent = outboxEntries.map((entry) => (
      <OutboxBubble
        key={entry.clientId}
        entry={entry}
        sessionId={activeSessionId ?? ""}
        onRetry={retryOutbox}
        onEdit={editUnsent}
      />
    ));
    let running: React.ReactNode = null;
    if (isRunning && streamingText) {
      running = (
        <div className="msg-streaming" data-testid="streaming-text">
          <MessageBubble
            message={{ role: "assistant", type: "text", content: streamingText }}
            sessionId={activeSessionId ?? ""}
            agentName={activeAgent?.name}
            agentAvatar={activeAgent?.avatar}
            plain
          />
        </div>
      );
    } else if (isRunning) {
      running = (
        <div className="msg msg-loading flex items-center gap-1.5 px-3 py-2">
          <span className="loading-dot inline-block size-2 rounded-full bg-muted-foreground/60 animate-pulse [animation-delay:-0.32s]" />
          <span className="loading-dot inline-block size-2 rounded-full bg-muted-foreground/60 animate-pulse [animation-delay:-0.16s]" />
          <span className="loading-dot inline-block size-2 rounded-full bg-muted-foreground/60 animate-pulse" />
        </div>
      );
    }
    return (
      /* Room for the "Latest" pill while it shows, so at the bottom it sits
         under the last line, not on it (interaction-review.md §3). */
      <div ref={footerRef} className={stuck ? undefined : "pb-14"}>
        {running}
        {unsent}
      </div>
    );
  }, [
    stuck,
    isRunning,
    streamingText,
    activeSessionId,
    activeAgent?.name,
    activeAgent?.avatar,
    footerRef,
    outboxEntries,
    editUnsent,
  ]);

  // Slash-command autocomplete state, derived from the current input.
  const slashCommands = useMemo(() => filterSlashCommands(input), [input]);
  // What ArrowUp walks back through. A user-role message the user never typed —
  // a bg-task result, a delegation reply, a scheduled fire — is machine text
  // wearing a user's hat, and recalling it into the box would be nonsense.
  const sentHistory = useMemo(
    () => historyFromMessages(messages, isAutoInjectedPrompt),
    [messages]
  );
  const showSlashMenu = slashCommands.length > 0 && !slashDismissed;

  const handleInputChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    setInput(e.target.value);
    // Editing ends the walk: the next ArrowUp starts from the newest again.
    setHistory(HISTORY_IDLE);
    // Any edit re-arms the menu and resets the highlight to the top match.
    setSlashIndex(0);
    setSlashDismissed(false);
  };

  // Complete a slash command into the composer: name + trailing space so the
  // caret lands in the args position and the menu hides (whitespace ends the
  // command-typing state). For no-arg commands the trailing space is trimmed
  // away by handleSend's matching.
  const completeSlash = (cmd: SlashCommand) => {
    setInput(`${cmd.name} `);
    setSlashIndex(0);
    setSlashDismissed(false);
    // Keep editing in the textarea with the caret at the end.
    setCaretToEnd((n) => n + 1);
  };

  /** `text` is what to send instead of the box: a command picked from the
   *  menu that runs at once. */
  const handleSend = async (text?: string) => {
    if (!activeSessionId) return;
    const trimmed = (text ?? input).trim();
    // Allow attachment-only turns — if the user attached files and
    // didn't type anything, we still want to send.
    if (!trimmed && readyAttachmentIds.length === 0) return;
    // Block while uploads are still in flight so we don't drop attachments
    // the user just added but the server hasn't finished receiving.
    if (hasUploadInFlight) return;

    // /reset — start this conversation over. The server stops whatever the
    // session is doing (a turn, its CLI process, open questions), puts it in
    // Archived with its history, and answers with a fresh session of the same
    // name / working_dir / credential_id, which takes its place here. It is
    // also how a stuck session is recovered: there is no separate force-reset.
    if (trimmed.toLowerCase() === "/reset") {
      setInput("");
      try {
        const token = useSessionStore.getState().token;
        const res = await fetch(
          `${window.location.origin}/api/sessions/${activeSessionId}/archive`,
          {
            method: "POST",
            headers: { Authorization: `Bearer ${token}` },
          }
        );
        if (!res.ok) return;
        const fresh = await res.json();
        // The `session_archived` WS broadcast also updates the
        // sessions list for any other clients — and may have already
        // landed in this tab before the HTTP response. Dedupe by id
        // on both removal AND insertion so the two paths converge to
        // the same list regardless of arrival order.
        const store = useSessionStore.getState();
        // The archived session is going away — drop any deferred /fork for it.
        store.clearPendingFork(activeSessionId);
        clearForkBackoff(activeSessionId);
        const next = store.sessions.filter(
          (s) => s.id !== activeSessionId && s.id !== fresh.id
        );
        next.push(fresh);
        store.setSessions(next);
        store.setActiveSessionId(fresh.id);
        store.setMessages(fresh.id, []);
        store.setPendingQueue(fresh.id, []);
        store.setPendingQuestions(fresh.id, []);
      } catch {
        // best-effort — failure leaves the user in the original session
      }
      return;
    }

    // /model — which model runs THIS session (per-session override; the
    // agent's own model is untouched). Bare opens the picker; with a name it
    // applies straight away, because typing the name is faster than a dialog
    // once you know what you want. Any name is accepted: the CLIs take names
    // this build cannot know (see RuntimeProfile.models).
    const lowerModel = trimmed.toLowerCase();
    if (lowerModel === "/model" || lowerModel.startsWith("/model ")) {
      setInput("");
      setHistory(HISTORY_IDLE);
      const wanted = trimmed.slice("/model".length).trim();
      if (!wanted) {
        setModelPickerOpen(true);
        return;
      }
      const store = useSessionStore.getState();
      const notice = (content: string, isError = false) =>
        store.addMessage(activeSessionId, {
          role: "system",
          type: "notice",
          content,
          is_error: isError,
        });
      try {
        const res = await fetch(
          `${window.location.origin}/api/sessions/${activeSessionId}`,
          {
            method: "PATCH",
            headers: {
              "Content-Type": "application/json",
              Authorization: `Bearer ${store.token}`,
            },
            // "default" / "agent" clears the override rather than storing a
            // model literally called "default".
            body: JSON.stringify({
              model: ["default", "agent"].includes(wanted.toLowerCase())
                ? null
                : wanted,
            }),
          }
        );
        if (!res.ok) {
          notice(`Could not change the model (HTTP ${res.status}).`, true);
          return;
        }
        const updated = await res.json();
        store.setSessions(
          store.sessions.map((x) =>
            x.id === updated.id ? { ...x, ...updated } : x
          )
        );
        notice(
          updated.model
            ? `Model for this session: ${updated.model} — from the next turn.`
            : "Model for this session: the agent's default — from the next turn."
        );
      } catch {
        notice("Could not change the model — the server was unreachable.", true);
      }
      return;
    }

    // /rewind — open the rewind picker (session-rewind.md §6.2). Message
    // selection + confirmation happen in the dialog. (The underlying mechanism
    // is still a "fork"/branch internally; only the command name is /rewind.)
    if (trimmed.toLowerCase() === "/rewind") {
      setInput("");
      setForkDialog({});
      return;
    }

    // /fork [name] — duplicate the whole session onto an INDEPENDENT full copy
    // of its working dir (session-fork.md). A consistent copy + resume
    // transcript needs a SETTLED session, so we can't fork mid-turn. Rather
    // than refuse, we ALWAYS record the intent and let the single watcher fire
    // it: immediately if idle, or once the session goes idle + its queue drains
    // if busy. Recording the intent (never POSTing directly here) is what makes
    // a 409 race recoverable — the watcher owns retry. Optional trailing name
    // overrides the default "<parent> (fork)".
    const lowerFork = trimmed.toLowerCase();
    if (lowerFork === "/fork" || lowerFork.startsWith("/fork ")) {
      setInput("");
      const store = useSessionStore.getState();
      const sid = activeSessionId;
      const label = trimmed.slice("/fork".length).trim() || undefined;
      const busy = isSessionBusy(
        activeSession?.status,
        pendingQueueMap[sid]?.length ?? 0,
        pendingQuestionsMap[sid]?.length ?? 0
      );
      store.setPendingFork(sid, label ?? null);
      store.addMessage(sid, {
        role: "system",
        type: "notice",
        content: busy
          ? "⑂ Fork queued — it'll run when this session goes idle."
          : "⑂ Forking — copying the working directory…",
      });
      return;
    }

    // /schedule command — natural-language scheduling. Bare `/schedule` opens
    // the overview; otherwise the whole line goes to the backend, which parses
    // it (explicit "30m …" instantly, else a one-shot AI parse using this
    // agent's Claude) into a recurrence + prompt and creates the schedule.
    // The browser timezone is sent so "9am" means the user's local 9am.
    // Confirmation / errors render as a local notice bubble.
    const lower = trimmed.toLowerCase();
    if (lower === "/schedule" || lower.startsWith("/schedule ")) {
      setInput("");
      const store = useSessionStore.getState();
      const sid = activeSessionId;
      const addNotice = (content: string, isError = false) =>
        store.addMessage(sid, { role: "system", type: "notice", content, is_error: isError });

      const args = trimmed.slice("/schedule".length).trim();
      if (!args) {
        onOpenSchedules();
        return;
      }
      // Echo the command and post a loading notice — the natural-language
      // parse is a one-shot model call and can take a second or two.
      store.addMessage(sid, { role: "user", type: "text", content: trimmed });
      addNotice(`📅 Scheduling “${args}”…`);

      const agentId = activeSession?.agent_id;
      if (!agentId) {
        addNotice("Couldn't schedule: this session has no owning agent.", true);
        return;
      }
      try {
        const created = await scheduleFromText(store.token, agentId, args, sid);
        store.setSchedules([...store.schedules, created]);
        addNotice(
          `📅 Scheduled "${created.name}" — ${created.recurrence_label}. Manage in Schedules.`
        );
      } catch (e) {
        addNotice((e as Error).message, true);
      }
      return;
    }

    // /remember command — persist a note to the agent's long-term memory.
    // Harness-agnostic: we send a memory-writing instruction as a normal
    // turn, and the session's agent (Claude or Codex) writes it using its
    // own file tools against the per-agent memory dir both harnesses share.
    if (lower === "/remember" || lower.startsWith("/remember ")) {
      const note = trimmed.slice("/remember".length).trim();
      if (!note) {
        useSessionStore.getState().addMessage(activeSessionId, {
          role: "system",
          type: "notice",
          content: "Usage: /remember <something to save to memory>",
          is_error: true,
        });
        setInput("");
        return;
      }
      sendMessage(activeSessionId, buildRememberPrompt(note));
      setInput("");
      return;
    }

    if (lower === "/showme" || lower.startsWith("/showme ")) {
      const text = trimmed.slice("/showme".length).trim();
      if (!text) {
        useSessionStore.getState().addMessage(activeSessionId, {
          role: "system",
          type: "notice",
          content: "Usage: /showme <file reference>",
          is_error: true,
        });
        setInput("");
        return;
      }

      // Immediate UX feedback: clear the composer, echo the command into
      // the transcript (so it doesn't look like Enter was missed), and
      // post a loading notice (the resolver call can take a second or two
      // when the model has to interpret a fuzzy reference).
      setInput("");
      const store = useSessionStore.getState();
      store.addMessage(activeSessionId, {
        role: "user",
        type: "text",
        content: trimmed,
      });
      store.addMessage(activeSessionId, {
        role: "system",
        type: "notice",
        content: `Looking for “${text}”…`,
      });

      try {
        const res = await fetch(
          `${window.location.origin}/api/sessions/${activeSessionId}/showme/resolve`,
          {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              Authorization: `Bearer ${store.token}`,
            },
            body: JSON.stringify({ text }),
          }
        );
        if (!res.ok) {
          let detail = `Couldn't resolve file reference (HTTP ${res.status}).`;
          try {
            const body = await res.json();
            if (typeof body?.detail === "string") detail = body.detail;
          } catch {
            // keep the generic message
          }
          useSessionStore.getState().addMessage(activeSessionId, {
            role: "system",
            type: "notice",
            content: detail,
            is_error: true,
          });
          return;
        }
        const data = await res.json();
        if (typeof data?.path === "string" && data.path) {
          useSessionStore.getState().openViewer(activeSessionId, data.path);
        } else {
          useSessionStore.getState().addMessage(activeSessionId, {
            role: "system",
            type: "notice",
            content:
              typeof data?.message === "string" && data.message
                ? data.message
                : "Couldn't resolve that file reference.",
            is_error: true,
          });
        }
      } catch {
        useSessionStore.getState().addMessage(activeSessionId, {
          role: "system",
          type: "notice",
          content: "Couldn't resolve file reference — network error.",
          is_error: true,
        });
      }
      return;
    }

    // Sending is coming back to the conversation's end.
    stick.jumpToLatest();
    sendMessage(
      activeSessionId,
      trimmed,
      readyAttachmentIds.length > 0 ? readyAttachmentIds : undefined,
      readyAttachments.length > 0 ? readyAttachments : undefined
    );
    setInput("");
    setHistory(HISTORY_IDLE);
    // Drop both ready uploads (they're now associated with the message
    // we just sent) and any failed uploads (the user can retry by
    // re-attaching). Leave in-flight uploads alone — addFiles already
    // prevents that case by blocking send while one is pending.
    setPendingAttachments([]);
  };

  /** Put a recalled message in the box with the caret at its end, which is
   *  where a shell leaves it and where you want to keep typing. */
  const applyRecall = (text: string) => {
    setInput(text);
    setCaretToEnd((n) => n + 1);
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    // An IME is mid-composition — Chinese/Japanese/Korean input, where the
    // keystrokes build a candidate the user then commits. During that, Enter
    // *confirms the candidate*; the arrows *move through candidates*; none of
    // it is text navigation or a send. Safari on macOS is the case that bit a
    // user: committing a Chinese word with Enter fired this handler and sent
    // the half-typed message. The composing keydown is flagged either as
    // `isComposing` (the standard) or `keyCode === 229` (older WebKit), so we
    // bow out on both and let the IME own the keys until composition ends.
    if (isImeComposing(e.nativeEvent as KeyboardEvent)) return;
    // When the slash-command menu is open it captures navigation keys:
    // arrows move the highlight, Enter/Tab complete, Esc dismisses (without
    // bubbling to the global Esc-to-interrupt handler).
    if (showSlashMenu) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setSlashIndex((i) => (i + 1) % slashCommands.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setSlashIndex(
          (i) => (i - 1 + slashCommands.length) % slashCommands.length
        );
        return;
      }
      if (e.key === "Enter" || e.key === "Tab") {
        e.preventDefault();
        const cmd = slashCommands[Math.min(slashIndex, slashCommands.length - 1)];
        // Enter on one that opens a picker opens it; Tab always completes,
        // for a command typed with an argument.
        if (cmd && cmd.opensBare && e.key === "Enter") {
          setSlashIndex(0);
          void handleSend(cmd.name);
        } else if (cmd) completeSlash(cmd);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        setSlashDismissed(true);
        return;
      }
    }
    // Shell-style history. Only when the slash menu is closed (it owns the
    // arrows above), without modifiers, and only while the caret is on the
    // first/last line — so a recalled multi-line message is still navigable
    // with the same keys.
    if (
      (e.key === "ArrowUp" || e.key === "ArrowDown") &&
      !e.shiftKey &&
      !e.metaKey &&
      !e.ctrlKey &&
      !e.altKey
    ) {
      const ta = e.currentTarget as HTMLTextAreaElement;
      const caret = ta.selectionStart ?? 0;
      const collapsed = (ta.selectionEnd ?? caret) === caret;
      const dir = e.key === "ArrowUp" ? "up" : "down";
      if (collapsed && caretWantsHistory(ta.value, caret, dir)) {
        const recall =
          dir === "up"
            ? recallPrev(sentHistory, history, ta.value)
            : recallNext(sentHistory, history, ta.value);
        if (recall) {
          e.preventDefault();
          setHistory(recall.state);
          applyRecall(recall.text);
          return;
        }
      }
    }

    if (e.key === "Enter" && !e.shiftKey && !isTouchDevice()) {
      // Touch keyboards have no Shift+Enter worth reaching for, and a return
      // key that sends makes a second paragraph impossible to type. On a
      // phone Enter is a newline and the send button — which is right there
      // under your thumb — sends (mobile.md §3).
      e.preventDefault();
      handleSend();
    }
  };

  // Global Esc handler — interrupt the current turn whether or not the
  // textarea is focused. Skip when typing in another input (e.g. Schedules
  // form) so we don't hijack their native Esc behavior.
  useEffect(() => {
    if (!activeSessionId || !isRunning) return;
    const onEsc = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      const tag = (e.target as HTMLElement | null)?.tagName;
      const inChatInput =
        tag === "TEXTAREA" &&
        (e.target as HTMLElement).closest(".chat-input-bar") !== null;
      const inOtherField =
        (tag === "INPUT" || tag === "TEXTAREA") && !inChatInput;
      if (inOtherField) return;
      e.preventDefault();
      interrupt(activeSessionId);
    };
    window.addEventListener("keydown", onEsc);
    return () => window.removeEventListener("keydown", onEsc);
  }, [activeSessionId, isRunning, interrupt]);

  const renderStatusBadge = (status: string | undefined) => {
    const base = "status-badge font-mono text-[11px]";
    if (status === "running") {
      return (
        <span className={`${base} status-running inline-flex items-center gap-1.5 text-primary`}>
          <span className="inline-block size-1.5 rounded-full bg-primary animate-pulse" />
          running
        </span>
      );
    }
    if (status === "waiting_approval") {
      return (
        <span className={`${base} status-waiting_approval inline-flex items-center gap-1.5 text-warn-foreground`}>
          <span className="inline-block size-1.5 rounded-full bg-warn" />
          waiting
        </span>
      );
    }
    // Idle stays in the DOM as a test hook and a low-key cue.
    return <span className={`${base} status-idle text-gray-700`}>idle</span>;
  };

  // Delegation child sessions get a small banner under the header that
  // names the parent agent + session and offers a "Open parent" link.
  // The parent_session_id field is set by DelegationManager when the
  // child Session row is created (agent-collaboration.md §4.1).
  const parentSession = useMemo(
    () =>
      activeSession?.parent_session_id
        ? sessions.find((s) => s.id === activeSession.parent_session_id) ??
          archivedSessions.find(
            (s) => s.id === activeSession.parent_session_id
          )
        : undefined,
    [activeSession?.parent_session_id, sessions, archivedSessions]
  );
  const parentAgent = useMemo(
    () => agents.find((a) => a.id === parentSession?.agent_id),
    [agents, parentSession?.agent_id]
  );
  const openParent = () => {
    if (!parentSession) return;
    const store = useSessionStore.getState();
    if (parentSession.agent_id)
      store.setActiveAgentId(parentSession.agent_id);
    store.setActiveSessionId(parentSession.id);
  };

  const header = (
    <PageHeader
      className="chat-header"
      onToggleSidebar={onToggleSidebar}
      icon={
        activeSession && activeAgent ? (
          /* The Agent's settings from its conversation, by its avatar — the
             one part of it a phone's header keeps (interaction-review.md §2.11). */
          <button
            type="button"
            className="btn-chat-agent tile tile-plain shrink-0 transition-colors hover:bg-primary-50"
            onClick={() => useSessionStore.getState().openAgentForm(activeAgent.id)}
            aria-label={`${activeAgent.name}'s settings`}
            title={`${activeAgent.name}'s settings`}
          >
            {activeAgent.avatar || "🐙"}
          </button>
        ) : undefined
      }
      crumbs={
        activeSession
          ? [
              activeAgent ? (
                <button
                  type="button"
                  className="crumb-agent truncate underline-offset-2 hover:text-primary hover:underline"
                  onClick={() => useSessionStore.getState().openAgentForm(activeAgent.id)}
                  title={`${activeAgent.name}'s settings`}
                >
                  {activeAgent.name}
                </button>
              ) : (
                "Agent"
              ),
              activeSession.name || "Session",
            ]
          : ["Octopus"]
      }
      meta={activeSession ? renderStatusBadge(activeSession.status) : undefined}
      actions={
        <>
          {activeSession && <CredentialPicker session={activeSession} />}
          <span
            className={`conn-status ${connected ? "on" : "off"} pill ${
              connected ? "pill-success" : "pill-warn"
            }`}
            title={connected ? "Connected" : "Disconnected"}
          >
            <span className={`dot ${connected ? "" : "animate-pulse"}`} />
            {/* The word is the first thing to go on a phone; the dot and its
              * colour say the same thing in 6px (mobile.md §4). */}
            <span className="conn-label">
              {connected ? "Connected" : "Disconnected"}
            </span>
          </span>
        </>
      }
    />
  );

  // Fork sessions get a banner mirroring the delegation one
  // (session-rewind.md §6.4): "Forked from <parent> at message N".
  // The parent may be deleted (dangling ref) → "(deleted session)".
  const forkParentSession = useMemo(
    () =>
      activeSession?.forked_from_session_id
        ? sessions.find((s) => s.id === activeSession.forked_from_session_id) ??
          archivedSessions.find(
            (s) => s.id === activeSession.forked_from_session_id
          )
        : undefined,
    [activeSession?.forked_from_session_id, sessions, archivedSessions]
  );
  const openForkParent = () => {
    if (!forkParentSession) return;
    const store = useSessionStore.getState();
    if (forkParentSession.agent_id)
      store.setActiveAgentId(forkParentSession.agent_id);
    store.setActiveSessionId(forkParentSession.id);
  };

  // A fork was just created: add it to the store, switch to it (the prefilled
  // input effect populates the composer from fork_prefilled_prompt), and load
  // its copied history. (session-rewind.md §6.1)
  const handleForked = async (fork: SessionInfo) => {
    const store = useSessionStore.getState();
    // A fork is a rewind: it replaces its parent, which the backend archives.
    // Drop the parent from the live list here too so the swap is correct on
    // this tab regardless of when the `session_archived` broadcast lands.
    const parentId = fork.forked_from_session_id ?? null;
    const parent = parentId
      ? store.sessions.find((s) => s.id === parentId)
      : undefined;
    const next = store.sessions.filter(
      (s) => s.id !== fork.id && s.id !== parentId
    );
    next.push(fork);
    store.setSessions(next);
    // Keep the (now-archived) parent in archivedSessions so the fork banner can
    // still resolve its name and the "open parent" button works — otherwise it
    // renders "(deleted session)".
    if (parent) {
      const rest = store.archivedSessions.filter((s) => s.id !== parent.id);
      store.setArchivedSessions([{ ...parent, archived: true }, ...rest]);
    }
    if (fork.agent_id) store.setActiveAgentId(fork.agent_id);
    store.setActiveSessionId(fork.id);
    try {
      const res = await fetch(`${window.location.origin}/api/sessions/${fork.id}`, {
        headers: { Authorization: `Bearer ${store.token}` },
      });
      if (res.ok) {
        const data = await res.json();
        store.setMessages(fork.id, data.messages || []);
        store.setPendingQueue(fork.id, []);
        store.setPendingQuestions(fork.id, []);
        if (typeof data.next_message_seq === "number")
          store.setLastAppliedSeq(fork.id, data.next_message_seq - 1);
      }
    } catch {
      /* ignore — the session is selected regardless */
    }
  };

  // A /fork duplicate was just created (session-fork.md): unlike a rewind,
  // the parent is UNTOUCHED, so we only add the new session to the list. When
  // `switchTo` (the foreground case — the user just typed /fork here), we also
  // make it active and load its carried-over history; when false (a deferred
  // fork firing while the user is reading elsewhere) we add it quietly and post
  // a notice on the parent instead of yanking the view away.
  const handleDuplicated = async (
    fork: SessionInfo,
    { switchTo }: { switchTo: boolean } = { switchTo: true }
  ) => {
    const store = useSessionStore.getState();
    const next = store.sessions.filter((s) => s.id !== fork.id);
    next.push(fork);
    store.setSessions(next);
    if (!switchTo) {
      const parentId = fork.forked_from_session_id;
      if (parentId)
        store.addMessage(parentId, {
          role: "system",
          type: "notice",
          content: `⑂ Fork ready — “${fork.name}”. Open it from the sidebar.`,
        });
      return;
    }
    if (fork.agent_id) store.setActiveAgentId(fork.agent_id);
    store.setActiveSessionId(fork.id);
    try {
      const res = await fetch(`${window.location.origin}/api/sessions/${fork.id}`, {
        headers: { Authorization: `Bearer ${store.token}` },
      });
      if (res.ok) {
        const data = await res.json();
        store.setMessages(fork.id, data.messages || []);
        store.setPendingQueue(fork.id, []);
        store.setPendingQuestions(fork.id, []);
        if (typeof data.next_message_seq === "number")
          store.setLastAppliedSeq(fork.id, data.next_message_seq - 1);
      }
    } catch {
      /* ignore — the session is selected regardless */
    }
  };

  // POST the duplicate for `sid` and open it. Returns "ok" | "retry" | "fail".
  // "retry" means the backend's idle-guard rejected us (a turn / delegation
  // slipped in between our check and the POST) — the caller keeps the pending
  // fork and schedules a retry. `switchTo` is false for the deferred path
  // (don't steal focus). Sole caller is the watcher.
  const runFork = async (
    sid: string,
    label: string | undefined,
    { switchTo }: { switchTo: boolean }
  ): Promise<"ok" | "retry" | "fail"> => {
    const store = useSessionStore.getState();
    const addNotice = (content: string, isError = false) =>
      store.addMessage(sid, { role: "system", type: "notice", content, is_error: isError });
    try {
      const res = await fetch(
        `${window.location.origin}/api/sessions/${sid}/duplicate`,
        {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${store.token}`,
          },
          body: JSON.stringify({ label }),
        }
      );
      if (!res.ok) {
        let reason = "";
        let detail = `Couldn't fork (HTTP ${res.status}).`;
        try {
          const body = await res.json();
          const d = body?.detail;
          if (typeof d === "string") detail = d;
          else if (d && typeof d === "object") {
            reason = d.reason ?? "";
            if (typeof d.message === "string") detail = d.message;
          }
        } catch {
          /* keep the generic message */
        }
        if (res.status === 409 && reason === "fork_blocked_parent_turn_active")
          return "retry";
        store.clearPendingFork(sid);
        addNotice(detail, true);
        return "fail";
      }
      const fork = await res.json();
      store.clearPendingFork(sid);
      await handleDuplicated(fork, { switchTo });
      return "ok";
    } catch {
      // Network error — don't strand a deferred fork forever; surface it.
      store.clearPendingFork(sid);
      addNotice("Couldn't fork — network error.", true);
      return "fail";
    }
  };

  // Deferred-fork watcher (session-fork.md): the SOLE executor of every
  // /fork — the command handler only records the intent in `pendingForks`, and
  // this fires it the moment its session is idle AND its queue / question
  // prompts drain. Re-runs whenever a session's status / queue changes, or a
  // backoff tick elapses. `forksInFlight` prevents double-firing across renders
  // and effect re-runs while the POST is in flight. A "retry" (the backend
  // idle-guard rejected a race the frontend couldn't see) schedules a bounded
  // backoff re-attempt; after MAX_FORK_RETRIES we give up with a notice rather
  // than spin or strand the intent forever.
  useEffect(() => {
    const MAX_FORK_RETRIES = 6;
    for (const sid of Object.keys(pendingForksMap)) {
      if (forksInFlight.current.has(sid)) continue;
      // Honor an in-progress backoff: while a retry timer is pending, an
      // unrelated re-render must NOT jump the cooldown and POST early (Vera
      // review). The timer's own callback re-runs this effect when it elapses.
      if (forkRetryTimers.current.has(sid)) continue;
      const sess = sessions.find((s) => s.id === sid);
      if (!sess) {
        // The parent vanished (archived/deleted) before the fork could run.
        useSessionStore.getState().clearPendingFork(sid);
        clearForkBackoff(sid);
        continue;
      }
      const busy = isSessionBusy(
        sess.status,
        pendingQueueMap[sid]?.length ?? 0,
        pendingQuestionsMap[sid]?.length ?? 0
      );
      if (busy) continue;
      forksInFlight.current.add(sid);
      const label = pendingForksMap[sid].label ?? undefined;
      const switchTo = useSessionStore.getState().activeSessionId === sid;
      void runFork(sid, label, { switchTo })
        .then((result) => {
          if (result === "retry") {
            // The intent may have been cleared (e.g. by /reset) while
            // this in-flight POST was resolving — don't schedule a retry for a
            // fork nobody's waiting on (Vera review nit).
            if (!useSessionStore.getState().pendingForks[sid]) {
              clearForkBackoff(sid);
              return;
            }
            const n = (forkAttempts.current.get(sid) ?? 0) + 1;
            if (n > MAX_FORK_RETRIES) {
              clearForkBackoff(sid);
              useSessionStore.getState().clearPendingFork(sid);
              useSessionStore.getState().addMessage(sid, {
                role: "system",
                type: "notice",
                content:
                  "Couldn't fork — the session stayed busy. Try /fork again.",
                is_error: true,
              });
              return;
            }
            forkAttempts.current.set(sid, n);
            const delay = Math.min(8000, 400 * 2 ** n);
            const t = setTimeout(() => {
              // Only retire the timer if it's still the one we scheduled (a
              // later resolution may have replaced/cleared it).
              if (forkRetryTimers.current.get(sid) === t)
                forkRetryTimers.current.delete(sid);
              setForkRetryTick((v) => v + 1); // re-run this effect
            }, delay);
            forkRetryTimers.current.set(sid, t);
          } else {
            clearForkBackoff(sid); // ok / hard-fail → reset backoff
          }
        })
        .finally(() => forksInFlight.current.delete(sid));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pendingForksMap, sessions, pendingQueueMap, pendingQuestionsMap, forkRetryTick]);

  // Clear any outstanding fork-retry timers on unmount.
  useEffect(() => {
    const timers = forkRetryTimers.current;
    return () => timers.forEach((t) => clearTimeout(t));
  }, []);

  const forkBanner =
    activeSession?.forked_from_session_id != null ? (
      <div
        className="chat-fork-banner flex items-center gap-2 px-4 py-1.5 shrink-0 border-b border-border bg-primary/5 text-xs text-muted-foreground"
        data-testid="fork-banner"
      >
        <span className="text-primary" aria-hidden>
          ⑂
        </span>
        <span>
          Forked from{" "}
          <span className="font-medium text-foreground">
            {forkParentSession?.name ?? "(deleted session)"}
          </span>
          {activeSession.fork_is_full_copy ? (
            <>{" "}— full copy of the working dir</>
          ) : (
            <>
              {" "}at message{" "}
              <strong>{(activeSession.fork_after_seq ?? -1) + 1}</strong>
            </>
          )}
        </span>
        {forkParentSession && (
          <button
            type="button"
            onClick={openForkParent}
            className="btn-open-fork-parent ml-auto text-primary hover:underline"
          >
            back to parent →
          </button>
        )}
      </div>
    ) : null;

  const delegationBanner =
    activeSession?.parent_session_id ? (
      <div
        className="chat-delegation-banner flex items-center gap-2 px-4 py-1.5 shrink-0 border-b border-border bg-primary/5 text-xs text-muted-foreground"
        data-testid="delegation-banner"
      >
        <span className="text-primary">↑</span>
        <span>
          Delegated from{" "}
          <span className="font-medium text-foreground">
            {parentAgent?.name || "another agent"}
          </span>
          {parentSession && (
            <>
              {" "}(session{" "}
              <code className="font-mono text-[10px]">
                {parentSession.id.slice(0, 8)}
              </code>
              )
            </>
          )}
        </span>
        {parentSession && (
          <button
            type="button"
            onClick={openParent}
            className="btn-open-parent ml-auto text-primary hover:underline"
          >
            Open parent →
          </button>
        )}
      </div>
    ) : null;

  if (!activeSessionId) {
    return (
      <div className="chat-view flex-1 flex flex-col min-h-0">
        {header}
        {delegationBanner}
        <div className="chat-empty flex flex-1 flex-col items-center justify-center gap-2 px-8 text-center text-gray-700">
          {/* The one place the mark gets room to be itself — nothing else is
            * competing for attention on an empty canvas. */}
          <OctopusLogo size={44} className="mb-3" />
          {/* Centred *and* bounded: as a flex item this line sizes to its own
            * content, so on a phone it grew wider than the screen and lost a
            * word off each edge (mobile.md §7). */}
          <p className="max-w-[26rem] text-[13.5px] leading-relaxed">
            Pick a session from the sidebar, or start a new one.
          </p>
          {/* Says what it does and does it, rather than pointing at a control
            * that may be folded, hover-only, or behind the drawer
            * (interaction-review.md §1.6). */}
          {homeAgent && (
            <button
              type="button"
              className="btn-empty-new mt-2 inline-flex min-h-10 items-center gap-1.5 rounded-lg bg-primary px-4 text-[13px] font-medium text-white transition-colors hover:bg-primary/90"
              onClick={() => useSessionStore.getState().requestNewSession(homeAgent.id)}
            >
              New session with {homeAgent.name}
            </button>
          )}
          {/* On a phone the sidebar is behind the menu, so the empty state
            * offers the way in rather than pointing at something off-screen. */}
          <button
            type="button"
            className="btn-empty-browse mt-2 inline-flex items-center gap-1.5 rounded-lg border-[0.7px] border-gray-400 bg-card px-3 py-2 text-[13px] font-medium text-gray-900 transition-colors active:bg-gray-100 md:hidden"
            onClick={onToggleSidebar}
          >
            <IconMenu2 size={15} />
            Browse sessions
          </button>
        </div>
      </div>
    );
  }

  return (
    <div
      className="chat-view flex-1 flex flex-col min-h-0 relative"
      onDragEnter={isArchived ? undefined : handleDragEnter}
      onDragLeave={isArchived ? undefined : handleDragLeave}
      onDragOver={isArchived ? undefined : handleDragOver}
      onDrop={isArchived ? undefined : handleDrop}
    >
      {header}
      {activeSession && <EngineBanner session={activeSession} agent={activeAgent} />}
      {forkBanner}
      {delegationBanner}

      {activeSession && (
        <ModelPickerDialog
          session={activeSession}
          open={modelPickerOpen}
          onOpenChange={setModelPickerOpen}
          onApplied={(model) =>
            activeSessionId &&
            useSessionStore.getState().addMessage(activeSessionId, {
              role: "system",
              type: "notice",
              content: model
                ? `Model for this session: ${model} — from the next turn.`
                : "Model for this session: the agent's default — from the next turn.",
            })
          }
        />
      )}

      {forkDialog && activeSession && (
        <ForkDialog
          sessionId={activeSession.id}
          parentName={activeSession.name || "Session"}
          initialSeq={forkDialog.seq}
          onClose={() => setForkDialog(null)}
          onForked={handleForked}
        />
      )}

      {isDragOver && !isArchived && (
        <div className="chat-drop-overlay absolute inset-0 z-20 flex items-center justify-center bg-primary/10 border-2 border-dashed border-primary/60 pointer-events-none">
          <div className="rounded-lg bg-background/90 px-6 py-4 text-center shadow-lg">
            <IconPaperclip
              size={24}
              className="mx-auto mb-1 text-primary"
              aria-hidden
            />
            <div className="text-sm font-medium text-foreground">
              Drop files to attach
            </div>
            <div className="text-xs text-muted-foreground mt-0.5">
              Up to {MAX_ATTACHMENTS_PER_MESSAGE} files, 25 MB each
            </div>
          </div>
        </div>
      )}

      <div
        className="chat-scroll-area relative flex min-h-0 flex-1 flex-col"
        data-stuck={stick.stuck ? "true" : "false"}
      >
        <Virtuoso
          ref={virtuosoRef}
          className="chat-messages flex-1 min-h-0"
          data={shown}
          itemContent={renderMessage}
          initialTopMostItemIndex={shown.length ? shown.length - 1 : 0}
          firstItemIndex={firstItemIndex}
          // Estimate for messages not yet measured. Without it Virtuoso sizes
          // every unmeasured message from the first one it renders, and a
          // first message with an attachment skews the whole list
          // (chat-scroll.md §3.4).
          defaultItemHeight={DEFAULT_MESSAGE_HEIGHT}
          // Paging back is armed only once the view has reached the bottom
          // after opening (`stick.settled`): until then the list is briefly at
          // scroll 0, where Virtuoso reports the top as reached, and loading a
          // page there would hold the view at the top.
          atTopStateChange={(top) => {
            setAtTop(top);
            if (!top) setOlderStalled(false);
          }}
          // Following the bottom is the anchor's job, not Virtuoso's: its own
          // follow only reacts for 100 ms after a new message, and two scroll
          // writers fight (chat-scroll.md §2.1).
          followOutput={false}
          scrollerRef={stick.scrollerRef}
          increaseViewportBy={{ top: 400, bottom: 400 }}
          components={{ Header: olderHeader, Footer: footer, List: observedList }}
        />
        {!stick.stuck && (
          <button
            type="button"
            onClick={stick.jumpToLatest}
            className="btn-latest absolute bottom-3 left-1/2 inline-flex min-h-11 -translate-x-1/2 items-center gap-1.5 rounded-full border border-border bg-card px-4 text-sm text-foreground shadow-md hover:bg-accent md:min-h-9"
            aria-label="Scroll to the latest message"
          >
            Latest
            {stick.unseen > 0 && (
              <span className="latest-unseen rounded-full bg-primary px-1.5 text-xs text-primary-foreground">
                {stick.unseen}
              </span>
            )}
            <span aria-hidden>↓</span>
          </button>
        )}
      </div>

      {pendingQueue.length > 0 && (
        <div
          className="queue-list shrink-0 border-t border-border bg-muted/30 px-4 py-2 text-xs space-y-1"
          aria-label="Queued messages"
        >
          <div className="queue-list-label text-muted-foreground mb-2">
            Queued ({pendingQueue.length}) — will fire after the current turn
          </div>
          {pendingQueue.map((q, i) => (
            <div
              className="queue-item flex items-start gap-2 text-foreground"
              key={i}
            >
              <span className="queue-dot text-muted-foreground shrink-0">›</span>
              <span className="queue-content truncate">{q}</span>
            </div>
          ))}
        </div>
      )}

      {isArchived ? (
        <div className="chat-archived-banner px-4 py-3 border-t border-border bg-muted/40 text-sm text-muted-foreground flex items-center justify-between gap-3 shrink-0">
          <span>
            This session is <strong className="text-foreground">archived</strong>{" "}
            — viewing read-only history. Unarchive from the sidebar to
            continue the conversation.
          </span>
        </div>
      ) : (
        <div className="chat-input-bar shrink-0 bg-background px-6 pb-5 pt-2">
          {!connected && (
            <div
              className="composer-offline mb-2 flex items-center gap-1.5 text-xs text-muted-foreground"
              role="status"
            >
              <span className="inline-block size-1.5 shrink-0 rounded-full bg-[hsl(var(--warn-fg))]" aria-hidden />
              Offline — what you send waits here and goes as soon as the connection is back.
            </div>
          )}
          {/* `relative` anchors the slash-command menu, which floats just
              above the composer (bottom-full) like the Claude Code CLI. */}
          <div className="relative">
          {showSlashMenu && (
            <SlashCommandMenu
              commands={slashCommands}
              activeIndex={slashIndex}
              onSelect={(cmd) => (cmd.opensBare ? void handleSend(cmd.name) : completeSlash(cmd))}
              onHoverIndex={setSlashIndex}
              className="absolute inset-x-0 bottom-full mb-2"
            />
          )}
          {/* Rounded card containing chips + textarea + bottom action row.
              Layout copied from VM0 (zero-composer) but tuned shorter
              for Octopus' chat panel: the textarea auto-grows with
              content (field-sizing-content) so the empty composer is a
              single comfortable line, not a hero-sized block. */}
          <div className="zero-composer overflow-hidden rounded-[14px] border border-gray-400 bg-card transition-colors focus-within:border-primary focus-within:ring-[3px] focus-within:ring-primary/10">
            <input
              ref={fileInputRef}
              type="file"
              multiple
              hidden
              data-testid="attachment-file-input"
              onChange={(e) => {
                const files = Array.from(e.target.files ?? []);
                addFiles(files);
                // Reset so picking the same file twice in a row still fires.
                e.target.value = "";
              }}
            />

            {pendingAttachments.length > 0 && (
              <div
                className="chat-attachment-chips flex flex-wrap gap-2 px-3 pt-2"
                aria-label="Attachments"
              >
                {pendingAttachments.map((p) => (
                  <div
                    key={p.uid}
                    className={`attachment-pending inline-flex items-center gap-2 rounded-md border px-2.5 py-1.5 text-xs ${
                      p.status === "error"
                        ? "border-destructive/60 bg-destructive/5 text-destructive"
                        : "border-border bg-muted/40 text-foreground"
                    }`}
                    title={
                      p.status === "error"
                        ? p.error || "upload failed"
                        : p.file.name
                    }
                  >
                    <IconFile
                      size={14}
                      className="text-muted-foreground shrink-0"
                    />
                    <span className="font-medium truncate max-w-[10rem]">
                      {p.file.name}
                    </span>
                    {p.status === "uploading" && (
                      <span className="text-muted-foreground">uploading…</span>
                    )}
                    {p.status === "error" && (
                      <span className="text-destructive">failed</span>
                    )}
                    <button
                      type="button"
                      className="attachment-remove text-muted-foreground hover:text-foreground"
                      aria-label={`Remove ${p.file.name}`}
                      onClick={() => removeAttachment(p.uid)}
                    >
                      <IconX size={12} />
                    </button>
                  </div>
                ))}
              </div>
            )}

            <textarea
              ref={textareaRef}
              value={input}
              onChange={handleInputChange}
              onKeyDown={handleKeyDown}
              onPaste={handlePaste}
              placeholder={
                isRunning
                  ? "Send to queue, or press Esc to interrupt…"
                  : "Send a message…"
              }
              rows={1}
              enterKeyHint={isTouchDevice() ? "enter" : "send"}
              // field-sizing-content makes the textarea grow with its
              // content (Tailwind v4 / native CSS), so the empty state is
              // one comfortable line and we don't need JS auto-grow.
              // max-h caps growth before it eats the chat.
              className="w-full resize-none field-sizing-content bg-transparent px-3 pt-2 pb-0 text-sm text-foreground placeholder:text-muted-foreground/50 border-0 outline-none focus:outline-none focus:ring-0 max-h-48"
            />

            <div className="composer-actions flex items-center justify-between gap-2 px-1.5 pb-1.5">
              <div className="flex items-center gap-1 text-muted-foreground">
                <button
                  type="button"
                  className="btn btn-attach inline-flex items-center justify-center size-8 rounded-lg transition-colors duration-200 hover:bg-accent hover:text-foreground disabled:opacity-40 disabled:cursor-not-allowed"
                  aria-label="Attach file"
                  title="Attach file"
                  disabled={
                    pendingAttachments.length >= MAX_ATTACHMENTS_PER_MESSAGE
                  }
                  onClick={() => fileInputRef.current?.click()}
                >
                  <IconPaperclip size={16} stroke={1.5} />
                </button>
              </div>
              <div className="flex items-center gap-1">
                {isRunning ? (
                  <Button
                    type="button"
                    variant="destructive"
                    size="sm"
                    className="btn btn-stop rounded-lg h-8 w-8 p-0 shrink-0"
                    onClick={() =>
                      activeSessionId && interrupt(activeSessionId)
                    }
                    aria-label="Stop"
                    title="Stop (Esc)"
                  >
                    <IconPlayerStop size={14} />
                  </Button>
                ) : null}
                <Button
                  type="button"
                  size="sm"
                  className="btn btn-send size-9 shrink-0 rounded-full p-0"
                  onClick={() => handleSend()}
                  disabled={
                    hasUploadInFlight ||
                    (!input.trim() && readyAttachmentIds.length === 0)
                  }
                  aria-label={
                    isRunning
                      ? canSteer
                        ? "Send to running turn"
                        : "Queue message"
                      : "Send message"
                  }
                  title={
                    isRunning
                      ? canSteer
                        ? "Send into the running turn — the agent gets it at its next step"
                        : "Queue (current turn is running)"
                      : "Send"
                  }
                >
                  <IconArrowUp size={16} />
                </Button>
              </div>
            </div>
          </div>
          </div>
        </div>
      )}
    </div>
  );
}

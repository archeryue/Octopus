import { useCallback, useEffect, useRef } from "react";
import { fetchViews, type PluginViewInfo } from "../api/views";
import { useViewStore } from "../stores/viewStore";
import {
  addSessionInfo,
  hydrateSession,
  sessionBroughtBack,
  sessionPutAway,
  sessionInfoFromDetail,
} from "../lib/hydrateSession";
import { bindTransport, connectionLost, connectionOpened, heard, sendFromOutbox } from "../lib/outbox";
import { refreshChannels } from "../lib/refreshChannels";
import { refreshSchedules } from "../lib/refreshSchedules";
import { applyTranscript } from "../lib/transcript";
import type { AppCardRecord } from "../lib/appCard";
import type { ArtifactRead } from "../api";
import { closeQuestionNotifications } from "../lib/browserNotifications";
import {
  useSessionStore,
  type Agent,
  type Application,
  type AttachmentMetadata,
  type BgTask,
  type Message,
  type OctoCall,
  type PendingQuestion,
  type SessionInfo,
  type SessionStatus,
} from "../stores/sessionStore";

type BgTaskStatus = BgTask["status"];

const WS_PROTOCOL = window.location.protocol === "https:" ? "wss:" : "ws:";
const WS_URL = `${WS_PROTOCOL}//${window.location.host}/ws`;

// Access store actions directly (stable references, no re-renders)
const getState = () => useSessionStore.getState();

/** Reload the credential list — the source of every "Re-authorize" badge. */
function refetchCredentials(): void {
  const t = getState().token;
  if (!t) return;
  fetch(`${window.location.origin}/api/credentials`, {
    headers: { Authorization: `Bearer ${t}` },
  })
    .then((r) => (r.ok ? r.json() : null))
    .then((creds) => creds && getState().setCredentials(creds))
    .catch(() => {});
}

/** Snapshot-baseline dedup for WS message events.
 *
 * Events that correspond to a DB message row carry `seq`
 * (server-assigned). After loading a snapshot the store sets
 * `lastAppliedSeq[sessionId]` to `next_message_seq - 1`; any
 * subsequently-broadcast event with `seq <= baseline` is already in
 * the snapshot and must be dropped to avoid double-rendering.
 *
 * Events without `seq` (status / queued / dequeued /
 * tool_approval_request) are ephemeral and always applied.
 *
 * Exported only so the unit tests can exercise the guard directly;
 * call sites (handleWsMessage) consume it internally.
 */
export function shouldApplyWsEvent(
  seq: number | null | undefined,
  baseline: number | undefined
): boolean {
  if (typeof seq !== "number") return true;
  const b = typeof baseline === "number" ? baseline : -1;
  return seq > b;
}

/** Exported for tests: the whole switch is a side-effecting reducer over the
 * store, and the token cases are ones a regression would silently sign
 * everyone out (or fail to). */
/** A conversation's transcript and queue, read again from Octopus. */
function reloadTranscript(sessionId: string): void {
  const t = getState().token;
  if (!t) return;
  fetch(`${window.location.origin}/api/sessions/${sessionId}`, {
    headers: { Authorization: `Bearer ${t}` },
  })
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      if (!data) return;
      applyTranscript(sessionId, data);
      getState().setPendingQueue(sessionId, data.pending_queue || []);
      getState().setPendingQuestions(sessionId, data.pending_questions || []);
    })
    .catch(() => {});
}

export function handleWsMessage(data: Record<string, unknown>) {
  // A message this browser sent, acknowledged, refused or shown under its own
  // id (lib/outbox). Before the seq check: one already in the snapshot still
  // ends its entry.
  if (heard(data)) return;
  const {
    addMessage: addMessageRaw,
    updateSessionStatus,
    enqueuePending,
    dequeuePending,
    addPendingQuestion,
    removePendingQuestion,
    setLastAppliedSeq,
    lastAppliedSeq,
    appendStreamingText,
    clearStreamingText,
    upsertSubagent,
  } = getState();
  const sessionId = data.session_id as string;
  const type = data.type as string;

  const seq = typeof data.seq === "number" ? (data.seq as number) : null;
  // The time the server stamped on the row this event is (`_tag_persisted`).
  // Injected once here rather than spelled out in each `addMessage` call below:
  // every event that represents a stored message carries it, and a shape that
  // forgot to copy it would silently lose the hover timestamp until a reload.
  const addMessage: typeof addMessageRaw = (sid, msg) =>
    addMessageRaw(sid, {
      ...msg,
      created_at:
        msg.created_at ??
        (typeof data.created_at === "string"
          ? (data.created_at as string)
          : undefined),
    });
  if (seq !== null && sessionId) {
    if (!shouldApplyWsEvent(seq, lastAppliedSeq[sessionId])) {
      return; // already in snapshot; ignore to avoid duplicate
    }
    setLastAppliedSeq(sessionId, seq);
  }

  switch (type) {
    case "queued":
      enqueuePending(sessionId, data.content as string);
      break;

    case "dequeued":
      dequeuePending(sessionId);
      break;

    // Partial text, still being written. `addMessage` drops the buffer when
    // the completed block lands, so there's nothing to clear here.
    case "assistant_delta":
      appendStreamingText(sessionId, data.content as string);
      break;

    // A schedule was created, changed or deleted — by this browser, another
    // tab, or an agent using its own schedule tool (schedule-tool.md §6).
    // The payload says only that the list moved; we refetch it.
    case "schedules_changed":
      void refreshSchedules();
      break;

    // A Channel changed: an app signed in, a tool was paired, one stopped
    // working (channels.md §10).
    case "channels_changed":
      void refreshChannels();
      break;

    // Started by a Channel, a schedule, another agent or another tab.
    case "session_created":
      void hydrateSession(sessionId);
      break;

    // Sent on connect and whenever it changes: a passive copy, or a drain for
    // a release (deploy-pipeline.md §7.2/§7.3). It names no session.
    case "server_state":
      getState().setServerState({
        passive: data.passive === true,
        draining: data.draining === true,
        release: typeof data.release === "string" ? data.release : "",
        data_as_of: typeof data.data_as_of === "string" ? data.data_as_of : null,
      });
      break;

    // The token was rotated from another tab (or this one). A new token means
    // this client carries on; none means the rotation revoked other clients,
    // so this one has to sign in again (token-rotation.md §3).
    case "auth_token_rotated": {
      const next = data.token as string | null | undefined;
      getState().setToken(typeof next === "string" && next ? next : "");
      break;
    }

    case "assistant_text":
      addMessage(sessionId, {
        role: "assistant",
        type: "text",
        content: data.content as string,
      });
      break;

    // A sub-agent the model spawned inside this turn (native-subagents.md).
    // Live state only — the Task / collab tool call in `messages` is the
    // durable record, so nothing is added to the transcript here.
    case "subagent":
      upsertSubagent(sessionId, {
        task_id: data.task_id as string,
        tool_use_id: (data.tool_use_id as string) ?? null,
        status: (data.status as string) ?? "running",
        name: (data.name as string) ?? "",
        description: (data.description as string) ?? "",
        prompt: (data.prompt as string) ?? "",
        summary: (data.summary as string) ?? "",
        tokens: (data.tokens as number) ?? null,
        tool_uses: (data.tool_uses as number) ?? null,
        duration_ms: (data.duration_ms as number) ?? null,
        // The trail is built in the store from each step as it arrives; the
        // wire carries the step, not the history.
        steps: [],
      });
      break;

    case "tool_use": {
      const toolName = data.tool as string;
      const toolInput = data.input as Record<string, unknown>;
      addMessage(sessionId, {
        role: "assistant",
        type: "tool_use",
        tool_name: toolName,
        tool_input: toolInput,
        tool_use_id: data.tool_use_id as string,
        octo: (data.octo as OctoCall | undefined) ?? null,
      });
      break;
    }

    case "tool_result":
      addMessage(sessionId, {
        role: "tool",
        type: "tool_result",
        content: data.output as string,
        tool_use_id: data.tool_use_id as string,
        is_error: data.is_error as boolean,
      });
      break;

    case "tool_approval_request":
      addMessage(sessionId, {
        role: "tool",
        type: "tool_approval_request",
        tool_name: data.tool_name as string,
        tool_input: data.tool_input as Record<string, unknown>,
        tool_use_id: data.tool_use_id as string,
      });
      updateSessionStatus(sessionId, "waiting_approval");
      break;

    case "question_request": {
      const questionId = data.question_id as string;
      const questions = (data.questions as PendingQuestion["questions"]) || [];
      addMessage(sessionId, {
        role: "assistant",
        type: "question_request",
        tool_name: "AskUserQuestion",
        tool_input: { questions },
        tool_use_id: questionId,
      });
      addPendingQuestion(sessionId, {
        question_id: questionId,
        questions,
        expires_at: (data.expires_at as string | null | undefined) ?? null,
      });
      // Asked in the conversation the person is looking at: the form is in
      // front of them, so the push this device is also sent is closed when it
      // lands (browser-notifications.md).
      if (
        sessionId === getState().activeSessionId &&
        document.visibilityState === "visible" &&
        document.hasFocus()
      ) {
        for (const ms of [1_500, 5_000]) {
          setTimeout(() => void closeQuestionNotifications(questionId), ms);
        }
      }
      break;
    }

    case "question_answer": {
      const questionId = data.question_id as string;
      addMessage(sessionId, {
        role: "user",
        type: "question_answer",
        content: data.content as string,
        tool_use_id: questionId,
        auto: data.auto === true ? true : undefined,
      });
      removePendingQuestion(sessionId, questionId);
      void closeQuestionNotifications(questionId);
      break;
    }

    // The question can no longer be answered (the turn that asked ended, an
    // interrupt, the session closed): its form goes, and a note says why.
    case "question_withdrawn": {
      const questionId = data.question_id as string;
      addMessage(sessionId, {
        role: "system",
        type: "question_withdrawn",
        content: data.reason as string,
        tool_use_id: questionId,
      });
      removePendingQuestion(sessionId, questionId);
      void closeQuestionNotifications(questionId);
      break;
    }

    case "status":
      updateSessionStatus(sessionId, data.status as SessionStatus);
      break;

    case "result":
      // A turn can end with no completed text block at all — an interrupt, a
      // failure, or a turn that only ran tools. Whatever was streaming is not
      // going to be superseded by a real message, so drop it here.
      clearStreamingText(sessionId);
      addMessage(sessionId, {
        role: "system",
        type: "result",
        cost: data.cost as number,
        session_id: data.claude_session_id as string,
      });
      break;

    // A message handed to the turn already running, rather than queued behind
    // it. Rendered immediately so you can see it landed mid-turn.
    case "steered":
      addMessage(sessionId, {
        role: "user",
        type: "text",
        content: data.content as string,
        steered: true,
        seq: seq ?? undefined,
      });
      break;

    case "user_message":
      addMessage(sessionId, {
        role: "user",
        type: "text",
        content: data.content as string,
        attachments: (data.attachments as Message["attachments"]) ?? undefined,
        // Carry the row seq so "Fork from here" can target a just-sent
        // message without waiting for a detail reload (the event always
        // includes it for persisted rows).
        seq: seq ?? undefined,
      });
      break;

    case "error":
      clearStreamingText(sessionId);
      addMessage(sessionId || "__global", {
        role: "system",
        type: "error",
        content: data.message as string,
      });
      // A mid-turn 401 flagged the bound credential needs_reconnect server-side
      // (harness-credential-reauth.md §6). Refetch credentials so the Harness
      // sidebar lights up its "Re-authorize" badge without a manual reload.
      if (data.code === "auth_expired") refetchCredentials();
      break;

    // A flagged credential just worked again and the server cleared its flag
    // (harness-errors.md §4): the badge has to go out the same way it came in.
    case "credential_updated":
      refetchCredentials();
      break;

    // Applications (applications.md §4/§7). Global events — no session_id,
    // because the sidebar shows applications regardless of which session is
    // open. The row comes down whole, so the store just mirrors it.
    case "application_created":
    case "application_updated": {
      const row = data.application as Application | undefined;
      if (!row) break;
      const before = getState().applications.find((a) => a.id === row.id);
      const { mainView, activeApplicationId } = getState();
      // A build that failed where nobody could see it: an unpinned app keeps
      // a place in the sidebar until it's opened (sidebar-pins.md §5).
      if (
        row.status === "failed" &&
        before?.status !== "failed" &&
        !(mainView === "application" && activeApplicationId === row.id)
      ) {
        getState().noteApplicationFailed(row.id);
      }
      getState().upsertApplication(row);
      // The build session was created server-side, so the sidebar list
      // doesn't have it yet — pull it in so it's listed under its agent and
      // the chat header can name it when the user opens it.
      if (row.session_id) void hydrateSession(row.session_id);
      break;
    }

    // Archived rows leave every open client's list, exactly like deleted ones;
    // the Applications page fetches the archive itself.
    case "application_archived":
    case "application_deleted": {
      const id =
        (data.application_id as string) ||
        (data.application as Application | undefined)?.id;
      if (id) getState().removeApplication(id);
      break;
    }

    // Agents (sidebar-pins.md §7) — the same global shape as applications:
    // the row comes down whole and the store mirrors it.
    case "agent_created":
    case "agent_updated": {
      const row = data.agent as Agent | undefined;
      if (row) getState().upsertAgent(row);
      break;
    }

    case "agent_archived":
    case "agent_deleted": {
      const id = data.agent_id as string | undefined;
      if (id) getState().removeAgent(id);
      break;
    }

    case "bg_started": {
      const { upsertBgTask } = getState();
      upsertBgTask(sessionId, {
        id: data.task_id as string,
        session_id: sessionId,
        command: data.command as string,
        description: (data.description as string) ?? null,
        working_dir: "",
        status: "running",
        exit_code: null,
        stdout: "",
        stderr: "",
        truncated: false,
        started_at: data.started_at as string,
        completed_at: null,
      });
      break;
    }

    case "bg_completed": {
      // Patch the existing row in place. We don't have stdout/stderr
      // here — those land via the synthesized user_message turn — but
      // the chip needs the status + exit_code to flip from spinner
      // to badge. Full bytes are fetched on demand via the REST GET.
      const { bgTasks, upsertBgTask } = getState();
      const current = (bgTasks[sessionId] || []).find(
        (t) => t.id === data.task_id
      );
      if (current) {
        upsertBgTask(sessionId, {
          ...current,
          status: data.status as BgTaskStatus,
          exit_code: (data.exit_code as number | null) ?? null,
          truncated: !!data.truncated,
          completed_at: data.completed_at as string,
        });
      }
      break;
    }

    case "app_card_updated": {
      // A new version of a card an app drew (app-tools-and-cards.md §7).
      const card = data.card as AppCardRecord | undefined;
      if (card && typeof card.id === "string") getState().upsertCard(card);
      break;
    }

    case "plugin_view": {
      // A call that came with a page (mcp-apps-host.md §7).
      const view = data.view as PluginViewInfo | undefined;
      if (view && typeof view.id === "string" && typeof data.session_id === "string") {
        useViewStore.getState().upsertView(data.session_id, view);
      }
      break;
    }

    case "artifact_saved": {
      // An artifact made or written again (§7.1): its card redraws its
      // missing / edited state from this.
      const artifact = data.artifact as ArtifactRead | undefined;
      if (artifact && typeof artifact.id === "string") getState().upsertArtifact(artifact);
      break;
    }

    case "session_archived": {
      // Another client (or this tab's archive POST) hid the old
      // session and replaced it with new_session_id. Update the
      // sessions list + swap active if this tab was on the old one.
      const oldId = data.old_session_id as string;
      // null = the session was hidden with no replacement (a scheduler-origin
      // session auto-archiving on idle, or an agent being archived).
      const newId = data.new_session_id as string | null;
      const name = data.name as string;
      const store = getState();
      const prev = store.sessions.find((s) => s.id === oldId);
      // It stays resolvable (so e.g. a fork's now-archived parent renders its
      // name in the fork banner instead of "(deleted session)", and its "open
      // parent" link works).
      sessionPutAway(oldId);
      if (newId) {
        addSessionInfo({
          id: newId,
          name,
          working_dir: prev?.working_dir ?? "",
          status: "idle",
          created_at: new Date().toISOString(),
          message_count: 0,
          claude_session_id: null,
          credential_id: prev?.credential_id ?? null,
          agent_id: prev?.agent_id ?? null,
          origin: prev?.origin ?? "user",
          backend: prev?.backend ?? "claude-code",
          can_fork: prev?.can_fork ?? true,
          // Carried from the session it replaces: same agent, same backend,
          // so the same harness capability.
          can_steer: prev?.can_steer ?? false,
          fork_is_full_copy: false,
          archived: false,
        });
      }
      // With no replacement the session was put away because it finished (a
      // schedule's, a delegation's, a Channel's). Somebody reading it goes on
      // reading: the view turns read-only under them instead of vanishing.
      // Archiving by hand closes it where the button is (SidebarAgents).
      if (newId && store.activeSessionId === oldId) {
        store.setActiveSessionId(newId);
        store.setMessages(newId, []);
        store.setPendingQueue(newId, []);
        store.setPendingQuestions(newId, []);
      }
      break;
    }
    case "session_unarchived":
      // A follow-up from a Channel or another agent reached a session that had
      // been put away, or it was restored from another tab.
      void sessionBroughtBack(sessionId);
      break;
    case "session_renamed": {
      // Renamed in another tab (or by anything else that PATCHes the name).
      const id = data.session_id as string;
      const name = data.name as string;
      const store = getState();
      if (!store.sessions.some((s) => s.id === id && s.name !== name)) break;
      store.setSessions(
        store.sessions.map((s) => (s.id === id ? { ...s, name } : s))
      );
      break;
    }
    case "session_credential_changed": {
      // Its agent moved to another backend and the session kept the
      // credential it was running on (harness-errors.md §4.1): the header's
      // credential chip names it from now on.
      const id = data.session_id as string;
      const credential_id = (data.credential_id as string | null) ?? null;
      const store = getState();
      if (!store.sessions.some((s) => s.id === id && s.credential_id !== credential_id)) break;
      store.setSessions(
        store.sessions.map((s) => (s.id === id ? { ...s, credential_id } : s))
      );
      break;
    }
    case "session_engine_changed": {
      // Moved to another engine, in place (harness-errors.md §4.3): the same
      // conversation, now on this engine and sign-in; its `/model` override
      // meant something only to the old one.
      const id = data.session_id as string;
      const store = getState();
      if (!store.sessions.some((s) => s.id === id)) break;
      store.setSessions(
        store.sessions.map((s) =>
          s.id === id
            ? {
                ...s,
                backend: data.backend as SessionInfo["backend"],
                credential_id: (data.credential_id as string | null) ?? null,
                model: null,
                can_steer: Boolean(data.can_steer),
                can_fork: Boolean(data.can_fork),
              }
            : s
        )
      );
      break;
    }
    case "session_forked": {
      // A /fork duplicate was created (session-fork.md). The parent is
      // untouched, so we only ADD the new session to the list. The initiating
      // tab already added + switched to it via handleDuplicated; dedupe by id
      // so this broadcast is a no-op there and a plain add elsewhere. We don't
      // switch the active session — only the initiator follows the fork.
      const forkId = data.fork_session_id as string;
      const store = getState();
      if (store.sessions.some((s) => s.id === forkId)) break;
      // Fetch the authoritative SessionInfo rather than synthesizing a partial
      // one (Vera review) — gives the sidebar the right working_dir, backend,
      // fork flags, etc. Re-dedupe inside the callback in case the initiating
      // tab's own add raced in first.
      const tok = store.token;
      if (!tok) break;
      void fetch(`${window.location.origin}/api/sessions/${forkId}`, {
        headers: { Authorization: `Bearer ${tok}` },
      })
        .then((r) => (r.ok ? r.json() : null))
        .then((detail) => {
          if (detail) addSessionInfo(sessionInfoFromDetail(detail));
        })
        .catch(() => {});
      break;
    }
  }
}

export function useWebSocket() {
  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const token = useSessionStore((s) => s.token);

  useEffect(() => {
    if (!token) return;

    function connect() {
      if (wsRef.current?.readyState === WebSocket.OPEN ||
          wsRef.current?.readyState === WebSocket.CONNECTING) return;

      const ws = new WebSocket(`${WS_URL}?token=${encodeURIComponent(token)}`);
      wsRef.current = ws;

      ws.onopen = () => {
        getState().setConnected(true);
        if (reconnectTimer.current) clearTimeout(reconnectTimer.current);
        // What was sent while the connection was down goes now.
        void connectionOpened(getState().token);

        // Re-fetch state after reconnect
        const { activeSessionId, token: t } = getState();
        if (t) {
          fetch(`${window.location.origin}/api/sessions`, {
            headers: { Authorization: `Bearer ${t}` },
          })
            .then((r) => (r.ok ? r.json() : null))
            .then((sessions) => sessions && getState().setSessions(sessions))
            .catch(() => {});

          void refreshChannels();

          // Applications: a build that finished while we were disconnected
          // would otherwise leave the sidebar showing "building" forever.
          fetch(`${window.location.origin}/api/applications`, {
            headers: { Authorization: `Bearer ${t}` },
          })
            .then((r) => (r.ok ? r.json() : null))
            .then((apps) => apps && getState().setApplications(apps))
            .catch(() => {});

          if (activeSessionId) {
            reloadTranscript(activeSessionId);
            // Bg tasks: same reload, independent endpoint. Chat history
            // contains bg_run tool_use blocks whose chips need the bg
            // task records to render correctly after a reconnect.
            fetch(
              `${window.location.origin}/api/sessions/${activeSessionId}/bg-tasks`,
              { headers: { Authorization: `Bearer ${t}` } }
            )
              .then((r) => (r.ok ? r.json() : null))
              .then((tasks) => {
                if (tasks) getState().setBgTasks(activeSessionId, tasks);
              })
              .catch(() => {});
            // Pages of calls made while we were away.
            fetchViews(t, activeSessionId)
              .then((views) => useViewStore.getState().setViews(activeSessionId, views))
              .catch(() => {});
            // App cards: a version written while we were away.
            fetch(
              `${window.location.origin}/api/sessions/${activeSessionId}/cards`,
              { headers: { Authorization: `Bearer ${t}` } }
            )
              .then((r) => (r.ok ? r.json() : null))
              .then((cards) => {
                if (Array.isArray(cards)) getState().setCards(cards);
              })
              .catch(() => {});
          }
        }
      };

      ws.onclose = (event) => {
        getState().setConnected(false);
        connectionLost();
        // 4001 is the server saying this token is not accepted (it was
        // rotated while we were away, or revoked). Reconnecting every three
        // seconds behind a "Disconnected" badge tells the user nothing and
        // can never recover — ask for the new token instead
        // (token-rotation.md §3).
        if (event.code === 4001) {
          getState().setToken("");
          return;
        }
        reconnectTimer.current = setTimeout(connect, 3000);
      };

      ws.onerror = () => {
        ws.close();
      };

      ws.onmessage = (e) => {
        try {
          handleWsMessage(JSON.parse(e.data));
        } catch {
          // ignore
        }
      };
    }

    bindTransport(
      (frame) => {
        const ws = wsRef.current;
        if (ws?.readyState !== WebSocket.OPEN) return false;
        ws.send(JSON.stringify(frame));
        return true;
      },
      reloadTranscript
    );
    connect();

    return () => {
      bindTransport(null);
      if (reconnectTimer.current) clearTimeout(reconnectTimer.current);
      reconnectTimer.current = undefined;
      wsRef.current?.close();
      wsRef.current = null;
    };
  }, [token]);

  const send = useCallback((data: Record<string, unknown>) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(data));
    }
  }, []);

  const sendMessage = useCallback(
    (
      sessionId: string,
      content: string,
      attachmentIds?: string[],
      attachments?: AttachmentMetadata[]
    ) => {
      // Drawn at once from the outbox and sent under its own id; the
      // transcript takes over when Octopus shows it back (lib/outbox).
      sendFromOutbox(sessionId, content, attachmentIds, attachments);
    },
    []
  );

  const interrupt = useCallback(
    (sessionId: string) => {
      send({ type: "interrupt", session_id: sessionId });
    },
    [send]
  );

  const approveTool = useCallback(
    (sessionId: string, toolUseId: string) => {
      send({
        type: "approve_tool",
        session_id: sessionId,
        tool_use_id: toolUseId,
      });
    },
    [send]
  );

  const denyTool = useCallback(
    (sessionId: string, toolUseId: string, reason?: string) => {
      send({
        type: "deny_tool",
        session_id: sessionId,
        tool_use_id: toolUseId,
        reason: reason || "",
      });
    },
    [send]
  );

  const answerQuestion = useCallback(
    (
      sessionId: string,
      questionId: string,
      answers: { selected?: string[]; text?: string }[]
    ) => {
      send({
        type: "answer_question",
        session_id: sessionId,
        question_id: questionId,
        answers,
      });
    },
    [send]
  );

  return { send, sendMessage, interrupt, approveTool, denyTool, answerQuestion };
}

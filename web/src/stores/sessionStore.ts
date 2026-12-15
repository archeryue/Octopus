import { create } from "zustand";
import { prependShift } from "../lib/cardedTools";
import { chatItems, itemKey, subagentCalls } from "../lib/foldSteps";
import type {
  AgentRead as ApiAgentRead,
  ApplicationRead as ApiApplicationRead,
  AttachmentMetadata as ApiAttachmentMetadata,
  BackendKind as ApiBackendKind,
  ConnectorCatalogEntry as ApiConnectorCatalogEntry,
  ChannelInfo,
  ChannelKindInfo,
  ChannelsResponse,
  ConnectorInstallationInfo as ApiConnectorInstallationInfo,
  CredentialInfo as ApiCredentialInfo,
  ScheduleInfo,
  SessionInfo as ApiSessionInfo,
  SubagentDefinition as ApiSubagentDefinition,
  SubagentRun as ApiSubagentRun,
  SessionStatus as ApiSessionStatus,
} from "../api";
import type { ViewerSource } from "../lib/viewerSource";
import type { AppCardRecord } from "../lib/appCard";
import type { ArtifactRead } from "../api";
import type { BackendSignIn } from "../lib/backends";

// Re-export contract types under the names the rest of the frontend
// already uses. Source of truth is `web/src/api/contracts.ts`, regenerated
// from FastAPI's openapi.json via `bun run generate:contracts`.
export type SessionStatus = ApiSessionStatus;
export type SessionInfo = ApiSessionInfo;
export type SubagentRun = ApiSubagentRun;
export type SubagentDefinition = ApiSubagentDefinition;
export type Agent = ApiAgentRead;
export type Application = ApiApplicationRead;
export type BackendKind = ApiBackendKind;
export type CredentialInfo = ApiCredentialInfo;
export type ConnectorCatalogEntry = ApiConnectorCatalogEntry;
export type ConnectorInstallationInfo = ApiConnectorInstallationInfo;
export type Schedule = ScheduleInfo;
/** The tabs of an Agent's config. */
export type AgentFormTab = "general" | "skills" | "tools" | "sharing";
export type AttachmentMetadata = ApiAttachmentMetadata;

export interface ViewerState {
  source: ViewerSource;
  siblings: ViewerSource[];
}

// `Message` is a UI-only shape: it's how WS events are normalized for
// rendering, not 1-to-1 with `MessageContent` from the contract (which has
// `content: unknown` because tool_result can carry arbitrary JSON). Leave
// hand-rolled.
export interface Message {
  role: "user" | "assistant" | "system" | "tool";
  type: string;
  content?: string;
  tool_name?: string;
  tool_input?: Record<string, unknown>;
  tool_use_id?: string;
  is_error?: boolean;
  session_id?: string;
  cost?: number;
  // User-uploaded files attached to this message. Present on user
  // messages that the user attached files to (image, PDF, anything).
  // The chat UI renders thumbnails / file chips below the message text.
  attachments?: AttachmentMetadata[];
  // True for a message handed to a turn that was already running
  // (inline-steering.md §12) rather than queued behind it. Live-only: on a
  // reload it's an ordinary user message, which is what it is in the
  // transcript — the distinction only matters while you're watching.
  steered?: boolean;
  // Per-session sequence number, present on messages loaded from the
  // session detail snapshot. Used as the rewind target for "Fork from here"
  // (session-rewind.md §6.1). Absent on freshly-streamed messages until
  // the next detail reload.
  seq?: number;
  // When the row was written, ISO-8601. Revealed on hover (`MessageTime`).
  // Absent for messages written before the column existed and for anything
  // not persisted — both render no time rather than a made-up one.
  created_at?: string;
  // On a tool call that is an `octox` command, what it asked for — read off
  // the call by the server's harness (octo-cli.md §8.4). The cards key on it
  // (`lib/octoCall.ts`); old transcripts' MCP calls are keyed by name.
  octo?: OctoCall | null;
  /** A question's answer Octopus gave because nobody answered in time. */
  auto?: boolean | null;
}

/** An `octox` invocation: `octox <noun> [<verb>] …`, its arguments by `octox`'s
 *  own names. */
export interface OctoCall {
  noun: string;
  verb: string | null;
  args: Record<string, unknown>;
}

export interface QuestionOption {
  label: string;
  description?: string;
}

export interface QuestionItem {
  question: string;
  header?: string;
  multiSelect?: boolean;
  options: QuestionOption[];
}

/** What the server says about itself rather than about anybody's data. */
export interface ServerState {
  /** A copy of the data — the pre-release check or the bak mirror. */
  passive: boolean;
  /** A release is waiting for the work in flight; new messages are refused. */
  draining: boolean;
  release: string;
  /** Passive only: when the copied data was last written. */
  data_as_of: string | null;
}

export interface PendingQuestion {
  question_id: string;
  questions: QuestionItem[];
  /** When Octopus answers it for nobody (ISO); null when it never will. */
  expires_at?: string | null;
}

/** Return `map` without `key`, or `map` itself when the key isn't there.
 * Returning the same object on a miss keeps zustand from waking subscribers
 * for a no-op clear. */
function dropKey<T>(
  map: Record<string, T>,
  key: string
): Record<string, T> {
  if (map[key] === undefined) return map;
  const next = { ...map };
  delete next[key];
  return next;
}

/** The step trail with `description` appended, when it's actually new.
 * Progress repeats the current step while one tool call runs. */
function appendStep(steps: string[] | undefined, description?: string | null) {
  const trail = steps ?? [];
  if (!description || trail[trail.length - 1] === description) return trail;
  return [...trail, description].slice(-40);
}

/** Drop keys whose value is null/undefined/"" so a partial update merges
 * onto the previous one instead of blanking fields it simply didn't
 * restate — the shape every sub-agent progress event arrives in. */
function prune<T extends object>(value: T): Partial<T> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(value)) {
    if (v !== null && v !== undefined && v !== "") out[k] = v;
  }
  return out as Partial<T>;
}

/** What the main pane shows. Octopus has no URL router, so this is the
 * routing state. The manage views (schedules/connectors/harness) are full
 * pages in the main area rather than dialogs, and the create views are
 * full-page forms — both per the console design. */
export type MainView =
  | "chat"
  | "application"
  | "application-create"
  | "agent-form"
  | "schedules"
  | "connectors"
  | "channels"
  | "harness"
  | "account"
  | "notifications";

export type PageTab = "all" | "form";

export interface Identity {
  label: string;
  user_id: string | null;
  is_admin: boolean;
}

interface SessionStore {
  token: string;
  setToken: (t: string) => void;

  /** Who this browser is signed in as (multi-tenancy.md §3), or null before
   * the answer arrives. Held here rather than fetched per component because
   * two of them need it — the account row shows the username, and the
   * sidebar hides the operator-only Monitor page from everybody else. */
  identity: Identity | null;
  setIdentity: (i: Identity | null) => void;

  // Agents own sessions and schedules (agent-refactor.md). The sidebar
  // is two-pane: pick an agent, then see its sessions. `activeAgentId`
  // drives the session/schedule filters.
  agents: Agent[];
  setAgents: (a: Agent[]) => void;
  upsertAgent: (a: Agent) => void;
  removeAgent: (id: string) => void;
  activeAgentId: string | null;
  setActiveAgentId: (id: string | null) => void;

  // Applications (applications.md §7) — agent-built static web apps listed
  // in the sidebar and rendered in the main pane. WS `application_*` events
  // keep this list live; ApplicationList seeds it once on mount.
  applications: Application[];
  setApplications: (a: Application[]) => void;
  upsertApplication: (a: Application) => void;
  removeApplication: (id: string) => void;

  // What the main pane shows. Octopus has no URL router, so this is the
  // routing state: "chat" (the session transcript), "application" (the
  // selected app's iframe), "application-create" (the new-app form).
  // `setActiveSessionId` flips it back to "chat" so every existing call site
  // that selects a session gets the behavior for free.
  mainView: MainView;
  activeApplicationId: string | null;
  // The page inside it the full view opens at (apps-in-the-conversation.md
  // §4.1) — empty for its front page.
  activeApplicationTarget: string;
  // Which agent the agent form is editing; null = the new-agent draft.
  editingAgentId: string | null;
  // Counts the times the agent form was opened. A save compares it with the
  // count it started under: the person who reopened the form — even for the
  // same agent — is on a new visit that a late save must not end.
  agentFormSeq: number;
  // Which tab the Agents / Applications page is on (sidebar-pins.md §6):
  // "all" lists every agent or application, "form" creates or edits one.
  // Store state rather than the page's own, so whoever opens the page (the
  // sidebar's "+", the account menu's agent settings) decides the tab.
  pageTab: PageTab;
  setPageTab: (tab: PageTab) => void;
  openApplication: (id: string, target?: string) => void;
  openApplicationCreate: () => void;
  openAgentForm: (agentId?: string | null, tab?: AgentFormTab) => void;
  /** Which tab of an Agent's config is shown (interaction-review follow-up,
   * Archer 2026-12-13): kept here so a card can open Skills, and coming back
   * from a skill's page lands on the tab it left. */
  agentFormTab: AgentFormTab;
  setAgentFormTab: (tab: AgentFormTab) => void;
  // Unpinned applications whose build failed while nobody was looking at
  // them; the sidebar shows them until they're opened (sidebar-pins.md §5).
  unseenFailedApplications: string[];
  noteApplicationFailed: (id: string) => void;
  openManage: (
    view: "schedules" | "connectors" | "channels" | "harness" | "account" | "notifications"
  ) => void;
  showChat: () => void;

  // Which AI backends this host can run (GET /api/backends). 'claude-code'
  // is always present; any other only when its CLI resolves. Drives the
  // backend selector in the session-create form (codex-backend.md §6).
  availableBackends: string[];
  setAvailableBackends: (b: string[]) => void;
  // Every backend this server knows, in display order, what each is called
  // and how it signs in — all from the same `GET /api/backends`, so a backend
  // added to the harness needs no change here to be named, picked or signed
  // in to (antigravity-backend.md §6).
  registeredBackends: string[];
  backendDisplay: Record<string, string>;
  backendSignIn: Record<string, BackendSignIn | null>;
  setBackendInfo: (info: {
    registered?: string[];
    display?: Record<string, string>;
    login?: Record<string, BackendSignIn | null>;
  }) => void;
  // Model shortlist per backend, from the same `GET /api/backends`. Feeds
  // `/model`'s picker; empty for a backend whose accepted names this build
  // does not claim to know (see RuntimeProfile.models).
  backendModels: Record<string, string[]>;
  setBackendModels: (m: Record<string, string[]>) => void;

  sessions: SessionInfo[];
  setSessions: (s: SessionInfo[]) => void;
  updateSessionStatus: (id: string, status: SessionStatus) => void;

  // Mirror of `archived=true` rows from `GET /api/sessions?include_archived=true`.
  // SessionList fetches into this lazily when the user expands the
  // archived section; ChatView reads it so it can detect when the
  // active session is archived (show read-only banner, hide input).
  archivedSessions: SessionInfo[];
  setArchivedSessions: (s: SessionInfo[]) => void;

  activeSessionId: string | null;
  setActiveSessionId: (id: string | null) => void;

  messages: Record<string, Message[]>;
  addMessage: (sessionId: string, msg: Message) => void;
  setMessages: (sessionId: string, msgs: Message[]) => void;
  // The transcript arrives windowed to the most recent messages
  // (polish-2026-09.md §4 B2): `oldestSeq` is the lowest seq held for a
  // session and the cursor the next page asks from, `hasMoreMessages` whether
  // there is anything before it. Both come from the snapshot, so a session
  // whose whole transcript fits has `hasMoreMessages: false` and never asks.
  oldestSeq: Record<string, number | null>;
  hasMoreMessages: Record<string, boolean>;
  setMessageWindow: (
    sessionId: string,
    oldestSeq: number | null,
    hasMore: boolean
  ) => void;
  // Older messages, oldest-first, in front of what is already held. Returns
  // how many were actually added, which is what the chat list needs to keep
  // its scroll position across the prepend.
  prependMessages: (
    sessionId: string,
    msgs: Message[],
    oldestSeq: number | null,
    hasMore: boolean
  ) => number;
  /** How far older pages have moved each session's shown rows down, in rows
   * (chat-scroll.md §4). The chat list's `firstItemIndex` is a start index
   * less this. It is written in the same update as the rows it accounts for,
   * so no render can see the longer list without it: set apart, a render
   * between the two drew the prepended rows as the view's new top and the
   * reader lost their place by a page. */
  headShift: Record<string, number>;

  // Per-session WS-event dedup baseline. Set when a snapshot is loaded
  // (`/api/sessions/{id}` returns `next_message_seq`); the WS handler
  // drops any event whose `seq <= lastAppliedSeq[sessionId]` so a
  // reconnect-refetch can't stomp an event that arrived between the
  // snapshot's SQL and `setMessages` (the original race).
  lastAppliedSeq: Record<string, number>;
  setLastAppliedSeq: (sessionId: string, seq: number) => void;

  schedules: Schedule[];
  setSchedules: (s: Schedule[]) => void;

  credentials: CredentialInfo[];
  setCredentials: (c: CredentialInfo[]) => void;

  // Connectors (connectors.md). Installations are global; the catalog lists
  // installable kinds. Per-agent enablement (which installations an agent may
  // call) is keyed by agentId → installation ids.
  connectorCatalog: ConnectorCatalogEntry[];
  setConnectorCatalog: (c: ConnectorCatalogEntry[]) => void;
  channels: ChannelInfo[];
  channelKinds: ChannelKindInfo[];
  /** An app could sign in, once this install has an account. */
  channelsNeedAccount: boolean;
  setChannels: (r: ChannelsResponse) => void;
  /** One of an Agent's skills, or a proposal of its, opened in that Agent's
   * config (skills.md §3: a skill is the Agent's own). Set by the Agent's
   * Skills section, and by a card in a conversation; null shows the form. */
  agentSkill: { agentId: string; skill?: string; proposal?: string } | null;
  openAgentSkill: (agentId: string, target: { skill?: string; proposal?: string } | null) => void;

  connectorInstallations: ConnectorInstallationInfo[];
  setConnectorInstallations: (c: ConnectorInstallationInfo[]) => void;
  upsertConnectorInstallation: (c: ConnectorInstallationInfo) => void;
  removeConnectorInstallation: (id: string) => void;
  agentConnectorIds: Record<string, string[]>;
  setAgentConnectorIds: (agentId: string, ids: string[]) => void;

  // Text the model is streaming right now, per session, accumulated from
  // `assistant_delta` frames and dropped the moment the completed block
  // arrives. Never persisted, never part of `messages`.
  streamingText: Record<string, string>;
  appendStreamingText: (sessionId: string, chunk: string) => void;
  clearStreamingText: (sessionId: string) => void;

  // Sub-agents running inside the current turn, per session, keyed by the
  // tool call that spawned them (native-subagents.md §4). Live UI state, like
  // `streamingText`: the durable record is the Task / collab tool call in
  // `messages`. Kept after completion so the card can show the summary, and
  // re-seeded from the session snapshot on reconnect.
  subagents: Record<string, Record<string, SubagentRun>>;
  upsertSubagent: (sessionId: string, run: SubagentRun) => void;
  setSubagents: (sessionId: string, runs: SubagentRun[]) => void;

  // Per-session queue of messages waiting for the current run to finish.
  // Mirrored from server `queued` / `dequeued` events; not persisted.
  pendingQueue: Record<string, string[]>;
  setPendingQueue: (sessionId: string, queue: string[]) => void;
  enqueuePending: (sessionId: string, content: string) => void;
  dequeuePending: (sessionId: string) => void;
  clearPending: (sessionId: string) => void;

  // Deferred /fork requests (session-fork.md). When `/fork` is typed
  // while a session is busy, we record the intent here instead of erroring;
  // a watcher fires the duplicate once the session goes idle + drained.
  // Keyed by the PARENT session id → the requested label (null = default
  // name). Tab-scoped (not persisted) — closing the tab drops it.
  pendingForks: Record<string, { label: string | null }>;
  setPendingFork: (sessionId: string, label: string | null) => void;
  clearPendingFork: (sessionId: string) => void;

  // Active AskUserQuestion prompts waiting for the user's answer.
  pendingQuestions: Record<string, PendingQuestion[]>;
  setPendingQuestions: (sessionId: string, qs: PendingQuestion[]) => void;
  addPendingQuestion: (sessionId: string, q: PendingQuestion) => void;
  removePendingQuestion: (sessionId: string, questionId: string) => void;

  connected: boolean;
  setConnected: (c: boolean) => void;

  // Where the install stands (deploy-pipeline.md §7.2/§7.3): a read-only copy,
  // or draining for a release. From `/health` on load and the socket's
  // `server_state` frame after; null until the first answer.
  serverState: ServerState | null;
  /** The release this page was loaded from: the first the server named. A
   * later, different one means the server was updated under an open tab. */
  loadedRelease: string;
  setServerState: (state: ServerState) => void;

  // FileViewerDialog is mounted at the App level and reads this slot.
  // null = closed; non-null = open on `source` (lib/viewerSource.ts).
  // `siblings` are the files it sits among — a message's attachments — that
  // the arrows and a swipe move through; empty for a lone file.
  viewer: ViewerState | null;
  /** The `/showme` shorthand: a working-directory file, on its own. */
  openViewer: (sessionId: string, path: string) => void;
  openViewerAt: (source: ViewerSource, siblings?: ViewerSource[]) => void;
  /** Move to another of the open viewer's siblings. */
  showInViewer: (source: ViewerSource) => void;
  closeViewer: () => void;

  // Cross-turn background tasks. Keyed by sessionId → list of tasks
  // (most-recent last as they arrive over WS / from snapshot fetch).
  // The BgTaskChip in chat looks each task up by id; it lives next
  // to the `octox bg run` (or older `mcp__bg__run`) tool_use block that started it.
  bgTasks: Record<string, BgTask[]>;
  upsertBgTask: (sessionId: string, task: BgTask) => void;
  setBgTasks: (sessionId: string, tasks: BgTask[]) => void;

  // App cards (app-tools-and-cards.md §7), by card id: the latest version
  // of each, kept by `app_card_updated` and the session snapshot. A card in
  // the transcript draws this one when it is newer than its tool_result's.
  cards: Record<string, AppCardRecord>;
  /** Keep `card` unless the store already has a later version. */
  upsertCard: (card: AppCardRecord) => void;
  setCards: (cards: AppCardRecord[]) => void;

  // Artifacts as their files are now (§7.1), by id — what an artifact card
  // draws "missing" / "edited" from. Filled when a card mounts and by
  // `artifact_saved`.
  artifacts: Record<string, ArtifactRead>;
  upsertArtifact: (artifact: ArtifactRead) => void;

  // Agent-to-agent delegations spawned by a parent session.
  // Keyed by parent sessionId → list of delegation records. The
  // request and event cards in chat resolve their live state by
  // looking up the delegation_id in this map.
  // (agent-collaboration.md §6)
  delegations: Record<string, Delegation[]>;
  upsertDelegation: (parentSessionId: string, d: Delegation) => void;
  setDelegations: (parentSessionId: string, ds: Delegation[]) => void;

  // Sidebar visibility toggle for `origin === "delegation"` sessions.
  // Hidden by default so heavy fan-out doesn't flood the agent list;
  // toggle persists in localStorage so the user's preference sticks
  // across reloads.
  showDelegations: boolean;
  setShowDelegations: (v: boolean) => void;

  // Whether the sidebar is folded down to its icon rail. Persisted, unlike
  // the per-agent fold state: folding the whole sidebar is a statement about
  // how you want to work ("give the main pane the room"), not a transient
  // navigation step, so it should survive a reload.
  sidebarCollapsed: boolean;
  setSidebarCollapsed: (v: boolean) => void;

  // The mobile drawer. On a phone the sidebar is a slide-over, so *picking*
  // something has to put it away again — leaving it open means every
  // navigation ends with the thing you just chose hidden behind the menu you
  // chose it from. It lives here rather than in App's local state so the
  // close can happen inside the navigation actions themselves, where it
  // can't be forgotten (mobile.md §2).
  sidebarOpen: boolean;
  setSidebarOpen: (v: boolean) => void;
  /** A dialog opened from the sidebar's menus. Opening one puts the drawer
   *  away in the same step, as navigating does, or on a phone it opens
   *  under the drawer (interaction-review.md §1.4). */
  dialog: "archived" | null;
  openDialog: (dialog: "archived" | null) => void;
  /** "Start a new session with this Agent", asked from outside the sidebar
   *  (the home screen's button): the sidebar opens its form, on a phone with
   *  the drawer open. `seq` makes asking twice two requests. */
  newSessionFor: { agentId: string; seq: number } | null;
  requestNewSession: (agentId: string) => void;

}

export interface BgTask {
  id: string;
  session_id: string;
  command: string;
  description: string | null;
  working_dir: string;
  status:
    | "running"
    | "completed"
    | "failed"
    | "cancelled"
    | "interrupted"
    | "pending";
  exit_code: number | null;
  stdout: string;
  stderr: string;
  truncated: boolean;
  started_at: string;
  completed_at: string | null;
}

// Live record of an agent-to-agent delegation, mirrored from
// `GET /api/sessions/{parent}/delegations`. Used by the delegation
// request/event cards in chat and by the sidebar inbound badge.
// (agent-collaboration.md §6)
export interface Delegation {
  delegation_id: string;
  sub_session_id: string;
  parent_session_id: string;
  target_agent_id: string;
  target_agent_name: string;
  request: string;
  state: "running" | "completed" | "failed" | "cancelled";
  created_at: string;
  finished_at: string | null;
  error: string | null;
}

export const useSessionStore = create<SessionStore>((set, get) => ({
  identity: null,
  setIdentity: (identity) => set({ identity }),

  token: localStorage.getItem("octopus_token") || "",
  setToken: (t) => {
    localStorage.setItem("octopus_token", t);
    set({ token: t });
  },

  agents: [],
  setAgents: (agents) => set({ agents }),
  upsertAgent: (agent) =>
    set((s) => {
      const idx = s.agents.findIndex((a) => a.id === agent.id);
      const agents =
        idx >= 0
          ? [...s.agents.slice(0, idx), agent, ...s.agents.slice(idx + 1)]
          : [...s.agents, agent];
      return { agents };
    }),
  removeAgent: (id) =>
    set((s) => ({ agents: s.agents.filter((a) => a.id !== id) })),
  activeAgentId: null,
  setActiveAgentId: (activeAgentId) => set({ activeAgentId }),

  applications: [],
  setApplications: (applications) => set({ applications }),
  upsertApplication: (application) =>
    set((s) => {
      const idx = s.applications.findIndex((a) => a.id === application.id);
      const applications =
        idx >= 0
          ? [
              ...s.applications.slice(0, idx),
              application,
              ...s.applications.slice(idx + 1),
            ]
          : [...s.applications, application];
      return { applications };
    }),
  removeApplication: (id) =>
    set((s) => ({
      applications: s.applications.filter((a) => a.id !== id),
      unseenFailedApplications: s.unseenFailedApplications.filter(
        (a) => a !== id
      ),
      // Deleting the app you're looking at drops you back to chat rather
      // than leaving a frame pointed at a 404.
      ...(s.activeApplicationId === id
        ? { activeApplicationId: null, mainView: "chat" as MainView }
        : {}),
    })),

  mainView: "chat",
  activeApplicationId: null,
  activeApplicationTarget: "",
  editingAgentId: null,
  agentFormSeq: 0,
  pageTab: "form",
  setPageTab: (pageTab) => set({ pageTab }),
  openApplication: (id, target = "") =>
    set((s) => ({
      activeApplicationId: id,
      activeApplicationTarget: target,
      mainView: "application",
      sidebarOpen: false,
      // Opening it is what "seen" means.
      unseenFailedApplications: s.unseenFailedApplications.filter(
        (a) => a !== id
      ),
    })),
  openApplicationCreate: () =>
    set({
      activeApplicationId: null,
      mainView: "application-create",
      pageTab: "form",
      sidebarOpen: false,
    }),
  agentFormTab: "general",
  setAgentFormTab: (agentFormTab) => set({ agentFormTab }),
  openAgentForm: (agentId = null, tab = "general") =>
    set((s) => ({
      mainView: "agent-form",
      editingAgentId: agentId,
      agentSkill: null,
      agentFormTab: tab,
      agentFormSeq: s.agentFormSeq + 1,
      pageTab: "form",
      activeApplicationId: null,
      sidebarOpen: false,
    })),
  unseenFailedApplications: [],
  noteApplicationFailed: (id) =>
    set((s) =>
      s.unseenFailedApplications.includes(id)
        ? s
        : { unseenFailedApplications: [...s.unseenFailedApplications, id] }
    ),
  openManage: (view) =>
    set({
      mainView: view,
      activeApplicationId: null,
      sidebarOpen: false,
    }),
  showChat: () =>
    set({ mainView: "chat", activeApplicationId: null, sidebarOpen: false }),

  availableBackends: ["claude-code"],
  setAvailableBackends: (availableBackends) => set({ availableBackends }),
  registeredBackends: ["claude-code"],
  backendDisplay: {},
  backendSignIn: {},
  setBackendInfo: ({ registered, display, login }) =>
    set((s) => ({
      registeredBackends: registered ?? s.registeredBackends,
      backendDisplay: display ?? s.backendDisplay,
      backendSignIn: login ?? s.backendSignIn,
    })),
  backendModels: {},
  setBackendModels: (backendModels) => set({ backendModels }),

  sessions: [],
  setSessions: (sessions) => set({ sessions }),
  archivedSessions: [],
  setArchivedSessions: (archivedSessions) => set({ archivedSessions }),
  updateSessionStatus: (id, status) =>
    set((s) => ({
      sessions: s.sessions.map((sess) =>
        sess.id === id ? { ...sess, status } : sess
      ),
    })),

  activeSessionId: null,
  // Selecting a session is also what leaves an application view — see
  // `mainView` above.
  setActiveSessionId: (id) =>
    set({
      activeSessionId: id,
      mainView: "chat",
      activeApplicationId: null,
      sidebarOpen: false,
    }),

  lastAppliedSeq: {},
  setLastAppliedSeq: (sessionId, seq) =>
    set((s) => {
      const current = s.lastAppliedSeq[sessionId] ?? -1;
      if (seq <= current) return s;
      return { lastAppliedSeq: { ...s.lastAppliedSeq, [sessionId]: seq } };
    }),

  messages: {},
  addMessage: (sessionId, msg) =>
    set((s) => {
      // A completed assistant text block supersedes whatever was streaming:
      // drop the buffer in the same update that appends the real message, so
      // the UI never paints both for a frame.
      const streaming =
        msg.type === "text" && msg.role === "assistant" && s.streamingText[sessionId]
          ? dropKey(s.streamingText, sessionId)
          : s.streamingText;
      return {
        messages: {
          ...s.messages,
          [sessionId]: [...(s.messages[sessionId] || []), msg],
        },
        streamingText: streaming,
      };
    }),
  setMessages: (sessionId, msgs) =>
    set((s) => ({
      messages: { ...s.messages, [sessionId]: msgs },
      // A snapshot reload is authoritative; any half-streamed text it doesn't
      // contain is stale by definition.
      streamingText: dropKey(s.streamingText, sessionId),
    })),

  oldestSeq: {},
  hasMoreMessages: {},
  setMessageWindow: (sessionId, oldestSeq, hasMore) =>
    set((s) => ({
      oldestSeq: { ...s.oldestSeq, [sessionId]: oldestSeq },
      hasMoreMessages: { ...s.hasMoreMessages, [sessionId]: hasMore },
    })),
  headShift: {},
  prependMessages: (sessionId, msgs, oldestSeq, hasMore) => {
    // A page that overlaps what we hold is dropped rather than merged: two
    // copies of one message is the failure this whole path is most likely to
    // produce, and seq is the identity that rules it out.
    const floor = get().oldestSeq[sessionId];
    const fresh = msgs.filter((m) => {
      // No seq on either side means nothing to compare, so trust the page; the
      // server pages by seq, so that only happens on synthetic messages.
      if (typeof m.seq !== "number" || typeof floor !== "number") return true;
      return m.seq < floor;
    });
    if (fresh.length === 0) {
      set((cur) => ({
        hasMoreMessages: { ...cur.hasMoreMessages, [sessionId]: false },
      }));
      return 0;
    }
    // The tail is read inside the updater, not captured before it: a message
    // can land from the WebSocket while the page is in flight, and prepending
    // to a stale copy would lose it.
    set((cur) => {
      const held = cur.messages[sessionId] || [];
      const next = [...fresh, ...held];
      // Shown rows, not messages: a page can bring the call of a result that
      // until then showed as a row of its own, and that row leaves with it;
      // and routine steps it brings fold into the run already at the top.
      const notable = subagentCalls(cur.subagents[sessionId]);
      const shift = prependShift(chatItems(held, notable), chatItems(next, notable), itemKey);
      return {
      messages: {
        ...cur.messages,
        [sessionId]: next,
      },
      headShift: { ...cur.headShift, [sessionId]: (cur.headShift[sessionId] ?? 0) + shift },
      oldestSeq: {
        ...cur.oldestSeq,
        [sessionId]: oldestSeq ?? fresh[0].seq ?? null,
      },
      hasMoreMessages: { ...cur.hasMoreMessages, [sessionId]: hasMore },
      };
    });
    return fresh.length;
  },

  // Text the model is producing right now, accumulated from `assistant_delta`
  // frames. Deliberately never persisted and never part of `messages`: the
  // completed block that follows is the real message, and this is only what
  // lets the UI paint before it arrives.
  streamingText: {},
  appendStreamingText: (sessionId, chunk) =>
    set((s) => ({
      streamingText: {
        ...s.streamingText,
        [sessionId]: (s.streamingText[sessionId] || "") + chunk,
      },
    })),
  clearStreamingText: (sessionId) =>
    set((s) =>
      s.streamingText[sessionId] === undefined
        ? s
        : { streamingText: dropKey(s.streamingText, sessionId) }
    ),

  subagents: {},
  upsertSubagent: (sessionId, run) =>
    set((s) => {
      const key = run.tool_use_id || run.task_id;
      if (!key) return s;
      const forSession = s.subagents[sessionId] || {};
      const prev = forSession[key];
      // Each update is partial by design — a status patch carries no name, a
      // summary carries no counters — so the merge keeps whatever this one
      // doesn't restate. The step trail is built here rather than sent: the
      // wire carries the step a run is *on*, and three busy sub-agents would
      // otherwise repeat their whole history every second.
      const steps = run.steps?.length
        ? run.steps
        : appendStep(prev?.steps, run.description);
      return {
        subagents: {
          ...s.subagents,
          [sessionId]: { ...forSession, [key]: { ...prev, ...prune(run), steps } },
        },
      };
    }),
  setSubagents: (sessionId, runs) =>
    set((s) => ({
      subagents: {
        ...s.subagents,
        [sessionId]: Object.fromEntries(
          runs.map((r) => [r.tool_use_id || r.task_id, r])
        ),
      },
    })),

  schedules: [],
  setSchedules: (schedules) => set({ schedules }),

  credentials: [],
  setCredentials: (credentials) => set({ credentials }),

  connectorCatalog: [],
  setConnectorCatalog: (connectorCatalog) => set({ connectorCatalog }),
  channels: [],
  channelKinds: [],
  channelsNeedAccount: false,
  setChannels: ({ channels, kinds, needs_account }) =>
    set({ channels, channelKinds: kinds, channelsNeedAccount: !!needs_account }),
  agentSkill: null,
  openAgentSkill: (agentId, target) =>
    set((s) => ({
      agentSkill: target ? { agentId, ...target } : null,
      agentFormTab: "skills",
      mainView: "agent-form",
      editingAgentId: agentId,
      // The same form, not a new visit to it, when it is this Agent's already.
      agentFormSeq: s.mainView === "agent-form" && s.editingAgentId === agentId ? s.agentFormSeq : s.agentFormSeq + 1,
      pageTab: "form",
      activeApplicationId: null,
      sidebarOpen: false,
    })),

  connectorInstallations: [],
  setConnectorInstallations: (connectorInstallations) =>
    set({ connectorInstallations }),
  upsertConnectorInstallation: (c) =>
    set((s) => {
      const idx = s.connectorInstallations.findIndex((i) => i.id === c.id);
      const connectorInstallations =
        idx >= 0
          ? [
              ...s.connectorInstallations.slice(0, idx),
              c,
              ...s.connectorInstallations.slice(idx + 1),
            ]
          : [...s.connectorInstallations, c];
      return { connectorInstallations };
    }),
  removeConnectorInstallation: (id) =>
    set((s) => ({
      connectorInstallations: s.connectorInstallations.filter(
        (i) => i.id !== id
      ),
      // Also drop it from every agent's enabled set so the UI stays consistent.
      agentConnectorIds: Object.fromEntries(
        Object.entries(s.agentConnectorIds).map(([aid, ids]) => [
          aid,
          ids.filter((x) => x !== id),
        ])
      ),
    })),
  agentConnectorIds: {},
  setAgentConnectorIds: (agentId, ids) =>
    set((s) => ({
      agentConnectorIds: { ...s.agentConnectorIds, [agentId]: ids },
    })),

  pendingQueue: {},
  setPendingQueue: (sessionId, queue) =>
    set((s) => {
      const next = { ...s.pendingQueue };
      if (queue.length === 0) delete next[sessionId];
      else next[sessionId] = queue;
      return { pendingQueue: next };
    }),
  enqueuePending: (sessionId, content) =>
    set((s) => ({
      pendingQueue: {
        ...s.pendingQueue,
        [sessionId]: [...(s.pendingQueue[sessionId] || []), content],
      },
    })),
  dequeuePending: (sessionId) =>
    set((s) => {
      const cur = s.pendingQueue[sessionId] || [];
      if (cur.length === 0) return s;
      return {
        pendingQueue: { ...s.pendingQueue, [sessionId]: cur.slice(1) },
      };
    }),
  clearPending: (sessionId) =>
    set((s) => {
      if (!s.pendingQueue[sessionId]) return s;
      const next = { ...s.pendingQueue };
      delete next[sessionId];
      return { pendingQueue: next };
    }),

  pendingForks: {},
  setPendingFork: (sessionId, label) =>
    set((s) => ({
      pendingForks: { ...s.pendingForks, [sessionId]: { label } },
    })),
  clearPendingFork: (sessionId) =>
    set((s) => {
      if (!s.pendingForks[sessionId]) return s;
      const next = { ...s.pendingForks };
      delete next[sessionId];
      return { pendingForks: next };
    }),

  pendingQuestions: {},
  setPendingQuestions: (sessionId, qs) =>
    set((s) => {
      const next = { ...s.pendingQuestions };
      if (qs.length === 0) delete next[sessionId];
      else next[sessionId] = qs;
      return { pendingQuestions: next };
    }),
  addPendingQuestion: (sessionId, q) =>
    set((s) => ({
      pendingQuestions: {
        ...s.pendingQuestions,
        [sessionId]: [...(s.pendingQuestions[sessionId] || []), q],
      },
    })),
  removePendingQuestion: (sessionId, questionId) =>
    set((s) => {
      const cur = s.pendingQuestions[sessionId] || [];
      const filtered = cur.filter((q) => q.question_id !== questionId);
      const next = { ...s.pendingQuestions };
      if (filtered.length === 0) delete next[sessionId];
      else next[sessionId] = filtered;
      return { pendingQuestions: next };
    }),

  connected: false,
  setConnected: (c) => set({ connected: c }),

  serverState: null,
  loadedRelease: "",
  setServerState: (state) =>
    set((s) => ({ serverState: state, loadedRelease: s.loadedRelease || state.release })),

  viewer: null,
  openViewer: (sessionId, path) =>
    set({ viewer: { source: { kind: "workspace", sessionId, path }, siblings: [] } }),
  openViewerAt: (source, siblings = []) => set({ viewer: { source, siblings } }),
  showInViewer: (source) =>
    set((s) => (s.viewer ? { viewer: { ...s.viewer, source } } : {})),
  closeViewer: () => set({ viewer: null }),

  bgTasks: {},
  upsertBgTask: (sessionId, task) =>
    set((s) => {
      const current = s.bgTasks[sessionId] || [];
      const idx = current.findIndex((t) => t.id === task.id);
      const next = idx >= 0
        ? [...current.slice(0, idx), { ...current[idx], ...task }, ...current.slice(idx + 1)]
        : [...current, task];
      return { bgTasks: { ...s.bgTasks, [sessionId]: next } };
    }),
  setBgTasks: (sessionId, tasks) =>
    set((s) => ({ bgTasks: { ...s.bgTasks, [sessionId]: tasks } })),

  cards: {},
  upsertCard: (card) =>
    set((s) => {
      const have = s.cards[card.id];
      if (have && have.version >= card.version) return {};
      return { cards: { ...s.cards, [card.id]: card } };
    }),
  setCards: (cards) =>
    set((s) => {
      const next = { ...s.cards };
      for (const c of cards) {
        const have = next[c.id];
        if (!have || c.version > have.version) next[c.id] = c;
      }
      return { cards: next };
    }),

  artifacts: {},
  upsertArtifact: (artifact) =>
    set((s) => ({ artifacts: { ...s.artifacts, [artifact.id]: artifact } })),

  delegations: {},
  upsertDelegation: (parentSessionId, d) =>
    set((s) => {
      const current = s.delegations[parentSessionId] || [];
      const idx = current.findIndex((x) => x.delegation_id === d.delegation_id);
      const next =
        idx >= 0
          ? [
              ...current.slice(0, idx),
              { ...current[idx], ...d },
              ...current.slice(idx + 1),
            ]
          : [...current, d];
      return {
        delegations: { ...s.delegations, [parentSessionId]: next },
      };
    }),
  setDelegations: (parentSessionId, ds) =>
    set((s) => ({
      delegations: { ...s.delegations, [parentSessionId]: ds },
    })),

  showDelegations: localStorage.getItem("octopus_show_delegations") === "true",
  setShowDelegations: (v) => {
    if (v) localStorage.setItem("octopus_show_delegations", "true");
    else localStorage.removeItem("octopus_show_delegations");
    set({ showDelegations: v });
  },

  sidebarCollapsed: localStorage.getItem("octopus_sidebar_collapsed") === "true",
  setSidebarCollapsed: (v) => {
    if (v) localStorage.setItem("octopus_sidebar_collapsed", "true");
    else localStorage.removeItem("octopus_sidebar_collapsed");
    set({ sidebarCollapsed: v });
  },

  // Never persisted: a drawer that reopened itself on load would be a
  // wall between you and the app every time you launch it.
  sidebarOpen: false,
  setSidebarOpen: (v) => set({ sidebarOpen: v }),
  newSessionFor: null,
  requestNewSession: (agentId) =>
    set((s) => ({
      newSessionFor: { agentId, seq: (s.newSessionFor?.seq ?? 0) + 1 },
      sidebarOpen: true,
    })),
  dialog: null,
  openDialog: (dialog) => set(dialog ? { dialog, sidebarOpen: false } : { dialog: null }),
}));

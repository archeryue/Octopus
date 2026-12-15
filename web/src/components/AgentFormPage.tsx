import { useCallback, useEffect, useState } from "react";
import { useNarrow } from "../hooks/useNarrow";
import { IconArchive, IconPlus, IconTrash, IconUsers } from "@tabler/icons-react";
import { setAgentPinned } from "../api/agents";
import { fetchAgentConnectors, toggleAgentConnector } from "../api/connectors";
import { backendLabel } from "../lib/backends";
import { openAgentChat } from "../lib/openAgentChat";
import { pinnedInOrder } from "../lib/sidebarPins";
import {
  useSessionStore,
  type Agent,
  type PageTab,
  type SubagentDefinition,
  type AgentFormTab,
} from "../stores/sessionStore";
import { AgentSkillPage, AgentSkills } from "./AgentSkills";
import { EmojiPicker } from "./EmojiPicker";
import { ItemLibrary, type LibraryItem } from "./ItemLibrary";
import { PageHeader } from "./PageHeader";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

const API = `${window.location.origin}/api/agents`;

type Capability = Agent["capabilities"][number];

/** What an Agent may do through `octox` (octo-cli.md §8.2), in the order the
 *  server lists them. A new Agent can do all of it but write skills, make
 *  Agents or apps, and act for its person, which its person turns on
 *  (skills.md §2.2, octo-cli.md §8.10, §8.11); each is a switch. */
const CAPABILITIES: readonly { key: Capability; label: string; detail: string }[] = [
  { key: "bg", label: "Run background tasks", detail: "Long commands — tests, builds, installs — whose result comes back as a new turn." },
  { key: "schedule", label: "Schedule itself", detail: "Set its own recurring or one-off runs. Other Agents ask it to; they cannot schedule it." },
  { key: "delegate", label: "Ask other Agents", detail: "Hand work to another Agent and act on its reply." },
  {
    key: "ask",
    label: "Ask and tell you",
    detail:
      "Put a question in front of you as a form, your answer starting its next turn; and tell you on your devices when something can't wait.",
  },
  { key: "artifacts", label: "Publish artifacts", detail: "Show you files it made as cards, kept in your Artifacts app." },
  { key: "apps", label: "Use your apps", detail: "Link you to a page in an app, and run the tools apps offer." },
  { key: "skills", label: "Write its own skills", detail: "Keep how it does a task as a skill of its own. You see each change and can undo it." },
  { key: "create_agents", label: "Make Agents", detail: "Add an Agent to your account, able to do no more than this one. You see it as a card and can undo it." },
  { key: "create_apps", label: "Make applications", detail: "Add an app it wrote, or one built from a brief, to your Applications. You see it as a card and can undo it." },
  {
    key: "act_for_you",
    label: "Act for you in Octopus",
    detail:
      "Do anything you can do here — change Agents, their skills and settings, apps, schedules, connectors — but sign in, see a sign-in's secrets, invite people, let an outside app in, or answer for you. Give it only to an Agent you trust as you trust yourself.",
  },
];
/** What only you turn on (capabilities.py PERSON_GRANTED): a new Agent has
 *  everything else. */
const PERSON_GRANTED: ReadonlySet<Capability> = new Set<Capability>([
  "skills",
  "create_agents",
  "create_apps",
  "act_for_you",
]);
const NEW_AGENT_CAPABILITIES: Capability[] = CAPABILITIES.map((c) => c.key).filter((k) => !PERSON_GRANTED.has(k));

/** The Agents page — "Agents › All", "Agents › New Agent", "Agents › <name>".
 *
 * Two tabs. **All** lists every agent (sidebar-pins.md §6): the ones pinned
 * to the sidebar, the ones that aren't, and the archived — which is where
 * the old Archived tab went. **Create** (or **Edit**, with an agent open) is
 * the form that replaced the two-pane settings dialog, laid out the way the
 * console design lays it out: identity across the top, the system prompt as
 * the wide centrepiece, then engine / connectors / tool policy in a row of
 * equal-weight panels.
 */
export function AgentFormPage({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const agents = useSessionStore((s) => s.agents);
  const upsertAgent = useSessionStore((s) => s.upsertAgent);
  const removeAgent = useSessionStore((s) => s.removeAgent);
  const editingAgentId = useSessionStore((s) => s.editingAgentId);
  const agentSkill = useSessionStore((s) => s.agentSkill);
  const formTab = useSessionStore((s) => s.agentFormTab);
  const setFormTab = useSessionStore((s) => s.setAgentFormTab);
  const credentials = useSessionStore((s) => s.credentials);
  const installations = useSessionStore((s) => s.connectorInstallations);
  const availableBackends = useSessionStore((s) => s.availableBackends);
  const backendDisplay = useSessionStore((s) => s.backendDisplay);
  // Every backend the server knows, plus the agent's own even before that
  // answer arrives — the picker must always show what the agent is set to.
  const knownBackends = useSessionStore((s) => s.registeredBackends);
  const showChat = useSessionStore((s) => s.showChat);
  const openAgentForm = useSessionStore((s) => s.openAgentForm);
  const setActiveAgentId = useSessionStore((s) => s.setActiveAgentId);
  const tab = useSessionStore((s) => s.pageTab);
  const setTab = useSessionStore((s) => s.setPageTab);
  const sessions = useSessionStore((s) => s.sessions);

  const editing = agents.find((a) => a.id === editingAgentId) ?? null;

  const [archived, setArchived] = useState<Agent[]>([]);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [avatar, setAvatar] = useState("");
  const [systemPrompt, setSystemPrompt] = useState("");
  const [backend, setBackend] = useState("claude-code");
  // A conversation stays on the engine it was created with (harness-errors.md
  // §4.1): moving the agent changes its new conversations only. Said before
  // saving, so a conversation left behind is not mistaken for a moved one.
  const staying = editing
    ? sessions.filter(
        (s) =>
          s.agent_id === editing.id &&
          (s.backend || "claude-code") === (editing.backend || "claude-code") &&
          (editing.backend || "claude-code") !== backend
      ).length
    : 0;
  const registeredBackends = knownBackends.includes(backend)
    ? knownBackends
    : [...knownBackends, backend];
  const [credentialId, setCredentialId] = useState("");
  const [toolAllow, setToolAllow] = useState("");
  const [toolDeny, setToolDeny] = useState("");
  const [enabledConnectors, setEnabledConnectors] = useState<string[]>([]);
  // Sub-agents this agent brings with it (native-subagents.md §6). Empty is
  // the normal case: the CLI's own built-ins are always available.
  const [subagents, setSubagents] = useState<SubagentDefinition[]>([]);
  // Who may read whose work (ledger-and-agentboard.md §5). Both on: one
  // account, one picture.
  const [seesOthers, setSeesOthers] = useState(true);
  const [capabilities, setCapabilities] = useState<Capability[]>(NEW_AGENT_CAPABILITIES);
  const [shared, setShared] = useState(true);
  // Whether connected tools may read its past work (channels.md §6).
  const [channelsMayRead, setChannelsMayRead] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const headers = {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
  };

  // Seed the form from whichever agent we're editing (or blank for a draft).
  // Keyed on the id so switching agents from the sidebar refills it.
  useEffect(() => {
    setName(editing?.name ?? "");
    setDescription(editing?.description ?? "");
    setAvatar(editing?.avatar ?? "");
    setSystemPrompt(editing?.system_prompt ?? "");
    setBackend(editing?.backend ?? "claude-code");
    setCredentialId(editing?.credential_id ?? "");
    setToolAllow(editing?.tool_allow ?? "");
    setToolDeny(editing?.tool_deny ?? "");
    setSubagents(editing?.subagents ?? []);
    setSeesOthers(editing?.ledger_sees_others ?? true);
    setCapabilities(editing?.capabilities ?? NEW_AGENT_CAPABILITIES);
    setShared(editing?.ledger_shared ?? true);
    setChannelsMayRead(editing?.channels_may_read ?? true);
    setError(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editingAgentId]);

  useEffect(() => {
    if (!editing) {
      setEnabledConnectors([]);
      return;
    }
    fetchAgentConnectors(token, editing.id)
      .then(setEnabledConnectors)
      .catch(() => setEnabledConnectors([]));
  }, [token, editing]);

  const loadArchived = useCallback(async () => {
    try {
      const res = await fetch(`${API}?include_archived=true`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) return;
      const all = (await res.json()) as Agent[];
      setArchived(all.filter((a) => a.archived));
    } catch {
      // empty tab; the create flow is unaffected
    }
  }, [token]);

  useEffect(() => {
    loadArchived();
  }, [loadArchived]);

  const save = async () => {
    if (!name.trim() || busy) return;
    setBusy(true);
    setError(null);
    // The visit to the form this save belongs to; the user may have moved on
    // — or left and come back to this same form — before it answers.
    const savingFor = editingAgentId;
    const visit = useSessionStore.getState().agentFormSeq;
    const body = {
      name: name.trim(),
      description: description.trim(),
      avatar: avatar.trim() || null,
      system_prompt: systemPrompt,
      credential_id: credentialId || null,
      backend,
      tool_allow: toolAllow,
      tool_deny: toolDeny,
      // Unnamed rows are drafts the user never filled in, not definitions.
      subagents: subagents.filter((sa) => sa.name.trim()),
      ledger_sees_others: seesOthers,
      ledger_shared: shared,
      channels_may_read: channelsMayRead,
      // In the canonical order, whatever order they were switched in.
      capabilities: CAPABILITIES.map((c) => c.key).filter((c) => capabilities.includes(c)),
    };
    try {
      const res = await fetch(editing ? `${API}/${editing.id}` : API, {
        method: editing ? "PATCH" : "POST",
        headers,
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const detail = await res.json().catch(() => null);
        throw new Error(detail?.detail || `HTTP ${res.status}`);
      }
      const saved = (await res.json()) as Agent;
      upsertAgent(saved);
      // The new agent reaches every tab's sidebar by broadcast, which can be
      // before this answer does — so the user may already have clicked it and
      // opened another page. A save that lands after they moved on leaves
      // them where they are rather than pulling them back to the chat.
      const now = useSessionStore.getState();
      if (
        now.mainView !== "agent-form" ||
        now.editingAgentId !== savingFor ||
        now.agentFormSeq !== visit
      )
        return;
      // Select what you just made: the sidebar unfolds it, a new session
      // lands under it, and the account menu's "Agent settings" edits it.
      setActiveAgentId(saved.id);
      showChat();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to save agent");
    } finally {
      setBusy(false);
    }
  };

  // Archive from either tab: the form's header button archives the agent
  // being edited and leaves the page; the All tab's row button archives that
  // row and stays, so the row visibly moves to the Archived section.
  const archiveAgent = async (agent: Agent): Promise<boolean> => {
    if (agent.is_system) return false;
    if (!window.confirm(`Archive "${agent.name}"? You can restore it later.`))
      return false;
    const res = await fetch(`${API}/${agent.id}/archive`, {
      method: "POST",
      headers,
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => null);
      setError(detail?.detail || "Failed to archive agent");
      return false;
    }
    removeAgent(agent.id);
    loadArchived();
    return true;
  };

  const archive = async () => {
    if (editing && (await archiveAgent(editing))) showChat();
  };

  // Restoring stays on the All tab: the agent reappears under "In sidebar"
  // (the server pins what it restores), which is the confirmation.
  const restore = async (agent: Agent) => {
    setError(null);
    const res = await fetch(`${API}/${agent.id}/unarchive`, {
      method: "POST",
      headers,
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => null);
      setError(detail?.detail || "Failed to restore agent");
      return;
    }
    upsertAgent((await res.json()) as Agent);
    setArchived((cur) => cur.filter((a) => a.id !== agent.id));
  };

  const togglePin = async (agent: Agent, pinned: boolean) => {
    setError(null);
    try {
      upsertAgent((await setAgentPinned(token, agent.id, pinned)) as Agent);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to update the sidebar");
    }
  };

  const chat = async (agent: Agent) => {
    setError(null);
    try {
      await openAgentChat(agent.id);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to open a session");
    }
  };

  const toggleConnector = async (installationId: string, enabled: boolean) => {
    if (!editing) return;
    setEnabledConnectors((cur) =>
      enabled ? [...cur, installationId] : cur.filter((i) => i !== installationId)
    );
    try {
      await toggleAgentConnector(token, editing.id, installationId, enabled);
    } catch {
      setEnabledConnectors((cur) =>
        enabled ? cur.filter((i) => i !== installationId) : [...cur, installationId]
      );
    }
  };

  const backendCreds = credentials.filter((c) => c.backend === backend);

  // What each tab holds that differs from the saved Agent: one Save keeps all
  // three, so a tab says when it has something unsaved. Connectors and skills
  // are kept as they are switched, so they are never unsaved.
  const sameSet = (a: readonly string[], b: readonly string[]) =>
    a.length === b.length && a.every((x) => b.includes(x));
  const dirty: Partial<Record<AgentFormTab, boolean>> = editing
    ? {
        general:
          name !== (editing.name ?? "") ||
          description !== (editing.description ?? "") ||
          avatar !== (editing.avatar ?? "") ||
          systemPrompt !== (editing.system_prompt ?? "") ||
          backend !== (editing.backend ?? "claude-code") ||
          credentialId !== (editing.credential_id ?? ""),
        tools:
          !sameSet(capabilities, editing.capabilities ?? NEW_AGENT_CAPABILITIES) ||
          toolAllow !== (editing.tool_allow ?? "") ||
          toolDeny !== (editing.tool_deny ?? "") ||
          JSON.stringify(subagents) !== JSON.stringify(editing.subagents ?? []),
        sharing:
          seesOthers !== (editing.ledger_sees_others ?? true) ||
          shared !== (editing.ledger_shared ?? true) ||
          channelsMayRead !== (editing.channels_may_read ?? true),
      }
    : {};
  const narrow = useNarrow();

  // The tabs, and Archive for an Agent that may be archived: in the header at a
  // desk, at the top of the page on a phone.
  const headerExtras = (
    <>
      <TabSwitch
        tab={tab}
        setTab={setTab}
        allCount={agents.length + archived.length}
        formLabel={editing ? "Edit" : "Create"}
      />
      {tab === "form" && editing && !editing.is_system && (
        <button
          type="button"
          className="btn-agent-archive inline-flex min-h-9 items-center gap-1.5 text-[13.5px] text-gray-800 transition-colors hover:text-warn-foreground"
          onClick={archive}
        >
          <IconArchive size={15} />
          Archive agent
        </button>
      )}
    </>
  );

  // One of its skills, opened from its Skills section or a card: a page of the
  // Agent's config. The form stays mounted, so nothing typed into it is lost.
  if (editing && agentSkill?.agentId === editing.id && agentSkill.skill) {
    return <AgentSkillPage agentId={editing.id} skillId={agentSkill.skill} onToggleSidebar={onToggleSidebar} />;
  }

  return (
    <div className="agent-form-page agent-settings flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={[
          "Agents",
          tab === "all" ? "All" : editing ? editing.name : "New Agent",
        ]}
        onToggleSidebar={onToggleSidebar}
        actions={
          <>
            {/* On a phone the header keeps only Cancel and Save; the tabs and
                Archive are at the top of the page (interaction-review.md
                §2.15), or Save went off the screen. */}
            {!narrow && headerExtras}
            {tab === "form" && (
              <>
                <button
                  type="button"
                  className="btn-agent-cancel text-[13.5px] text-gray-800 transition-colors hover:text-gray-950"
                  onClick={showChat}
                >
                  Cancel
                </button>
                <Button
                  className="btn-agent-save"
                  size="sm"
                  onClick={save}
                  disabled={busy || !name.trim()}
                >
                  {editing ? "Save Agent" : "Create Agent"}
                </Button>
              </>
            )}
          </>
        }
      />

      <div className="page-body">
        <div className="mx-auto w-full max-w-4xl">
          {narrow && <div className="agent-form-phone-bar mb-4 flex flex-wrap items-center gap-3">{headerExtras}</div>}
          {error && (
            <div className="agent-form-error mb-4 rounded-lg border border-danger-border bg-danger-bg px-3.5 py-2.5 text-[13px] text-destructive">
              {error}
            </div>
          )}

          {tab === "all" ? (
            <AgentLibrary
              live={agents}
              archived={archived}
              sessionCount={(id) =>
                sessions.filter(
                  (x) => x.agent_id === id && x.origin !== "app"
                ).length
              }
              onTogglePin={togglePin}
              onChat={chat}
              onEdit={(a) => openAgentForm(a.id)}
              onArchive={archiveAgent}
              onRestore={restore}
            />
          ) : (
            <div className="space-y-6">
              <AgentFormTabs tab={formTab} onTab={setFormTab} dirty={dirty} canSkills={!!editing} />
              {formTab === "general" && (
                <>
              <div className="flex items-start gap-4">
                <div className="mt-7">
                  <EmojiPicker
                    value={avatar}
                    onChange={setAvatar}
                    fallback={(name.trim()[0] || "A").toUpperCase()}
                  />
                </div>
                <div className="grid flex-1 gap-4 md:grid-cols-2">
                  <div className="space-y-2">
                    <Label htmlFor="agent-name">Name</Label>
                    <Input
                      id="agent-name"
                      className="agent-name-input w-full"
                      value={name}
                      onChange={(e) => setName(e.target.value)}
                      disabled={!!editing?.is_system}
                      autoFocus={!editing}
                      aria-describedby="agent-name-help"
                    />
                    {/* Example text sits under a field, never in it, where it
                        read as the Agent's own (interaction-review.md §2.12). */}
                    <p id="agent-name-help" className="text-[12px] text-gray-700">
                      {editing?.is_system
                        ? `${editing.name}'s name is fixed: your other Agents and connected apps find it by it.`
                        : "e.g. sre-ops"}
                    </p>
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor="agent-role">What it is for</Label>
                    <Input
                      id="agent-role"
                      className="agent-role-input"
                      value={description}
                      onChange={(e) => setDescription(e.target.value)}
                      aria-describedby="agent-role-help"
                    />
                    <p id="agent-role-help" className="text-[12px] text-gray-700">
                      Your other Agents, and apps connected through a Channel, choose it by this.
                      e.g. “Production stability triage and release checks”
                    </p>
                  </div>
                </div>
              </div>

              <div className="space-y-2">
                <Label htmlFor="agent-prompt">Instructions</Label>
                <textarea
                  id="agent-prompt"
                  className="agent-prompt-input min-h-32 w-full rounded-xl border border-gray-400 bg-card px-4 py-3 text-[13.5px] leading-relaxed text-gray-900 outline-none transition-colors placeholder:text-gray-600 focus:border-primary focus:ring-[3px] focus:ring-primary/10"
                  value={systemPrompt}
                  onChange={(e) => setSystemPrompt(e.target.value)}
                  aria-describedby="agent-prompt-help"
                />
                <p id="agent-prompt-help" className="text-[12px] text-gray-700">
                  What it is told before every conversation. e.g. “You are a senior SRE. Gather
                  evidence first, then give a short read with what to do; ask before any change.”
                </p>
              </div>

                <div className="agent-engine max-w-3xl">
                <div className="space-y-2">
                  <Label>
                    Engine
                    <span className="ml-2 font-normal text-gray-700">
                      for new conversations
                    </span>
                  </Label>
                  <div
                    className={`agent-backend-select grid gap-3 ${
                      registeredBackends.length > 2 ? "grid-cols-3" : "grid-cols-2"
                    }`}
                    role="radiogroup"
                  >
                    {registeredBackends.map((b) => {
                      const picked = backend === b;
                      const usable = availableBackends.includes(b);
                      return (
                        <button
                          key={b}
                          type="button"
                          className={`agent-backend-option btn-agent-backend-${b} rounded-xl border px-4 py-3 text-left transition-colors ${
                            picked
                              ? "border-primary-200 bg-primary-50"
                              : "border-gray-400 hover:bg-gray-50"
                          } ${usable ? "" : "opacity-50"}`}
                          onClick={() => {
                            setBackend(b);
                            setCredentialId("");
                          }}
                          role="radio"
                          aria-checked={picked}
                          title={
                            usable
                              ? undefined
                              : `${backendLabel(backendDisplay, b)} is not installed here`
                          }
                        >
                          <span className="flex items-center gap-2">
                            <span
                              className={`inline-block size-1.5 rounded-full ${
                                usable ? "bg-success" : "bg-gray-500"
                              }`}
                            />
                            <span
                              className={`font-mono text-[12.5px] ${
                                picked ? "font-semibold text-primary" : "text-gray-900"
                              }`}
                            >
                              {backendLabel(backendDisplay, b)}
                            </span>
                          </span>
                        </button>
                      );
                    })}
                  </div>
                  <select
                    id="agent-credential"
                    className="agent-credential-select mt-1 h-9 w-full rounded-lg border border-gray-400 bg-card px-3 text-[13.5px] text-gray-900 outline-none transition-colors focus:border-primary focus:ring-[3px] focus:ring-primary/10"
                    value={credentialId}
                    onChange={(e) => setCredentialId(e.target.value)}
                    aria-label="Credential"
                  >
                    <option value="">Host default sign-in</option>
                    {backendCreds.map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.label}
                      </option>
                    ))}
                  </select>
                  <p className="text-[12px] text-gray-700">
                    Signed in on the Engines page. Its memory is the Agent's, and stays
                    when the engine changes.
                  </p>
                  {staying > 0 && editing && (
                    <p className="agent-engine-change-note rounded-lg border border-warn-border bg-warn-bg px-3 py-2 text-[12.5px] text-warn-foreground">
                      {staying === 1
                        ? "Its 1 existing conversation stays"
                        : `Its ${staying} existing conversations stay`}{" "}
                      on {backendLabel(backendDisplay, editing.backend || "claude-code")},
                      with the credential {staying === 1 ? "it runs" : "they run"} on now.
                      New conversations with {editing.name} use{" "}
                      {backendLabel(backendDisplay, backend)}.
                    </p>
                  )}
                </div>

                </div>
                </>
              )}
              {formTab === "skills" &&
                (editing ? (
                  <AgentSkills agentId={editing.id} />
                ) : (
                  <p className="text-[13px] text-gray-700">Its skills can be added once it is created.</p>
                ))}
              {formTab === "tools" && (
                <>
              <div className="space-y-2">
                <Label>
                  What this Agent can do
                </Label>
                <div className="agent-capabilities card grid divide-gray-300 md:grid-cols-2">
                  {CAPABILITIES.map((c) => (
                    <label
                      key={c.key}
                      className="flex cursor-pointer items-start gap-3 border-b border-gray-300 px-4 py-3"
                    >
                      <input
                        type="checkbox"
                        data-capability={c.key}
                        className="agent-capability mt-0.5 size-4 accent-[hsl(var(--primary-600))]"
                        checked={capabilities.includes(c.key)}
                        onChange={(e) =>
                          setCapabilities((now) =>
                            e.target.checked ? [...now, c.key] : now.filter((k) => k !== c.key)
                          )
                        }
                      />
                      <span>
                        <span className="block text-[13.5px] text-gray-900">{c.label}</span>
                        <span className="block text-[12px] text-gray-700">{c.detail}</span>
                      </span>
                    </label>
                  ))}
                </div>
                <p className="text-[12px] text-gray-700">
                  Reading — sessions, schedules, the Ledger — is always open to
                  it.
                </p>
              </div>

                <div className="space-y-2">
                  <Label>
                    Connectors
                    {!editing && (
                      <span className="ml-2 font-normal text-gray-700">
                        enable after creating
                      </span>
                    )}
                  </Label>
                  <div className="agent-connectors card divide-y divide-gray-300">
                    {installations.map((inst) => {
                      const on = enabledConnectors.includes(inst.id);
                      return (
                        <label
                          key={inst.id}
                          className={`flex cursor-pointer items-center gap-3 px-4 py-3 ${
                            editing ? "" : "cursor-not-allowed opacity-60"
                          }`}
                        >
                          <input
                            type="checkbox"
                            className="size-4 accent-[hsl(var(--primary-600))]"
                            checked={on}
                            disabled={!editing}
                            onChange={(e) =>
                              toggleConnector(inst.id, e.target.checked)
                            }
                          />
                          <span className="truncate text-[13.5px] text-gray-900">
                            {inst.label}
                          </span>
                          <span className="ml-auto font-mono text-[11px] text-gray-700">
                            {inst.kind}
                          </span>
                        </label>
                      );
                    })}
                    {installations.length === 0 && (
                      <p className="px-4 py-3 text-[13px] text-gray-700">
                        No connectors installed yet.
                      </p>
                    )}
                  </div>
                </div>
              <SubagentEditor value={subagents} onChange={setSubagents} />
              {/* Tool names are the engine's own, which a person rarely knows:
                  kept out of the way, and said what they are
                  (interaction-review.md §2.12). */}
              <details className="agent-tools-advanced group" open={!!(toolAllow.trim() || toolDeny.trim())}>
                <summary className="cursor-pointer text-[13.5px] font-medium text-gray-900">
                  Advanced: limit its tools
                </summary>
                <p className="mt-2 text-[12px] text-gray-700">
                  Tool names as its engine calls them, one per line — e.g. Bash, Read,
                  WebFetch. Leave both empty to allow every tool; a denied tool is denied
                  even if allowed.
                </p>
                <div className="mt-3 grid gap-6 md:grid-cols-2">
                <div className="space-y-2">
                  <Label htmlFor="agent-tool-allow">Allowed tools</Label>
                  <textarea
                    id="agent-tool-allow"
                    className="agent-tool-allow min-h-20 w-full rounded-xl border border-gray-400 bg-card px-4 py-3 font-mono text-[12.5px] text-gray-900 outline-none transition-colors placeholder:text-gray-600 focus:border-primary focus:ring-[3px] focus:ring-primary/10"
                    value={toolAllow}
                    onChange={(e) => setToolAllow(e.target.value)}
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="agent-tool-deny">Denied tools</Label>
                  <textarea
                    id="agent-tool-deny"
                    className="agent-tool-deny min-h-20 w-full rounded-xl border border-gray-400 bg-card px-4 py-3 font-mono text-[12.5px] text-gray-900 outline-none transition-colors placeholder:text-gray-600 focus:border-primary focus:ring-[3px] focus:ring-primary/10"
                    value={toolDeny}
                    onChange={(e) => setToolDeny(e.target.value)}
                  />
                </div>
                </div>
              </details>

                </>
              )}
              {formTab === "sharing" && (
                <>
              <div className="space-y-2">
                <Label>
                  Who reads whose work
                  <span className="ml-2 font-normal text-gray-700">
                    the Ledger, transcripts and schedules
                  </span>
                </Label>
                <div className="agent-ledger card divide-y divide-gray-300">
                  <label className="flex cursor-pointer items-start gap-3 px-4 py-3">
                    <input
                      type="checkbox"
                      className="agent-ledger-sees mt-0.5 size-4 accent-[hsl(var(--primary-600))]"
                      checked={seesOthers}
                      onChange={(e) => setSeesOthers(e.target.checked)}
                    />
                    <span>
                      <span className="block text-[13.5px] text-gray-900">
                        Sees other Agents' work
                      </span>
                      <span className="block text-[12px] text-gray-700">
                        Its sessions can read what other Agents are doing and
                        have done. Off keeps a focused Agent to its own work.
                      </span>
                    </span>
                  </label>
                  <label className="flex cursor-pointer items-start gap-3 px-4 py-3">
                    <input
                      type="checkbox"
                      className="agent-ledger-shared mt-0.5 size-4 accent-[hsl(var(--primary-600))]"
                      checked={shared}
                      onChange={(e) => setShared(e.target.checked)}
                    />
                    <span>
                      <span className="block text-[13.5px] text-gray-900">
                        Shares its work with other Agents
                      </span>
                      <span className="block text-[12px] text-gray-700">
                        Other Agents' sessions can read its sessions,
                        transcripts, schedules and background tasks. Off makes
                        it private to you.
                      </span>
                    </span>
                  </label>
                  <label className="flex cursor-pointer items-start gap-3 px-4 py-3">
                    <input
                      type="checkbox"
                      className="agent-channels-read mt-0.5 size-4 accent-[hsl(var(--primary-600))]"
                      checked={channelsMayRead}
                      onChange={(e) => setChannelsMayRead(e.target.checked)}
                    />
                    <span>
                      <span className="block text-[13.5px] text-gray-900">
                        Channels may read its work
                      </span>
                      <span className="block text-[12px] text-gray-700">
                        Claude, Gemini and other tools you connect can read its
                        past sessions. Off leaves them only the conversations
                        they started.
                      </span>
                    </span>
                  </label>
                </div>
              </div>

                </>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

/** Sub-agents an agent brings with it (native-subagents.md §6).
 *
 * These are handed to the CLI as session-scoped definitions, so they *add* to
 * the built-in ones (Explore, Plan, general-purpose) rather than replacing
 * them — which is why an empty list is the normal, fully-functional state and
 * the section says so rather than looking unfinished.
 */
function SubagentEditor({
  value,
  onChange,
}: {
  value: SubagentDefinition[];
  onChange: (next: SubagentDefinition[]) => void;
}) {
  const update = (i: number, patch: Partial<SubagentDefinition>) =>
    onChange(value.map((sa, n) => (n === i ? { ...sa, ...patch } : sa)));

  return (
    <div className="agent-subagents space-y-3">
      <div className="flex items-center justify-between">
        <Label>
          Sub-agents
          <span className="ml-2 font-normal text-gray-700">
            extra helpers this agent can hand work to, on top of the built-in
            ones
          </span>
        </Label>
        <button
          type="button"
          className="btn-subagent-add inline-flex items-center gap-1.5 rounded-lg border border-gray-400 px-2.5 py-1 text-[12.5px] text-gray-900 transition-colors hover:border-primary hover:text-primary"
          onClick={() =>
            onChange([...value, { name: "", description: "", prompt: "", model: null, tools: [] }])
          }
        >
          <IconPlus size={14} />
          Add
        </button>
      </div>

      {value.length === 0 ? (
        <p className="subagent-empty text-[12.5px] text-gray-700">
          None — this agent uses the harness's built-in sub-agents.
        </p>
      ) : (
        <div className="space-y-2.5">
          {value.map((sa, i) => (
            <div
              key={i}
              className="subagent-row space-y-2 rounded-xl border border-gray-400 bg-gray-50 p-3"
            >
              <div className="flex items-center gap-2">
                <input
                  className="subagent-name flex-1 rounded-lg border border-gray-400 bg-card px-3 py-1.5 font-mono text-[12.5px] text-gray-900 outline-none focus:border-primary"
                  value={sa.name}
                  onChange={(e) => update(i, { name: e.target.value })}
                  placeholder="name — how the model addresses it (e.g. reviewer)"
                />
                <button
                  type="button"
                  className="btn-subagent-remove inline-flex size-8 items-center justify-center rounded-lg text-gray-600 transition-colors hover:bg-danger-bg hover:text-destructive"
                  onClick={() => onChange(value.filter((_, n) => n !== i))}
                  aria-label={`Remove ${sa.name || "sub-agent"}`}
                >
                  <IconTrash size={14} />
                </button>
              </div>
              <input
                className="subagent-description w-full rounded-lg border border-gray-400 bg-card px-3 py-1.5 text-[12.5px] text-gray-900 outline-none focus:border-primary"
                value={sa.description ?? ""}
                onChange={(e) => update(i, { description: e.target.value })}
                placeholder="when to use it — the model reads this to decide"
              />
              <textarea
                className="subagent-prompt min-h-16 w-full rounded-lg border border-gray-400 bg-card px-3 py-2 text-[12.5px] text-gray-900 outline-none focus:border-primary"
                value={sa.prompt ?? ""}
                onChange={(e) => update(i, { prompt: e.target.value })}
                placeholder="its own system prompt"
              />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function TabSwitch({
  tab,
  setTab,
  allCount,
  formLabel,
}: {
  tab: PageTab;
  setTab: (t: PageTab) => void;
  allCount: number;
  formLabel: string;
}) {
  return (
    <div className="form-tabs flex items-center rounded-lg border border-gray-400 bg-gray-50 p-0.5">
      <button
        type="button"
        className={`btn-tab-all rounded-md px-3 py-1 text-[13px] transition-colors ${
          tab === "all"
            ? "bg-card font-semibold text-gray-950 shadow-sm"
            : "text-gray-800"
        }`}
        onClick={() => setTab("all")}
      >
        All{allCount > 0 ? ` ${allCount}` : ""}
      </button>
      <button
        type="button"
        className={`btn-tab-create rounded-md px-3 py-1 text-[13px] transition-colors ${
          tab === "form"
            ? "bg-card font-semibold text-gray-950 shadow-sm"
            : "text-gray-800"
        }`}
        onClick={() => setTab("form")}
      >
        {formLabel}
      </button>
    </div>
  );
}

/** The All tab: every agent, as `ItemLibrary` rows. */
function AgentLibrary({
  live,
  archived,
  sessionCount,
  onTogglePin,
  onChat,
  onEdit,
  onArchive,
  onRestore,
}: {
  live: Agent[];
  archived: Agent[];
  sessionCount: (id: string) => number;
  onTogglePin: (agent: Agent, pinned: boolean) => void;
  onChat: (agent: Agent) => void;
  onEdit: (agent: Agent) => void;
  onArchive: (agent: Agent) => void;
  onRestore: (agent: Agent) => void;
}) {
  const ordered = [
    ...pinnedInOrder(live),
    ...live.filter((a) => a.pinned === false),
    ...archived,
  ];
  const byId = new Map(ordered.map((a) => [a.id, a]));
  const items: LibraryItem[] = ordered.map((a) => {
    const count = a.archived ? 0 : sessionCount(a.id);
    return {
      id: a.id,
      name: a.name,
      description: a.description || "",
      icon: <span className="tile tile-plain">{a.avatar || "🐙"}</span>,
      meta: a.archived
        ? a.backend
        : `${a.backend} · ${count} session${count === 1 ? "" : "s"}`,
      pinned: a.pinned !== false,
      archived: !!a.archived,
      pinLocked: a.is_system,
    };
  });

  return (
    <ItemLibrary
      noun="agents"
      items={items}
      onTogglePin={(item, pinned) => onTogglePin(byId.get(item.id)!, pinned)}
      actions={(item) => {
        const agent = byId.get(item.id)!;
        if (item.archived) {
          return (
            <Button
              size="sm"
              variant="outline"
              className="btn-restore"
              onClick={() => onRestore(agent)}
            >
              Restore
            </Button>
          );
        }
        return (
          <>
            <Button
              size="sm"
              variant="outline"
              className="btn-library-chat"
              onClick={() => onChat(agent)}
            >
              Chat
            </Button>
            <Button
              size="sm"
              variant="ghost"
              className="btn-library-edit"
              onClick={() => onEdit(agent)}
            >
              Edit
            </Button>
            {!agent.is_system && (
              <button
                type="button"
                className="btn-library-archive inline-flex size-8 items-center justify-center rounded-lg text-gray-600 transition-colors hover:bg-warn-bg hover:text-warn-foreground"
                onClick={() => onArchive(agent)}
                title="Archive"
                aria-label={`Archive ${agent.name}`}
              >
                <IconArchive size={16} />
              </button>
            )}
          </>
        );
      }}
      empty={
        <>
          <IconUsers size={22} className="mx-auto mb-3 text-gray-600" />
          <p className="text-sm text-gray-900">No agents yet.</p>
        </>
      }
    />
  );
}

const FORM_TABS: { key: AgentFormTab; label: string }[] = [
  { key: "general", label: "General" },
  { key: "skills", label: "Skills" },
  { key: "tools", label: "Tools" },
  { key: "sharing", label: "Sharing" },
];

/** The four parts of an Agent's config (Archer, 2026-12-13): one long form
 * was nine sections to scroll through to find one. A dot marks a tab with
 * something unsaved; Save keeps every tab's at once. */
function AgentFormTabs({
  tab,
  onTab,
  dirty,
  canSkills,
}: {
  tab: AgentFormTab;
  onTab: (tab: AgentFormTab) => void;
  dirty: Partial<Record<AgentFormTab, boolean>>;
  /** A new Agent has no skills until it exists. */
  canSkills: boolean;
}) {
  return (
    <div
      className="agent-form-tabs -mx-1 flex gap-1 overflow-x-auto border-b border-gray-300 px-1"
      role="tablist"
      aria-label="Agent settings"
    >
      {FORM_TABS.map((t) => {
        const on = t.key === tab;
        const off = t.key === "skills" && !canSkills;
        return (
          <button
            key={t.key}
            type="button"
            role="tab"
            aria-selected={on}
            disabled={off}
            title={off ? "Create the Agent first" : undefined}
            className={`agent-form-tab agent-form-tab-${t.key} -mb-px inline-flex min-h-10 shrink-0 items-center gap-1.5 border-b-2 px-3 text-[13.5px] transition-colors ${
              on
                ? "border-primary font-semibold text-gray-950"
                : "border-transparent text-gray-700 hover:text-gray-950"
            } ${off ? "cursor-not-allowed opacity-50" : ""}`}
            onClick={() => onTab(t.key)}
          >
            {t.label}
            {dirty[t.key] && (
              <span className="unsaved-dot inline-block size-1.5 rounded-full bg-primary" aria-label="unsaved changes" />
            )}
          </button>
        );
      })}
    </div>
  );
}

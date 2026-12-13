/**
 * The Agents page — the Create/Edit form (create, edit, archive) and the All
 * tab (sidebar-pins.md §6): every agent by section, pin toggles, Chat, and
 * restore from the Archived section.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { AgentFormPage } from "./AgentFormPage";
import { useSessionStore, type Agent, type SessionInfo } from "../stores/sessionStore";

function agent(o: Partial<Agent> = {}): Agent {
  return {
    id: "ag1",
    name: "Octo",
    description: "",
    avatar: "🐙",
    system_prompt: "",
    model: null,
    credential_id: null,
    backend: "claude-code",
    capabilities: ["bg", "schedule", "delegate", "ask", "artifacts", "apps"],
    tool_allow: "",
    tool_deny: "",
    is_system: true,
    archived: false,
    pinned: true,
    pin_order: 1,
    ledger_sees_others: true,
    ledger_shared: true,
    channels_may_read: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    active_session_count: 0,
    ...o,
  } as Agent;
}

let fetchMock: ReturnType<typeof vi.fn>;

function mount(
  editingAgentId: string | null = null,
  agents: Agent[] = [agent()],
  pageTab: "all" | "form" = "form"
) {
  useSessionStore.setState({
    token: "tok",
    agents,
    sessions: [],
    editingAgentId,
    pageTab,
    agentFormTab: "general",
    credentials: [],
    connectorInstallations: [],
    availableBackends: ["claude-code", "codex"],
    mainView: "agent-form",
  });
  return render(<AgentFormPage onToggleSidebar={() => {}} />);
}

beforeEach(() => {
  fetchMock = vi.fn(async () => new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } }));
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("confirm", vi.fn(() => true));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("AgentFormPage", () => {
  it("says, before saving, that existing conversations stay on the old engine", () => {
    // harness-errors.md §4.1: Vera moved to Antigravity and her Codex
    // conversation looked moved too. The form now says what stays.
    const vera = agent({ id: "vera", name: "Vera", backend: "codex", is_system: false });
    mount("vera", [vera]);
    const conv = (id: string, backend: string, agent_id = "vera") =>
      ({ id, name: id, agent_id, backend, status: "idle" }) as SessionInfo;
    act(() => {
      useSessionStore.setState({
        registeredBackends: ["claude-code", "codex", "antigravity"],
        backendDisplay: { "claude-code": "Claude Code", codex: "Codex", antigravity: "Antigravity" },
        sessions: [conv("a", "codex"), conv("b", "codex"), conv("c", "claude-code"), conv("d", "codex", "other")],
      });
    });
    expect(document.querySelector(".agent-engine-change-note")).toBeNull();

    fireEvent.click(document.querySelector(".btn-agent-backend-antigravity")!);
    const note = document.querySelector(".agent-engine-change-note")!;
    expect(note).toHaveTextContent("Its 2 existing conversations stay on Codex");
    expect(note).toHaveTextContent("New conversations with Vera use Antigravity");

    fireEvent.click(document.querySelector(".btn-agent-backend-codex")!);
    expect(document.querySelector(".agent-engine-change-note")).toBeNull();
  });

  it("POSTs a new agent and returns to chat", async () => {
    fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) =>
      init?.method === "POST"
        ? new Response(JSON.stringify(agent({ id: "ag2", name: "sre-ops", is_system: false })), {
            status: 201,
            headers: { "Content-Type": "application/json" },
          })
        : new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } })
    );
    mount(null);
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "sre-ops" } });
    fireEvent.click(screen.getByRole("button", { name: "Create Agent" }));

    await waitFor(() => expect(useSessionStore.getState().mainView).toBe("chat"));
    expect(useSessionStore.getState().agents.some((a) => a.id === "ag2")).toBe(true);
  });

  it("leaves the user where they went if they moved on before the save answered", async () => {
    // The created agent reaches the sidebar by broadcast, which can beat the
    // POST's own answer; the user clicks it and opens its settings meanwhile.
    let answer!: (r: Response) => void;
    fetchMock.mockImplementation((_url: unknown, init?: RequestInit) =>
      init?.method === "POST"
        ? new Promise<Response>((resolve) => (answer = resolve))
        : Promise.resolve(new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } }))
    );
    mount(null);
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "sre-ops" } });
    fireEvent.click(screen.getByRole("button", { name: "Create Agent" }));
    await waitFor(() => expect(answer).toBeTypeOf("function"));

    const made = agent({ id: "ag2", name: "sre-ops", is_system: false });
    act(() => {
      useSessionStore.getState().upsertAgent(made);
      useSessionStore.getState().openAgentForm("ag2");
    });
    await act(async () =>
      answer(new Response(JSON.stringify(made), { status: 201, headers: { "Content-Type": "application/json" } }))
    );

    await waitFor(() => expect(screen.getByRole("button", { name: "Save Agent" })).toBeTruthy());
    expect(useSessionStore.getState().mainView).toBe("agent-form");
    expect(useSessionStore.getState().editingAgentId).toBe("ag2");
  });

  it("seeds the three reading settings and sends what they say", async () => {
    const existing = agent({ id: "ag7", name: "Health", is_system: false, ledger_shared: false });
    fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) =>
      init?.method === "PATCH"
        ? new Response(JSON.stringify(existing), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          })
        : new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } })
    );
    mount("ag7", [existing]);
    fireEvent.click(screen.getByRole("tab", { name: "Sharing" }));
    const sees = screen.getByRole("checkbox", { name: /Sees other Agents' work/ }) as HTMLInputElement;
    const shares = screen.getByRole("checkbox", {
      name: /Shares its work with other Agents/,
    }) as HTMLInputElement;
    expect(sees.checked).toBe(true);
    expect(shares.checked).toBe(false);

    const channels = screen.getByRole("checkbox", {
      name: /Channels may read its work/,
    }) as HTMLInputElement;
    expect(channels.checked).toBe(true);

    fireEvent.click(sees);
    fireEvent.click(channels);
    fireEvent.click(screen.getByRole("button", { name: "Save Agent" }));
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(
        ([u, i]) => String(u).endsWith("/ag7") && (i as RequestInit)?.method === "PATCH"
      );
      expect(call).toBeTruthy();
      const body = JSON.parse(String((call![1] as RequestInit).body));
      expect(body).toMatchObject({
        ledger_sees_others: false,
        ledger_shared: false,
        channels_may_read: false,
      });
    });
  });

  it("creates an Agent that can do everything through octox but write skills, unless switched", async () => {
    fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) =>
      init?.method === "POST"
        ? new Response(JSON.stringify(agent({ id: "ag2", name: "n", is_system: false })), {
            status: 201,
            headers: { "Content-Type": "application/json" },
          })
        : new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } })
    );
    mount(null);
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "n" } });
    fireEvent.click(screen.getByRole("tab", { name: "Tools" }));
    const boxes = screen.getAllByRole("checkbox").filter((b) => b.hasAttribute("data-capability"));
    expect(boxes.map((b) => b.getAttribute("data-capability"))).toEqual([
      "bg", "schedule", "delegate", "ask", "artifacts", "apps", "skills", "create_agents", "create_apps",
      "act_for_you",
    ]);
    // Writing skills, making Agents or apps, and acting for its person are its
    // person's to turn on (skills.md §2.2, octo-cli.md §8.10, §8.11).
    expect(boxes.map((b) => (b as HTMLInputElement).checked)).toEqual([
      true, true, true, true, true, true, false, false, false, false,
    ]);
    fireEvent.click(screen.getByRole("checkbox", { name: /Schedule itself/ }));
    fireEvent.click(screen.getByRole("button", { name: "Create Agent" }));
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([, i]) => (i as RequestInit)?.method === "POST");
      expect(call).toBeTruthy();
      const body = JSON.parse(String((call![1] as RequestInit).body));
      expect(body.capabilities).toEqual(["bg", "delegate", "ask", "artifacts", "apps"]);
      expect(body).not.toHaveProperty("mcp_servers");
    });
  });

  it("seeds an Agent's capabilities and sends them in order, whatever order they were switched", async () => {
    const existing = agent({ id: "ag8", name: "Quiet", is_system: false, capabilities: ["ask"] });
    fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) =>
      init?.method === "PATCH"
        ? new Response(JSON.stringify(existing), { status: 200, headers: { "Content-Type": "application/json" } })
        : new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } })
    );
    mount("ag8", [existing]);
    fireEvent.click(screen.getByRole("tab", { name: "Tools" }));
    const on = (label: RegExp) => (screen.getByRole("checkbox", { name: label }) as HTMLInputElement).checked;
    expect(on(/Ask you questions/)).toBe(true);
    expect(on(/Run background tasks/)).toBe(false);
    fireEvent.click(screen.getByRole("checkbox", { name: /Use your apps/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /Run background tasks/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save Agent" }));
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(
        ([u, i]) => String(u).endsWith("/ag8") && (i as RequestInit)?.method === "PATCH"
      );
      expect(call).toBeTruthy();
      expect(JSON.parse(String((call![1] as RequestInit).body)).capabilities).toEqual(["bg", "ask", "apps"]);
    });
  });

  it("stays on the form when it was reopened for the same agent before the save answered", async () => {
    // e2e agents.spec: save, then the account menu's "Agent settings" at once.
    // Same page, same agent — but a new visit, which a late save must not end.
    const existing = agent({ id: "ag9", name: "Vera", is_system: false, system_prompt: "first" });
    let answer!: (r: Response) => void;
    fetchMock.mockImplementation((_url: unknown, init?: RequestInit) =>
      init?.method === "PATCH"
        ? new Promise<Response>((resolve) => (answer = resolve))
        : Promise.resolve(new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } }))
    );
    mount("ag9", [existing]);
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "second" } });
    fireEvent.click(screen.getByRole("button", { name: "Save Agent" }));
    await waitFor(() => expect(answer).toBeTypeOf("function"));

    act(() => useSessionStore.getState().openAgentForm("ag9"));
    await act(async () =>
      answer(
        new Response(JSON.stringify({ ...existing, system_prompt: "second" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      )
    );

    await waitFor(() =>
      expect(useSessionStore.getState().agents.find((a) => a.id === "ag9")?.system_prompt).toBe("second")
    );
    expect(useSessionStore.getState().mainView).toBe("agent-form");
    expect((screen.getByLabelText("Instructions") as HTMLTextAreaElement).value).toBe("second");
  });

  it("still returns to the chat when nobody reopened the form", async () => {
    const existing = agent({ id: "ag9", name: "Vera", is_system: false });
    fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) =>
      init?.method === "PATCH"
        ? new Response(JSON.stringify(existing), { status: 200, headers: { "Content-Type": "application/json" } })
        : new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } })
    );
    mount("ag9", [existing]);
    fireEvent.click(screen.getByRole("button", { name: "Save Agent" }));
    await waitFor(() => expect(useSessionStore.getState().mainView).toBe("chat"));
  });

  it("seeds the form when editing and PATCHes on save", async () => {
    const existing = agent({ id: "ag9", name: "Vera", is_system: false, system_prompt: "review code" });
    fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) =>
      init?.method === "PATCH"
        ? new Response(JSON.stringify({ ...existing, description: "reviewer" }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          })
        : new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } })
    );
    mount("ag9", [existing]);
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Vera");
    expect((screen.getByLabelText("Instructions") as HTMLTextAreaElement).value).toBe(
      "review code"
    );

    fireEvent.change(screen.getByLabelText("What it is for"), {
      target: { value: "reviewer" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save Agent" }));
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(
          ([u, i]) => String(u).endsWith("/ag9") && (i as RequestInit)?.method === "PATCH"
        )
      ).toBe(true)
    );
  });

  it("won't offer Archive on the protected system agent", () => {
    // Scoped by class, not by name: the Archived *tab* also says "Archive…".
    const { container } = mount("ag1", [agent()]);
    expect(container.querySelector(".btn-agent-archive")).toBeNull();
  });

  it("archives an ordinary agent and drops it from the sidebar", async () => {
    const vera = agent({ id: "ag9", name: "Vera", is_system: false });
    const { container } = mount("ag9", [vera]);
    fireEvent.click(container.querySelector(".btn-agent-archive")!);
    await waitFor(() =>
      expect(useSessionStore.getState().agents.some((a) => a.id === "ag9")).toBe(false)
    );
    expect(
      fetchMock.mock.calls.some(([u]) => String(u).endsWith("/ag9/archive"))
    ).toBe(true);
  });

  it("lists every agent on the All tab, by section", async () => {
    const retired = agent({ id: "ag8", name: "Retired", is_system: false, archived: true });
    fetchMock.mockImplementation(async (url: unknown) =>
      String(url).includes("include_archived=true")
        ? json([agent(), retired])
        : json([])
    );
    const { container } = mount(null, [
      agent(),
      agent({ id: "ag2", name: "Vera", is_system: false, pinned: false, pin_order: 2 }),
      agent({ id: "ag3", name: "Scout", is_system: false, pin_order: 3 }),
    ], "all");

    await waitFor(() => expect(screen.getByText("Retired")).toBeTruthy());
    const names = (section: string) =>
      [...container.querySelectorAll(`.library-${section} .library-name`)].map(
        (n) => n.textContent
      );
    expect(names("pinned")).toEqual(["Octo", "Scout"]);
    expect(names("unpinned")).toEqual(["Vera"]);
    expect(names("archived")).toEqual(["Retired"]);
    // The tab counts live and archived together.
    expect(screen.getByText("All 4")).toBeTruthy();
  });

  it("filters by name and description", () => {
    const { container } = mount(null, [
      agent(),
      agent({ id: "ag2", name: "Vera", description: "code reviewer", is_system: false }),
    ], "all");
    fireEvent.change(screen.getByLabelText("Filter agents"), {
      target: { value: "review" },
    });
    expect(
      [...container.querySelectorAll(".library-name")].map((n) => n.textContent)
    ).toEqual(["Vera"]);
  });

  it("pins and unpins from the All tab; the Default Agent stays pinned", async () => {
    const vera = agent({ id: "ag2", name: "Vera", is_system: false, pinned: false });
    fetchMock.mockImplementation(async (url: unknown) =>
      String(url).endsWith("/ag2/pin")
        ? json({ ...vera, pinned: true, pin_order: 2 })
        : json([])
    );
    mount(null, [agent(), vera], "all");

    expect(screen.getByLabelText("Octo is always in the sidebar")).toBeTruthy();
    expect(screen.queryByLabelText("Unpin Octo from the sidebar")).toBeNull();

    fireEvent.click(screen.getByLabelText("Pin Vera to the sidebar"));
    await waitFor(() =>
      expect(
        useSessionStore.getState().agents.find((a) => a.id === "ag2")?.pinned
      ).toBe(true)
    );
  });

  it("Chat opens the agent's latest session", async () => {
    const vera = agent({ id: "ag2", name: "Vera", is_system: false, pinned: false });
    mount(null, [agent(), vera], "all");
    act(() =>
      useSessionStore.setState({
        sessions: [
          session({ id: "old", agent_id: "ag2", created_at: "2026-01-01T00:00:00Z" }),
          session({ id: "new", agent_id: "ag2", created_at: "2026-02-01T00:00:00Z" }),
          // An application's conversation is not the user's chat.
          session({ id: "app", agent_id: "ag2", origin: "app", created_at: "2026-03-01T00:00:00Z" }),
        ],
      })
    );
    fireEvent.click(
      screen.getAllByRole("button", { name: "Chat" })[1]
    );
    await waitFor(() => expect(useSessionStore.getState().activeSessionId).toBe("new"));
    expect(useSessionStore.getState().mainView).toBe("chat");
  });

  it("Chat starts a session when the agent has none", async () => {
    const vera = agent({ id: "ag2", name: "Vera", is_system: false });
    fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) =>
      String(url).endsWith("/api/agents/ag2/sessions") && init?.method === "POST"
        ? json(session({ id: "fresh", agent_id: "ag2" }), 201)
        : json([])
    );
    mount(null, [agent(), vera], "all");
    fireEvent.click(screen.getAllByRole("button", { name: "Chat" })[1]);
    await waitFor(() => expect(useSessionStore.getState().activeSessionId).toBe("fresh"));
    expect(useSessionStore.getState().sessions.some((s) => s.id === "fresh")).toBe(true);
  });

  it("archives from a row and keeps the page open", async () => {
    const vera = agent({ id: "ag2", name: "Vera", is_system: false });
    const { container } = mount(null, [agent(), vera], "all");
    fireEvent.click(screen.getByLabelText("Archive Vera"));
    await waitFor(() =>
      expect(useSessionStore.getState().agents.some((a) => a.id === "ag2")).toBe(false)
    );
    expect(useSessionStore.getState().mainView).toBe("agent-form");
    expect(container.querySelector(".library-archived")).toBeNull(); // the mock archive is empty
    expect(screen.queryByLabelText("Archive Octo")).toBeNull();
  });

  it("restores an archived agent and it comes back pinned", async () => {
    const retired = agent({ id: "ag8", name: "Retired", is_system: false, archived: true });
    fetchMock.mockImplementation(async (url: unknown) => {
      if (String(url).includes("/unarchive"))
        return json({ ...retired, archived: false, pinned: true, pin_order: 2 });
      if (String(url).includes("include_archived=true")) return json([agent(), retired]);
      return json([]);
    });
    const { container } = mount(null, [agent()], "all");
    await waitFor(() => expect(screen.getByText("Retired")).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() =>
      expect(useSessionStore.getState().agents.some((a) => a.id === "ag8")).toBe(true)
    );
    // It stays on the All tab and moves to "In sidebar".
    expect(useSessionStore.getState().pageTab).toBe("all");
    await waitFor(() =>
      expect(
        [...container.querySelectorAll(".library-pinned .library-name")].map(
          (n) => n.textContent
        )
      ).toEqual(["Octo", "Retired"])
    );
  });

  it("surfaces a name clash when restoring", async () => {
    const retired = agent({ id: "ag8", name: "Scout", is_system: false, archived: true });
    fetchMock.mockImplementation(async (url: unknown) => {
      if (String(url).includes("/unarchive"))
        return json({ detail: "An agent named 'Scout' already exists" }, 400);
      if (String(url).includes("include_archived=true")) return json([retired]);
      return json([]);
    });
    mount(null, [agent()], "all");
    await waitFor(() => expect(screen.getByText("Scout")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(screen.getByText(/already exists/)).toBeTruthy());
  });

  it("names the second tab Edit while an agent is open", () => {
    mount("ag1", [agent()]);
    expect(screen.getByRole("button", { name: "Edit" })).toBeTruthy();
    cleanup();
    mount(null, [agent()]);
    expect(screen.getByRole("button", { name: "Create" })).toBeTruthy();
  });
});

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function session(o: Partial<SessionInfo> = {}): SessionInfo {
  return {
    id: "s1",
    name: "Session",
    working_dir: "/tmp",
    status: "idle",
    created_at: "2026-01-01T00:00:00Z",
    origin: "user",
    agent_id: "ag1",
    ...o,
  } as SessionInfo;
}

describe("an Agent's form in plain words (interaction-review.md §2.7, §2.12)", () => {
  it("keeps example text out of the fields, says why Octo's name is fixed, and puts tool lists under Advanced", () => {
    mount("ag1", [agent({ is_system: true })]);
    for (const field of ["Name", "What it is for", "Instructions"]) {
      expect((screen.getByLabelText(field) as HTMLInputElement).placeholder).toBe("");
    }
    expect(document.getElementById("agent-name-help")?.textContent).toBe(
      "Octo's name is fixed: your other Agents and connected apps find it by it."
    );
    expect(document.getElementById("agent-prompt-help")?.textContent).toMatch(
      /^What it is told before every conversation\. e\.g\./
    );
    // No wiring words: the fields' API names and the transport are not labels.
    expect(document.body.textContent).not.toMatch(/system_prompt|tool_policy|through octox/);
    fireEvent.click(screen.getByRole("tab", { name: "Tools" }));
    expect(document.body.textContent).not.toMatch(/system_prompt|tool_policy|through octox/);
    const advanced = document.querySelector("details.agent-tools-advanced") as HTMLDetailsElement;
    expect(advanced.open).toBe(false);
    expect(advanced.contains(screen.getByLabelText("Allowed tools"))).toBe(true);
    expect(advanced.contains(screen.getByLabelText("Denied tools"))).toBe(true);
  });

  it("a new Agent's name has an example under it, not in it", () => {
    mount(null, [agent({ is_system: true })]);
    expect((screen.getByLabelText("Name") as HTMLInputElement).placeholder).toBe("");
    expect(document.getElementById("agent-name-help")?.textContent).toBe("e.g. sre-ops");
  });
});

describe("an Agent's config in tabs (Archer, 2026-12-13)", () => {
  beforeEach(() => useSessionStore.setState({ agentFormTab: "general" }));

  it("has General, Skills, Tools and Sharing, each holding its own sections", () => {
    const existing = agent({ id: "ag3", name: "Vera", is_system: false });
    mount("ag3", [existing]);
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["General", "Skills", "Tools", "Sharing"]);
    // General: who it is, what it is told, its engine.
    expect(screen.getByLabelText("Instructions")).toBeTruthy();
    expect(document.querySelector(".agent-backend-select")).toBeTruthy();
    expect(document.querySelector(".agent-capabilities")).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "Tools" }));
    expect(document.querySelector(".agent-capabilities")).toBeTruthy();
    expect(document.querySelector(".agent-connectors")).toBeTruthy();
    expect(document.querySelector("details.agent-tools-advanced")).toBeTruthy();
    expect(screen.queryByLabelText("Instructions")).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "Sharing" }));
    expect(screen.getByRole("checkbox", { name: /Channels may read its work/ })).toBeTruthy();
    fireEvent.click(screen.getByRole("tab", { name: "Skills" }));
    expect(screen.getByTestId("agent-skills")).toBeTruthy();
  });

  it("marks a tab with something unsaved, and keeps it across tabs for one Save", async () => {
    const existing = agent({ id: "ag4", name: "Quiet", is_system: false });
    fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) =>
      init?.method === "PATCH"
        ? new Response(JSON.stringify({ ...existing, system_prompt: "new words", ledger_shared: false }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          })
        : new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } })
    );
    mount("ag4", [existing]);
    const tab = (name: string) => screen.getByRole("tab", { name: new RegExp(`^${name}`) });
    expect(document.querySelector(".unsaved-dot")).toBeNull();
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "new words" } });
    expect(tab("General").querySelector(".unsaved-dot")).toBeTruthy();
    fireEvent.click(tab("Sharing"));
    fireEvent.click(screen.getByRole("checkbox", { name: /Shares its work with other Agents/ }));
    expect(tab("Sharing").querySelector(".unsaved-dot")).toBeTruthy();
    expect(tab("Tools").querySelector(".unsaved-dot")).toBeNull();
    // Both go with one Save.
    fireEvent.click(screen.getByRole("button", { name: "Save Agent" }));
    await waitFor(() => {
      const patch = fetchMock.mock.calls.find(([, i]) => (i as RequestInit)?.method === "PATCH");
      expect(patch).toBeTruthy();
      expect(JSON.parse(String((patch![1] as RequestInit).body))).toMatchObject({
        system_prompt: "new words",
        ledger_shared: false,
      });
    });
  });

  it("a new Agent has no Skills tab to open yet", () => {
    mount(null);
    const skills = screen.getByRole("tab", { name: "Skills" }) as HTMLButtonElement;
    expect(skills.disabled).toBe(true);
    expect(skills.title).toBe("Create the Agent first");
  });

  it("a card's Open goes straight to Skills, and back from a skill lands there", () => {
    const existing = agent({ id: "ag5", name: "Weber", is_system: false });
    mount("ag5", [existing]);
    act(() => useSessionStore.getState().openAgentSkill("ag5", null));
    expect(useSessionStore.getState().agentFormTab).toBe("skills");
    // Config from the row's menu starts at General.
    act(() => useSessionStore.getState().openAgentForm("ag5"));
    expect(useSessionStore.getState().agentFormTab).toBe("general");
  });
});

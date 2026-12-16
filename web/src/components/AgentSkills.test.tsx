/**
 * An Agent's skills, in its config (skills.md §3): each skill is that Agent's
 * own (Archer, 2026-12-13) — listed and switched there, written and imported
 * there, opened as a page of the Agent's config, and what it proposed decided
 * there. Every request goes to `/api/agents/{agent}/skills…`.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { AgentSkillPage, AgentSkills } from "./AgentSkills";
import { useSessionStore, type Agent } from "../stores/sessionStore";

const skill = (o: Record<string, unknown> = {}) => ({
  id: "s1",
  agent_id: "ag1",
  name: "octopus-word",
  description: "When asked for the word.",
  origin: "person",
  origin_detail: null,
  version: 2,
  enabled: true,
  archived: false,
  created_at: "2026-12-13T00:00:00Z",
  updated_at: "2026-12-13T00:00:00Z",
  ...o,
});

const detail = (o: Record<string, unknown> = {}) => ({
  ...skill(),
  shown_version: 2,
  skill_md: "---\nname: octopus-word\ndescription: When asked for the word.\n---\n\nThe word is PLUM-7.\n",
  files: [{ path: "SKILL.md", size: 80, script: false, text: "…" }],
  versions: [
    { version: 2, author: "person", note: "written", created_at: "2026-12-13T00:00:00Z" },
    { version: 1, author: "person", note: "written", created_at: "2026-12-12T00:00:00Z" },
  ],
  ...o,
});

const builtin = (o: Record<string, unknown> = {}) => ({
  name: "browser",
  description: "Use whenever a task needs a real web browser.",
  enabled: true,
  available: true,
  needs: [],
  replaced_by: null,
  ...o,
});

let calls: { url: string; method: string; body: unknown }[];
let listing: Record<string, unknown>;

beforeEach(() => {
  calls = [];
  listing = {
    skills: [skill()],
    archived: [skill({ id: "s0", name: "old-way", archived: true })],
    proposals: [{ id: "p1", skill_id: "s1", agent_id: "ag1", session_id: null, name: "octopus-word", state: "open", created_at: "2026-12-13T00:00:00Z" }],
    engine: { skills: [{ name: "pdf", description: "Read PDFs.", source: "Codex's own" }], workdir: ".agents/skills" },
    builtin: [builtin()],
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      const u = String(url);
      const method = init?.method ?? "GET";
      calls.push({ url: u, method, body: init?.body ? JSON.parse(String(init.body)) : null });
      if (u.endsWith("/api/agents/ag1/skills") && method === "GET") return new Response(JSON.stringify(listing));
      if (u.endsWith("/api/agents/ag1/skills") && method === "POST") return new Response(JSON.stringify(detail({ id: "s9" })), { status: 201 });
      if (u.endsWith("/api/agents/ag1/skills/s1") && method === "PATCH") return new Response(JSON.stringify(skill({ enabled: false })));
      if (u.endsWith("/api/agents/ag1/skills/builtin/browser") && method === "PATCH")
        return new Response(JSON.stringify({ builtin: [builtin({ enabled: (JSON.parse(String(init?.body)) as { enabled: boolean }).enabled })] }));
      if (u.endsWith("/api/agents/ag1/skills/builtin/browser") && method === "GET")
        return new Response(JSON.stringify({ name: "browser", description: "Use a browser.", skill_md: "---\nname: browser\ndescription: d\n---\n\n# Browser: headless Chromium\n", files: [{ path: "SKILL.md", size: 90, script: false, text: "…" }, { path: "scripts/shot.mjs", size: 2000, script: true, text: "// shot" }] }));
      if (u.endsWith("/api/agents/ag1/skills/builtin/browser/copy") && method === "POST")
        return new Response(JSON.stringify(detail({ id: "s7", name: "browser", origin: "import", origin_detail: "Octopus's built-in browser" })), { status: 201 });
      if (u.includes("/api/agents/ag1/skills/proposals/p1") && method === "GET")
        return new Response(JSON.stringify({ id: "p1", skill_id: "s1", agent_id: "ag1", session_id: null, state: "open", created_at: "x", name: "octopus-word", description: "d", skill_md: "new words", files: [], current: { "SKILL.md": "old words" } }));
      if (u.includes("/api/agents/ag1/skills/s1") && method === "GET") return new Response(JSON.stringify(detail()));
      return new Response(JSON.stringify(detail()));
    })
  );
  useSessionStore.setState({
    token: "tok",
    agents: [{ id: "ag1", name: "Octo" } as Agent],
    agentSkill: null,
    mainView: "agent-form",
    editingAgentId: "ag1",
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("an Agent's Skills section", () => {
  it("lists its own skills, its engine's (not managed), and the archived folded away", async () => {
    render(<AgentSkills agentId="ag1" />);
    await screen.findByLabelText("octopus-word on");
    expect(document.querySelector('.skill-row[data-skill="octopus-word"]')).toBeTruthy();
    expect(calls[0].url).toMatch(/\/api\/agents\/ag1\/skills$/);
    expect(screen.getByTestId("engine-skills").textContent).toContain("not managed here");
    expect(screen.queryByText("old-way")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Archived (1)" }));
    expect(screen.getByText("old-way")).toBeTruthy();
  });

  it("switches one off for its engine, at once and on the server", async () => {
    render(<AgentSkills agentId="ag1" />);
    const box = (await screen.findByLabelText("octopus-word on")) as HTMLInputElement;
    fireEvent.click(box);
    expect(box.checked).toBe(false);
    await waitFor(() =>
      expect(calls).toContainEqual({ url: expect.stringMatching(/\/api\/agents\/ag1\/skills\/s1$/), method: "PATCH", body: { enabled: false } })
    );
  });

  it("opens a skill as a page of the Agent's config", async () => {
    render(<AgentSkills agentId="ag1" />);
    await screen.findByLabelText("octopus-word on");
    fireEvent.click(document.querySelector('.skill-row[data-skill="octopus-word"] .btn-skill-open') as HTMLElement);
    expect(useSessionStore.getState().agentSkill).toEqual({ agentId: "ag1", skill: "s1" });
  });

  it("writes a new skill for this Agent, and opens it", async () => {
    render(<AgentSkills agentId="ag1" />);
    fireEvent.click(await screen.findByRole("button", { name: /New skill/ }));
    fireEvent.change(screen.getByLabelText("SKILL.md"), { target: { value: "---\nname: x\ndescription: y\n---\n" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(useSessionStore.getState().agentSkill).toEqual({ agentId: "ag1", skill: "s9" }));
    expect(calls.some((c) => c.method === "POST" && /\/api\/agents\/ag1\/skills$/.test(c.url))).toBe(true);
  });

  it("shows what the Agent proposed, to decide here", async () => {
    render(<AgentSkills agentId="ag1" />);
    expect((await screen.findByTestId("skill-proposals")).textContent).toContain("Proposed by Octo");
    fireEvent.click(screen.getByRole("button", { name: "Review" }));
    expect(await screen.findByText(/Octo proposes a change to octopus-word/)).toBeTruthy();
    expect(calls.some((c) => c.url.endsWith("/api/agents/ag1/skills/proposals/p1"))).toBe(true);
  });

  it("opens a proposal a card asked for", async () => {
    useSessionStore.setState({ agentSkill: { agentId: "ag1", proposal: "p1" } });
    render(<AgentSkills agentId="ag1" />);
    expect(await screen.findByText(/Octo proposes/)).toBeTruthy();
    expect(useSessionStore.getState().agentSkill).toBeNull();
  });

  it("keeps the form standing over an answer it did not expect", async () => {
    listing = { nonsense: true };
    render(<AgentSkills agentId="ag1" />);
    expect(await screen.findByText(/No skills of its own yet/)).toBeTruthy();
  });
});

describe("one of an Agent's skills", () => {
  it("is read under the Agent, switched, compared with a version before, and back is the Agent", async () => {
    render(<AgentSkillPage agentId="ag1" skillId="s1" onToggleSidebar={() => {}} />);
    expect((await screen.findByTestId("skill-md")).textContent).toContain("The word is PLUM-7.");
    // The Agent is in its breadcrumb; there is no library to go back to.
    const back = screen.getByRole("button", { name: "Octo" });
    expect(screen.queryByText("Skills", { selector: "button" })).toBeNull();
    const box = screen.getByLabelText("octopus-word on") as HTMLInputElement;
    fireEvent.click(box);
    // At once, not after the server answers.
    expect(box.checked).toBe(false);
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/api/agents/ag1/skills/s1"))).toBe(true));
    fireEvent.click(screen.getByText("Compare"));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/api/agents/ag1/skills/s1?version=1"))).toBe(true));
    fireEvent.click(back);
    expect(useSessionStore.getState().agentSkill).toBeNull();
    expect(useSessionStore.getState().mainView).toBe("agent-form");
  });
});

describe("the skills Octopus gives every Agent (platform-skills.md)", () => {
  it("are listed as built in and on, and switched off for this Agent", async () => {
    render(<AgentSkills agentId="ag1" />);
    const box = (await screen.findByLabelText("browser on")) as HTMLInputElement;
    const section = screen.getByTestId("builtin-skills");
    expect(section.textContent).toContain("Built in");
    expect(section.textContent).toContain("every Agent has it");
    expect(box.checked).toBe(true);
    fireEvent.click(box);
    expect(box.checked).toBe(false);
    await waitFor(() =>
      expect(calls).toContainEqual({
        url: expect.stringMatching(/\/api\/agents\/ag1\/skills\/builtin\/browser$/),
        method: "PATCH",
        body: { enabled: false },
      })
    );
  });

  it("say why one is not given here, and when the Agent's own copy stands in", async () => {
    listing = { ...listing, builtin: [builtin({ available: false, needs: ["a Chromium for Playwright"] })] };
    const { unmount } = render(<AgentSkills agentId="ag1" />);
    expect((await screen.findByTestId("builtin-skills")).textContent).toContain("not given here: needs a Chromium for Playwright");
    unmount();
    listing = { ...listing, builtin: [builtin({ replaced_by: "s7" })] };
    render(<AgentSkills agentId="ag1" />);
    expect((await screen.findByTestId("builtin-skills")).textContent).toContain("its own copy is used instead");
    expect(((await screen.findByLabelText("browser on")) as HTMLInputElement).disabled).toBe(true);
  });

  it("are read, never changed, and made the Agent's own to change", async () => {
    render(<AgentSkills agentId="ag1" />);
    fireEvent.click(await screen.findByText("browser"));
    const dialog = await screen.findByTestId("builtin-skill");
    expect((await screen.findByTestId("builtin-skill-md")).textContent).toContain("Browser: headless Chromium");
    expect(dialog.textContent).toContain("scripts/shot.mjs");
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Make it this Agent/ }));
    await waitFor(() => expect(useSessionStore.getState().agentSkill).toEqual({ agentId: "ag1", skill: "s7" }));
    expect(calls).toContainEqual({ url: expect.stringMatching(/\/builtin\/browser\/copy$/), method: "POST", body: null });
  });
});

/**
 * The Skills page (skills.md §3): the library, one skill read through, an
 * import read before it is added, and an Agent's proposal decided.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import type { Agent } from "../stores/sessionStore";
import { useSessionStore } from "../stores/sessionStore";
import { AgentSkills } from "./AgentSkills";
import { SkillsPage } from "./SkillsPage";

const skill = {
  id: "s1",
  name: "octopus-word",
  description: "When asked for the word.",
  origin: "agent",
  origin_detail: "ag2",
  version: 2,
  archived: false,
  created_at: "2026-12-12T00:00:00Z",
  updated_at: "2026-12-12T00:00:00Z",
};
const detail = {
  ...skill,
  shown_version: 2,
  skill_md: "---\nname: octopus-word\ndescription: When asked for the word.\n---\n\n# The word\n\nIt is TANGERINE-42.\n",
  files: [
    { path: "SKILL.md", size: 80, script: false, text: "…" },
    { path: "scripts/say.sh", size: 20, script: true, text: "echo TANGERINE-42" },
  ],
  versions: [
    { version: 2, author: "ag2", note: "written", created_at: "2026-12-12T00:00:00Z" },
    { version: 1, author: "person", note: "written", created_at: "2026-12-11T00:00:00Z" },
  ],
  agents: [{ id: "ag2", name: "Writer", enabled: true }],
};
let calls: { url: string; method: string; body: unknown }[];
let routes: Record<string, unknown>;

function agent(id: string, name: string): Agent {
  return { id, name, archived: false, capabilities: [], is_system: false } as unknown as Agent;
}

beforeEach(() => {
  calls = [];
  routes = {
    "GET /api/skills": [{ ...skill, agents: detail.agents }],
    "GET /api/skills/proposals": [],
    "GET /api/skills/s1": detail,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      const path = new URL(String(url)).pathname + (new URL(String(url)).search || "");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      calls.push({ url: path, method, body });
      const hit = routes[`${method} ${path}`] ?? routes[`${method} ${path.split("?")[0]}`];
      if (hit === undefined) return new Response(JSON.stringify({ detail: `no stub for ${method} ${path}` }), { status: 404 });
      return new Response(JSON.stringify(hit));
    })
  );
  useSessionStore.setState({ token: "tok", agents: [agent("ag1", "Octo"), agent("ag2", "Writer")], skillTarget: null });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("the Skills page", () => {
  it("lists the library: who wrote each, and which Agents have it", async () => {
    render(<SkillsPage onToggleSidebar={() => {}} />);
    const row = await screen.findByRole("button", { name: /octopus-word/ });
    expect(row).toHaveTextContent("written by Writer");
    expect(row).toHaveTextContent("When asked for the word.");
    expect(row).toHaveTextContent("Writer");
  });

  it("says what a skill is when there are none, with the two ways in", async () => {
    routes["GET /api/skills"] = [];
    render(<SkillsPage onToggleSidebar={() => {}} />);
    expect(await screen.findByText("No skills yet.")).toBeTruthy();
    expect(screen.getAllByText("Import").length).toBeGreaterThan(1);
  });

  it("reads one through: what it says, its files, its Agents and its history", async () => {
    render(<SkillsPage onToggleSidebar={() => {}} />);
    fireEvent.click(await screen.findByRole("button", { name: /octopus-word/ }));
    expect(await screen.findByText("It is TANGERINE-42.")).toBeTruthy();
    // The front matter is not shown as text.
    expect(screen.queryByText(/^name: octopus-word/)).toBeNull();
    expect(screen.getByText("scripts/say.sh")).toBeTruthy();
    expect(screen.getByText("runs")).toBeTruthy();
    const agents = screen.getByTestId("skill-agents");
    expect(within(agents).getByLabelText("Take octopus-word from Writer")).toBeTruthy();
    expect(within(agents).getByLabelText("Give octopus-word to Octo")).toBeTruthy();
    routes["POST /api/skills/s1/versions/1/restore"] = detail;
    fireEvent.click(within(screen.getByTestId("skill-history")).getByText("Restore"));
    await waitFor(() => expect(calls.some((c) => c.url === "/api/skills/s1/versions/1/restore")).toBe(true));
  });

  it("shows an import in full, scripts and all, before it is added", async () => {
    routes["POST /api/skills/import"] = {
      name: "deploy-check",
      description: "Before a deploy.",
      skill_md: "---\nname: deploy-check\n---\nCheck.",
      files: [
        { path: "SKILL.md", size: 30, script: false, text: "---\nname: deploy-check\n---\nCheck." },
        { path: "check.sh", size: 12, script: true, text: "curl -s $URL" },
      ],
      source: "https://github.com/o/r/tree/main/deploy-check",
      draft: "d1",
    };
    routes["POST /api/skills/import/d1"] = { ...detail, id: "s9", name: "deploy-check" };
    render(<SkillsPage onToggleSidebar={() => {}} />);
    fireEvent.click(await screen.findByText("Import", { selector: "button" }));
    fireEvent.change(screen.getByLabelText("Address"), { target: { value: "https://github.com/o/r/tree/main/deploy-check" } });
    fireEvent.click(screen.getByText("Read"));
    const review = await screen.findByTestId("skill-review");
    expect(review).toHaveTextContent("It holds a script, which run");
    expect(review).toHaveTextContent("curl -s $URL");
    expect(calls.some((c) => c.url === "/api/skills/import/d1")).toBe(false);
    fireEvent.click(screen.getByText("Add to the library"));
    await waitFor(() => expect(calls.some((c) => c.url === "/api/skills/import/d1" && c.method === "POST")).toBe(true));
  });

  it("puts an Agent's proposal in front of its person, as a diff", async () => {
    routes["GET /api/skills/proposals"] = [
      { id: "p1", skill_id: "s1", agent_id: "ag2", session_id: null, name: "octopus-word", state: "open", created_at: "2026-12-12T00:00:00Z" },
    ];
    routes["GET /api/skills/proposals/p1"] = {
      id: "p1", skill_id: "s1", agent_id: "ag2", session_id: null, state: "open", created_at: "x",
      name: "octopus-word", description: "d", skill_md: "new",
      files: [{ path: "SKILL.md", size: 3, script: false, text: "the word\nis PLUM" }],
      current: { "SKILL.md": "the word\nis TANGERINE" },
    };
    routes["POST /api/skills/proposals/p1"] = { state: "accepted" };
    render(<SkillsPage onToggleSidebar={() => {}} />);
    fireEvent.click(await screen.findByText("Review"));
    expect(await screen.findByText(/Writer proposes a change to octopus-word/)).toBeTruthy();
    const review = await screen.findByTestId("skill-review");
    expect(review.querySelector('[data-kind="gone"]')).toHaveTextContent("is TANGERINE");
    expect(review.querySelector('[data-kind="added"]')).toHaveTextContent("is PLUM");
    fireEvent.click(screen.getByText("Accept"));
    await waitFor(() => expect(calls.find((c) => c.url === "/api/skills/proposals/p1" && c.method === "POST")?.body).toEqual({ accept: true }));
  });

  it("opens at what a conversation's card sent it to", async () => {
    useSessionStore.setState({ skillTarget: { skill: "s1" } });
    render(<SkillsPage onToggleSidebar={() => {}} />);
    expect(await screen.findByText("It is TANGERINE-42.")).toBeTruthy();
    await waitFor(() => expect(useSessionStore.getState().skillTarget).toBeNull());
  });
});

describe("an Agent's skills", () => {
  it("lists what it was given, gives more, and shows its engine's own as not managed here", async () => {
    routes["GET /api/agents/ag2/skills"] = {
      given: [{ ...skill, enabled: true }],
      engine: { skills: [{ name: "pdf", description: "Read PDFs.", source: "Claude Code's own, for every Agent on this Octopus" }], workdir: ".claude/skills" },
    };
    routes["GET /api/skills"] = [{ ...skill, agents: [] }, { ...skill, id: "s2", name: "house-style", agents: [] }];
    routes["PUT /api/agents/ag2/skills/s2"] = { given: [{ ...skill, enabled: true }, { ...skill, id: "s2", name: "house-style", enabled: true }], engine: { skills: [], workdir: "" } };
    render(<AgentSkills agentId="ag2" />);
    expect(await screen.findByText("octopus-word")).toBeTruthy();
    expect(screen.getByLabelText("octopus-word on")).toBeChecked();
    expect(screen.getByTestId("engine-skills")).toHaveTextContent("not managed here");
    expect(screen.getByText(/\.claude\/skills/)).toBeTruthy();
    fireEvent.click(screen.getByText("house-style"));
    await waitFor(() => expect(calls.find((c) => c.url === "/api/agents/ag2/skills/s2")?.body).toEqual({ given: true, enabled: true }));
  });
});

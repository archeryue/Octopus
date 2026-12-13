/** Typed fetch wrappers for /api/skills and an Agent's skills (skills.md §3). */

const API = window.location.origin;

export interface SkillInfo {
  id: string;
  name: string;
  description: string;
  origin: "person" | "agent" | "import";
  /** The Agent's id that wrote it, or the address it was imported from. */
  origin_detail: string | null;
  version: number;
  archived: boolean;
  created_at: string;
  updated_at: string;
}

export interface SkillAgent {
  id: string;
  name: string;
  enabled: boolean;
}

export interface SkillListed extends SkillInfo {
  agents: SkillAgent[];
}

export interface SkillFile {
  path: string;
  size: number;
  script: boolean;
  /** Its text, when it is text. */
  text: string | null;
}

export interface SkillVersion {
  version: number;
  /** "person", or the Agent's id. */
  author: string;
  note: string | null;
  created_at: string;
}

export interface SkillDetail extends SkillInfo {
  shown_version: number;
  skill_md: string;
  files: SkillFile[];
  versions: SkillVersion[];
  agents: SkillAgent[];
}

/** What is read before a skill from outside, or an Agent's proposal, is added. */
export interface SkillReview {
  name: string;
  description: string;
  skill_md: string;
  files: SkillFile[];
  source?: string;
  draft?: string;
}

export interface SkillProposal {
  id: string;
  skill_id: string | null;
  agent_id: string;
  session_id: string | null;
  name: string;
  state: "open" | "accepted" | "declined";
  created_at: string;
}

export interface SkillProposalDetail extends SkillReview {
  id: string;
  skill_id: string | null;
  agent_id: string;
  session_id: string | null;
  state: SkillProposal["state"];
  created_at: string;
  /** The skill as it is now, path by path, for a change. */
  current: Record<string, string | null> | null;
}

export interface GivenSkill extends SkillInfo {
  enabled: boolean;
}

export interface EngineSkill {
  name: string;
  description: string;
  source: string;
}

export interface AgentSkills {
  given: GivenSkill[];
  engine: { skills: EngineSkill[]; workdir: string };
}

export class SkillRequestError extends Error {
  readonly status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function call<T>(token: string, path: string, method = "GET", body?: unknown): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API}${path}`, {
      method,
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new SkillRequestError("Could not reach Octopus. Try again.", 0);
  }
  if (!res.ok) {
    const detail = (await res.json().catch(() => null))?.detail;
    throw new SkillRequestError(
      typeof detail === "string" && detail ? detail : `That did not work (HTTP ${res.status}).`,
      res.status
    );
  }
  return (await res.json()) as T;
}

const at = (id: string) => encodeURIComponent(id);

export const listSkills = (token: string, archived = false) =>
  call<SkillListed[]>(token, `/api/skills${archived ? "?archived=true" : ""}`);

export const readSkill = (token: string, id: string, version?: number) =>
  call<SkillDetail>(token, `/api/skills/${at(id)}${version ? `?version=${version}` : ""}`);

/** A skill's files, `{path: text}`, SKILL.md among them. */
export const createSkill = (token: string, files: Record<string, string>) =>
  call<SkillDetail>(token, "/api/skills", "POST", { files });

export const saveSkill = (token: string, id: string, files: Record<string, string>) =>
  call<SkillDetail>(token, `/api/skills/${at(id)}`, "PUT", { files });

export const restoreSkill = (token: string, id: string, version: number) =>
  call<SkillDetail>(token, `/api/skills/${at(id)}/versions/${version}/restore`, "POST");

export const archiveSkill = (token: string, id: string) =>
  call<SkillInfo>(token, `/api/skills/${at(id)}/archive`, "POST");

export const unarchiveSkill = (token: string, id: string) =>
  call<SkillInfo>(token, `/api/skills/${at(id)}/unarchive`, "POST");

export const previewImport = (token: string, url: string) =>
  call<SkillReview>(token, "/api/skills/import", "POST", { url });

export async function previewUpload(token: string, file: File): Promise<SkillReview> {
  const form = new FormData();
  form.append("file", file);
  let res: Response;
  try {
    res = await fetch(`${API}/api/skills/import/upload`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
      body: form,
    });
  } catch {
    throw new SkillRequestError("Could not reach Octopus. Try again.", 0);
  }
  if (!res.ok) {
    const detail = (await res.json().catch(() => null))?.detail;
    throw new SkillRequestError(typeof detail === "string" ? detail : `HTTP ${res.status}`, res.status);
  }
  return (await res.json()) as SkillReview;
}

export const addImport = (token: string, draft: string) =>
  call<SkillDetail>(token, `/api/skills/import/${at(draft)}`, "POST");

export const listProposals = (token: string) => call<SkillProposal[]>(token, "/api/skills/proposals");

export const readProposal = (token: string, id: string) =>
  call<SkillProposalDetail>(token, `/api/skills/proposals/${at(id)}`);

export const decideProposal = (token: string, id: string, accept: boolean) =>
  call<{ state: string; skill?: SkillInfo }>(token, `/api/skills/proposals/${at(id)}`, "POST", { accept });

export const agentSkills = (token: string, agentId: string) =>
  call<AgentSkills>(token, `/api/agents/${at(agentId)}/skills`);

export const giveSkill = (token: string, agentId: string, skillId: string, given: boolean, enabled = true) =>
  call<AgentSkills>(token, `/api/agents/${at(agentId)}/skills/${at(skillId)}`, "PUT", { given, enabled });

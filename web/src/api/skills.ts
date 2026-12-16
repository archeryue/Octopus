/** Typed fetch wrappers for an Agent's skills (skills.md §3): each skill is one
 * Agent's, managed in that Agent's config (Archer, 2026-12-13), so every route
 * is under `/api/agents/{agent}/skills`. */

const API = window.location.origin;

export interface SkillInfo {
  id: string;
  /** The Agent whose skill it is. */
  agent_id: string;
  name: string;
  description: string;
  origin: "person" | "agent" | "import";
  /** The Agent's id that wrote it, or the address it was imported from. */
  origin_detail: string | null;
  version: number;
  /** Off: kept with the Agent, not given to its engine. */
  enabled: boolean;
  archived: boolean;
  created_at: string;
  updated_at: string;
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

export interface EngineSkill {
  name: string;
  description: string;
  source: string;
}

/** A skill Octopus gives every Agent (platform-skills.md), as this Agent has it. */
export interface BuiltinSkill {
  name: string;
  description: string;
  /** On for every Agent until its person switches it off for one. */
  enabled: boolean;
  /** Whether the machine this Agent's turns run on has what it needs. */
  available: boolean;
  /** What that machine lacks, said for a person. */
  needs: string[];
  /** The Agent's own skill of the same name, which stands in for it. */
  replaced_by: string | null;
}

export interface BuiltinSkillDetail {
  name: string;
  description: string;
  skill_md: string;
  files: SkillFile[];
}

/** Everything an Agent's config shows of its skills. */
export interface AgentSkills {
  skills: SkillInfo[];
  /** The skills Octopus gives every Agent. */
  builtin: BuiltinSkill[];
  archived: SkillInfo[];
  /** What the Agent proposed for its skills, open for its person to decide. */
  proposals: SkillProposal[];
  /** The skills its engine has of its own: shown, not managed (§2.3). */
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
const of = (agentId: string) => `/api/agents/${at(agentId)}/skills`;

export const agentSkills = (token: string, agentId: string) => call<AgentSkills>(token, of(agentId));

export const readSkill = (token: string, agentId: string, id: string, version?: number) =>
  call<SkillDetail>(token, `${of(agentId)}/${at(id)}${version ? `?version=${version}` : ""}`);

/** A skill's files, `{path: text}`, SKILL.md among them. */
export const createSkill = (token: string, agentId: string, files: Record<string, string>) =>
  call<SkillDetail>(token, of(agentId), "POST", { files });

export const saveSkill = (token: string, agentId: string, id: string, files: Record<string, string>) =>
  call<SkillDetail>(token, `${of(agentId)}/${at(id)}`, "PUT", { files });

/** On or off for its Agent. */
export const switchSkill = (token: string, agentId: string, id: string, enabled: boolean) =>
  call<SkillInfo>(token, `${of(agentId)}/${at(id)}`, "PATCH", { enabled });

export const restoreSkill = (token: string, agentId: string, id: string, version: number) =>
  call<SkillDetail>(token, `${of(agentId)}/${at(id)}/versions/${version}/restore`, "POST");

export const archiveSkill = (token: string, agentId: string, id: string) =>
  call<SkillInfo>(token, `${of(agentId)}/${at(id)}/archive`, "POST");

export const unarchiveSkill = (token: string, agentId: string, id: string) =>
  call<SkillInfo>(token, `${of(agentId)}/${at(id)}/unarchive`, "POST");

export const previewImport = (token: string, agentId: string, url: string) =>
  call<SkillReview>(token, `${of(agentId)}/import`, "POST", { url });

export async function previewUpload(token: string, agentId: string, file: File): Promise<SkillReview> {
  const form = new FormData();
  form.append("file", file);
  let res: Response;
  try {
    res = await fetch(`${API}${of(agentId)}/import/upload`, {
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

export const addImport = (token: string, agentId: string, draft: string) =>
  call<SkillDetail>(token, `${of(agentId)}/import/${at(draft)}`, "POST");

export const readProposal = (token: string, agentId: string, id: string) =>
  call<SkillProposalDetail>(token, `${of(agentId)}/proposals/${at(id)}`);

export const decideProposal = (token: string, agentId: string, id: string, accept: boolean) =>
  call<{ state: string; skill?: SkillInfo }>(token, `${of(agentId)}/proposals/${at(id)}`, "POST", { accept });

export const readBuiltinSkill = (token: string, agentId: string, name: string) =>
  call<BuiltinSkillDetail>(token, `${of(agentId)}/builtin/${at(name)}`);

/** On or off for this Agent. */
export const switchBuiltinSkill = (token: string, agentId: string, name: string, enabled: boolean) =>
  call<{ builtin: BuiltinSkill[] }>(token, `${of(agentId)}/builtin/${at(name)}`, "PATCH", { enabled });

/** The built-in skill as this Agent's own, to change. */
export const copyBuiltinSkill = (token: string, agentId: string, name: string) =>
  call<SkillDetail>(token, `${of(agentId)}/builtin/${at(name)}/copy`, "POST");

/**
 * The Skills page (skills.md §3): the account's library — what each skill is,
 * which Agents have it, who wrote it and when — and everything a person does
 * with one: read it, write or edit it, import one through a review, give it to
 * Agents or turn it off, look back through its versions and restore one, and
 * decide what an Agent proposed.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { IconAlertTriangle, IconBook2, IconFileCode, IconPlus, IconUpload } from "@tabler/icons-react";

import {
  addImport,
  archiveSkill,
  createSkill,
  decideProposal,
  giveSkill,
  listProposals,
  listSkills,
  previewImport,
  previewUpload,
  readProposal,
  readSkill,
  restoreSkill,
  saveSkill,
  unarchiveSkill,
  type SkillDetail,
  type SkillListed,
  type SkillProposal,
  type SkillProposalDetail,
  type SkillReview,
} from "../api/skills";
import { formatWhen } from "../lib/formatWhen";
import { lineDiff } from "../lib/lineDiff";
import { refreshSkills } from "../lib/refreshSkills";
import { cn } from "../lib/utils";
import { useSessionStore } from "../stores/sessionStore";
import { PageHeader } from "./PageHeader";
import { Button } from "./ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "./ui/dialog";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

const TEMPLATE = `---
name: my-skill
description: What this skill is for, and when an Agent should use it.
---

# My skill

The steps, in order. Name any file of this skill an Agent should read.
`;

type Open =
  | { what: "edit"; skill: SkillDetail | null }
  | { what: "import" }
  | { what: "proposal"; id: string };

export function SkillsPage({ onToggleSidebar }: { onToggleSidebar: () => void }) {
  const token = useSessionStore((s) => s.token);
  const agents = useSessionStore((s) => s.agents);
  const [archived, setArchived] = useState(false);
  const [skills, setSkills] = useState<SkillListed[]>([]);
  const [proposals, setProposals] = useState<SkillProposal[]>([]);
  // A card in a conversation may send the page to one skill or proposal.
  const target = useSessionStore((s) => s.skillTarget);
  const [selected, setSelected] = useState<string | null>(target?.skill ?? null);
  // Moved on by every save, so the skill's page reads it again.
  const [revision, setRevision] = useState(0);
  const [open, setOpen] = useState<Open | null>(target?.proposal ? { what: "proposal", id: target.proposal } : null);
  useEffect(() => {
    if (target) useSessionStore.getState().openSkills(null);
  }, [target]);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    if (!token) return;
    try {
      setSkills(await listSkills(token, archived));
      setProposals(await listProposals(token));
      setError("");
      void refreshSkills();
    } catch (e) {
      setError(e instanceof Error ? e.message : "The skills could not be loaded.");
    }
  }, [token, archived]);

  useEffect(() => {
    if (!token) return;
    let live = true;
    Promise.all([listSkills(token, archived), listProposals(token)])
      .then(([s, p]) => {
        if (!live) return;
        setSkills(s);
        setProposals(p);
        setError("");
        void refreshSkills();
      })
      .catch((e: unknown) => live && setError(e instanceof Error ? e.message : "The skills could not be loaded."));
    return () => {
      live = false;
    };
  }, [token, archived]);

  const agentName = useCallback(
    (id: string | null) => agents.find((a) => a.id === id)?.name ?? "an Agent",
    [agents]
  );

  if (selected) {
    return (
      <SkillView
        key={`${selected}:${revision}`}
        id={selected}
        agentName={agentName}
        onBack={() => {
          setSelected(null);
          void load();
        }}
        onEdit={(skill) => setOpen({ what: "edit", skill })}
        onToggleSidebar={onToggleSidebar}
        dialog={
          <SkillDialogs
            open={open}
            onClose={() => setOpen(null)}
            onSaved={(id) => {
              setOpen(null);
              setSelected(id);
              setRevision((r) => r + 1);
            }}
            agentName={agentName}
          />
        }
      />
    );
  }

  return (
    <div className="skills-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={["Skills"]}
        meta={String(skills.length)}
        onToggleSidebar={onToggleSidebar}
        actions={
          <>
            <Button size="sm" variant="outline" className="btn-skill-import" onClick={() => setOpen({ what: "import" })}>
              <IconUpload size={15} /> Import
            </Button>
            <Button size="sm" className="btn-skill-new" onClick={() => setOpen({ what: "edit", skill: null })}>
              <IconPlus size={15} /> New skill
            </Button>
          </>
        }
      />
      <div className="page-body">
        {error && (
          <p role="alert" className="mb-4 text-sm text-destructive">
            {error}
          </p>
        )}
        {proposals.length > 0 && (
          <div className="skill-proposals card mb-4 px-4 py-3" data-testid="skill-proposals">
            <p className="text-[13.5px] font-semibold text-gray-950">Proposed by your Agents</p>
            <ul className="mt-2 flex flex-col gap-1.5">
              {proposals.map((p) => (
                <li key={p.id} className="flex items-center gap-3 text-[13px]">
                  <span className="min-w-0 flex-1 truncate">
                    <span className="font-mono">{p.name}</span>
                    <span className="text-muted-foreground">
                      {" "}
                      · {p.skill_id ? "a change" : "a new skill"} from {agentName(p.agent_id)} · {formatWhen(p.created_at)}
                    </span>
                  </span>
                  <Button size="sm" variant="outline" onClick={() => setOpen({ what: "proposal", id: p.id })}>
                    Review
                  </Button>
                </li>
              ))}
            </ul>
          </div>
        )}
        <div className="mb-4 flex gap-1.5" role="tablist" aria-label="Which skills">
          {(["Library", "Archived"] as const).map((label) => {
            const on = (label === "Archived") === archived;
            return (
              <button
                key={label}
                type="button"
                role="tab"
                aria-selected={on}
                className={cn(
                  "rounded-full px-3 py-1 text-[13px]",
                  on ? "bg-primary-50 font-semibold text-gray-950" : "text-gray-700 hover:bg-gray-100"
                )}
                onClick={() => setArchived(label === "Archived")}
              >
                {label}
              </button>
            );
          })}
        </div>
        {skills.length === 0 ? (
          <div className="skills-empty card px-6 py-12 text-center">
            <IconBook2 size={22} className="mx-auto mb-3 text-gray-600" />
            <p className="text-sm text-gray-900">
              {archived ? "No archived skills." : "No skills yet."}
            </p>
            {!archived && (
              <>
                <p className="mx-auto mt-1.5 max-w-md text-[13px] text-gray-700">
                  A skill is instructions for a task, given to the Agents that should know it. Write one, or
                  import one someone published.
                </p>
                <div className="mt-4 flex justify-center gap-2">
                  <Button size="sm" variant="outline" onClick={() => setOpen({ what: "import" })}>
                    Import
                  </Button>
                  <Button size="sm" onClick={() => setOpen({ what: "edit", skill: null })}>
                    New skill
                  </Button>
                </div>
              </>
            )}
          </div>
        ) : (
          <ul className="skills-list flex flex-col gap-2.5">
            {skills.map((s) => (
              <li key={s.id}>
                <button
                  type="button"
                  className="skill-row card flex w-full flex-col gap-1 px-4 py-3 text-left transition-colors hover:border-primary/60"
                  data-skill={s.name}
                  onClick={() => setSelected(s.id)}
                >
                  <span className="flex items-center gap-2">
                    <span className="font-mono text-[13.5px] font-semibold text-gray-950">{s.name}</span>
                    <span className="pill pill-neutral">v{s.version}</span>
                    <span className="ml-auto text-[12px] text-muted-foreground">{origin(s, agentName)}</span>
                  </span>
                  <span className="line-clamp-2 text-[13px] text-gray-800">{s.description}</span>
                  <span className="text-[12px] text-muted-foreground">
                    {s.agents.length === 0
                      ? "Not given to any Agent"
                      : s.agents.map((a) => (a.enabled ? a.name : `${a.name} (off)`)).join(", ")}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
      <SkillDialogs
        open={open}
        onClose={() => setOpen(null)}
        onSaved={(id) => {
          setOpen(null);
          void load();
          if (id) setSelected(id);
        }}
        agentName={agentName}
      />
    </div>
  );
}

function origin(s: { origin: string; origin_detail: string | null }, agentName: (id: string | null) => string): string {
  if (s.origin === "agent") return `written by ${agentName(s.origin_detail)}`;
  if (s.origin === "import") {
    try {
      return `imported from ${new URL(s.origin_detail ?? "").host}`;
    } catch {
      return `imported from ${s.origin_detail ?? "a file"}`;
    }
  }
  return "written by you";
}

/** One skill: what it says, its files, its Agents, its history. */
function SkillView({
  id,
  agentName,
  onBack,
  onEdit,
  onToggleSidebar,
  dialog,
}: {
  id: string;
  agentName: (id: string | null) => string;
  onBack: () => void;
  onEdit: (skill: SkillDetail) => void;
  onToggleSidebar: () => void;
  dialog: React.ReactNode;
}) {
  const token = useSessionStore((s) => s.token);
  const agents = useSessionStore((s) => s.agents);
  const [skill, setSkill] = useState<SkillDetail | null>(null);
  const [shownVersion, setShownVersion] = useState<number | null>(null);
  const [compare, setCompare] = useState<{ version: number; text: string } | null>(null);
  const [file, setFile] = useState<string | null>(null);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    if (!token) return;
    try {
      setSkill(await readSkill(token, id, shownVersion ?? undefined));
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "The skill could not be loaded.");
    }
  }, [token, id, shownVersion]);

  useEffect(() => {
    if (!token) return;
    let live = true;
    readSkill(token, id, shownVersion ?? undefined)
      .then((s) => {
        if (!live) return;
        setSkill(s);
        setError("");
      })
      .catch((e: unknown) => live && setError(e instanceof Error ? e.message : "The skill could not be loaded."));
    return () => {
      live = false;
    };
  }, [token, id, shownVersion]);

  const act = async (work: () => Promise<unknown>) => {
    try {
      await work();
      setShownVersion(null);
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : "That did not work.");
    }
  };

  const showCompare = async (version: number) => {
    if (!token || !skill) return;
    const old = await readSkill(token, id, version);
    setCompare({ version, text: old.skill_md });
  };

  const live = agents.filter((a) => !a.archived);
  const shownFile = skill?.files.find((f) => f.path === file) ?? null;

  return (
    <div className="skill-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={[
          <button key="skills" type="button" className="hover:underline" onClick={onBack}>
            Skills
          </button>,
          skill?.name ?? "…",
        ]}
        onToggleSidebar={onToggleSidebar}
        actions={
          skill && (
            <>
              {skill.archived ? (
                <Button size="sm" variant="outline" onClick={() => void act(() => unarchiveSkill(token, id))}>
                  Restore
                </Button>
              ) : (
                <>
                  <Button size="sm" variant="outline" className="btn-skill-archive" onClick={() => void act(() => archiveSkill(token, id))}>
                    Archive
                  </Button>
                  <Button size="sm" className="btn-skill-edit" onClick={() => onEdit(skill)}>
                    Edit
                  </Button>
                </>
              )}
            </>
          )
        }
      />
      <div className="page-body">
        {error && (
          <p role="alert" className="mb-4 text-sm text-destructive">
            {error}
          </p>
        )}
        {skill && (
          <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_18rem]">
            <div className="flex min-w-0 flex-col gap-4">
              <p className="text-[13.5px] text-gray-800">{skill.description}</p>
              {skill.shown_version !== skill.version && (
                <p className="rounded-lg bg-warn-bg px-3 py-2 text-[13px] text-warn-foreground">
                  You are reading version {skill.shown_version}; the newest is {skill.version}.{" "}
                  <button type="button" className="underline" onClick={() => setShownVersion(null)}>
                    Show the newest
                  </button>
                </p>
              )}
              {compare ? (
                <section className="card overflow-hidden" data-testid="skill-diff">
                  <div className="flex items-center gap-2 border-b border-gray-200 px-4 py-2 text-[12.5px]">
                    <span className="font-medium">SKILL.md: version {compare.version} → {skill.shown_version}</span>
                    <button type="button" className="ml-auto underline" onClick={() => setCompare(null)}>
                      Close
                    </button>
                  </div>
                  <Diff before={compare.text} after={skill.skill_md} />
                </section>
              ) : (
                <section className="card prose-chat max-w-none px-5 py-4 text-[14px]" data-testid="skill-md">
                  <Markdown remarkPlugins={[remarkGfm]}>{stripFrontMatter(skill.skill_md)}</Markdown>
                </section>
              )}
              <section>
                <h3 className="mb-2 text-[13px] font-semibold text-gray-950">Files</h3>
                <ul className="card divide-y divide-gray-200">
                  {skill.files.map((f) => (
                    <li key={f.path}>
                      <button
                        type="button"
                        className="flex w-full items-center gap-2 px-4 py-2 text-left text-[13px] hover:bg-gray-50"
                        onClick={() => setFile(file === f.path ? null : f.path)}
                      >
                        <IconFileCode size={14} className="shrink-0 text-gray-600" />
                        <span className="min-w-0 flex-1 truncate font-mono">{f.path}</span>
                        {f.script && <span className="pill pill-warn">runs</span>}
                        <span className="text-[12px] text-muted-foreground">{sizeOf(f.size)}</span>
                      </button>
                      {shownFile?.path === f.path && (
                        <pre className="max-h-80 overflow-auto bg-gray-50 px-4 py-3 font-mono text-[12px] text-gray-900">
                          {f.text ?? "Not text: it is kept as it is."}
                        </pre>
                      )}
                    </li>
                  ))}
                </ul>
              </section>
            </div>
            <aside className="flex flex-col gap-4">
              <section>
                <h3 className="mb-2 text-[13px] font-semibold text-gray-950">Agents</h3>
                <ul className="card divide-y divide-gray-200" data-testid="skill-agents">
                  {live.map((a) => {
                    const has = skill.agents.find((x) => x.id === a.id);
                    return (
                      <li key={a.id} className="flex items-center gap-2 px-3 py-2 text-[13px]">
                        <span className="min-w-0 flex-1 truncate">{a.name}</span>
                        {has && (
                          <label className="flex items-center gap-1 text-[12px] text-muted-foreground">
                            <input
                              type="checkbox"
                              checked={has.enabled}
                              disabled={skill.archived}
                              onChange={(e) => void act(() => giveSkill(token, a.id, id, true, e.target.checked))}
                            />
                            on
                          </label>
                        )}
                        <Button
                          size="sm"
                          variant={has ? "outline" : "secondary"}
                          disabled={skill.archived}
                          aria-label={has ? `Take ${skill.name} from ${a.name}` : `Give ${skill.name} to ${a.name}`}
                          onClick={() => void act(() => giveSkill(token, a.id, id, !has))}
                        >
                          {has ? "Take away" : "Give"}
                        </Button>
                      </li>
                    );
                  })}
                </ul>
              </section>
              <section>
                <h3 className="mb-2 text-[13px] font-semibold text-gray-950">History</h3>
                <ul className="card divide-y divide-gray-200" data-testid="skill-history">
                  {skill.versions.map((v) => (
                    <li key={v.version} className="px-3 py-2 text-[12.5px]">
                      <div className="flex items-center gap-2">
                        <span className="font-mono font-semibold">v{v.version}</span>
                        <span className="min-w-0 flex-1 truncate text-muted-foreground">
                          {v.note} · {v.author === "person" ? "you" : agentName(v.author)}
                        </span>
                      </div>
                      <div className="text-muted-foreground">{formatWhen(v.created_at)}</div>
                      {v.version !== skill.version && (
                        <div className="mt-1 flex gap-2">
                          <button type="button" className="underline" onClick={() => setShownVersion(v.version)}>
                            Read
                          </button>
                          <button type="button" className="underline" onClick={() => void showCompare(v.version)}>
                            Compare
                          </button>
                          {!skill.archived && (
                            <button type="button" className="underline" onClick={() => void act(() => restoreSkill(token, id, v.version))}>
                              Restore
                            </button>
                          )}
                        </div>
                      )}
                    </li>
                  ))}
                </ul>
                <p className="mt-2 text-[12px] text-muted-foreground">
                  {origin(skill, agentName)} · restoring keeps a new version, so it can be undone.
                </p>
              </section>
            </aside>
          </div>
        )}
      </div>
      {dialog}
    </div>
  );
}

function stripFrontMatter(md: string): string {
  if (!md.startsWith("---")) return md;
  const end = md.indexOf("\n---", 3);
  return end < 0 ? md : md.slice(md.indexOf("\n", end + 1) + 1);
}

function sizeOf(n: number): string {
  return n < 1024 ? `${n} B` : `${(n / 1024).toFixed(n < 10240 ? 1 : 0)} KB`;
}

function Diff({ before, after }: { before: string; after: string }) {
  const lines = useMemo(() => lineDiff(before, after), [before, after]);
  return (
    <pre className="max-h-[28rem] overflow-auto py-2 font-mono text-[12px]">
      {lines.map((l, i) => (
        <div
          key={i}
          className={cn(
            "px-4",
            l.kind === "added" && "bg-success-bg text-success-foreground",
            l.kind === "gone" && "bg-danger-bg text-destructive"
          )}
          data-kind={l.kind}
        >
          {l.kind === "added" ? "+ " : l.kind === "gone" ? "- " : "  "}
          {l.text}
        </div>
      ))}
    </pre>
  );
}

/** The editor, the import review and a proposal's review. */
function SkillDialogs({
  open,
  onClose,
  onSaved,
  agentName,
}: {
  open: Open | null;
  onClose: () => void;
  onSaved: (id: string | null) => void;
  agentName: (id: string | null) => string;
}) {
  return (
    <Dialog open={open !== null} onOpenChange={(v) => !v && onClose()}>
      {open && (
        <DialogContent className="skill-dialog max-h-[90dvh] max-w-2xl overflow-y-auto">
          {open.what === "edit" && <SkillEditor skill={open.skill} onSaved={onSaved} />}
          {open.what === "import" && <SkillImport onAdded={onSaved} />}
          {open.what === "proposal" && <ProposalReview id={open.id} agentName={agentName} onDecided={() => onSaved(null)} />}
        </DialogContent>
      )}
    </Dialog>
  );
}

function SkillEditor({ skill, onSaved }: { skill: SkillDetail | null; onSaved: (id: string) => void }) {
  const token = useSessionStore((s) => s.token);
  const [skillMd, setSkillMd] = useState(skill?.skill_md ?? TEMPLATE);
  const [files, setFiles] = useState<{ path: string; text: string }[]>(
    (skill?.files ?? [])
      .filter((f) => f.path !== "SKILL.md" && f.text !== null)
      .map((f) => ({ path: f.path, text: f.text ?? "" }))
  );
  const kept = (skill?.files ?? []).filter((f) => f.path !== "SKILL.md" && f.text === null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  const save = async () => {
    setSaving(true);
    setError("");
    const body: Record<string, string> = { "SKILL.md": skillMd };
    for (const f of files) if (f.path.trim()) body[f.path.trim()] = f.text;
    try {
      const saved = skill ? await saveSkill(token, skill.id, body) : await createSkill(token, body);
      onSaved(saved.id);
    } catch (e) {
      setError(e instanceof Error ? e.message : "It could not be saved.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <>
      <DialogHeader>
        <DialogTitle>{skill ? `Edit ${skill.name}` : "New skill"}</DialogTitle>
        <DialogDescription>
          The front matter's <code>name</code> and <code>description</code> are how an Agent knows when to use
          it; the rest is what it reads then. Saving keeps a new version.
        </DialogDescription>
      </DialogHeader>
      <div className="flex flex-col gap-3">
        <div>
          <Label htmlFor="skill-md">SKILL.md</Label>
          <textarea
            id="skill-md"
            className="mt-1 h-64 w-full rounded-lg border border-gray-300 px-3 py-2 font-mono text-[13px] md:text-[13px]"
            value={skillMd}
            onChange={(e) => setSkillMd(e.target.value)}
            spellCheck={false}
          />
        </div>
        {files.map((f, i) => (
          <div key={i} className="rounded-lg border border-gray-200 p-2">
            <div className="flex gap-2">
              <Input
                aria-label="File path"
                value={f.path}
                placeholder="scripts/run.sh"
                className="font-mono"
                onChange={(e) => setFiles(files.map((x, j) => (j === i ? { ...x, path: e.target.value } : x)))}
              />
              <Button size="sm" variant="outline" onClick={() => setFiles(files.filter((_, j) => j !== i))}>
                Remove
              </Button>
            </div>
            <textarea
              aria-label={`Contents of ${f.path || "the file"}`}
              className="mt-2 h-28 w-full rounded-md border border-gray-300 px-2 py-1 font-mono text-[12.5px]"
              value={f.text}
              spellCheck={false}
              onChange={(e) => setFiles(files.map((x, j) => (j === i ? { ...x, text: e.target.value } : x)))}
            />
          </div>
        ))}
        {kept.length > 0 && (
          <p className="text-[12.5px] text-muted-foreground">
            Kept as they are: {kept.map((f) => f.path).join(", ")}.
          </p>
        )}
        <Button size="sm" variant="outline" className="self-start" onClick={() => setFiles([...files, { path: "", text: "" }])}>
          Add a file
        </Button>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <div className="flex justify-end">
          <Button className="btn-skill-save" disabled={saving} onClick={() => void save()}>
            {saving ? "Saving…" : "Save"}
          </Button>
        </div>
      </div>
    </>
  );
}

function SkillImport({ onAdded }: { onAdded: (id: string) => void }) {
  const token = useSessionStore((s) => s.token);
  const [url, setUrl] = useState("");
  const [shown, setShown] = useState<SkillReview | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const look = async (work: () => Promise<SkillReview>) => {
    setBusy(true);
    setError("");
    try {
      setShown(await work());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Nothing could be read there.");
    } finally {
      setBusy(false);
    }
  };

  const add = async () => {
    if (!shown?.draft) return;
    setBusy(true);
    try {
      onAdded((await addImport(token, shown.draft)).id);
    } catch (e) {
      setError(e instanceof Error ? e.message : "It could not be added.");
      setBusy(false);
    }
  };

  if (shown) {
    return (
      <>
        <DialogHeader>
          <DialogTitle>Add {shown.name}?</DialogTitle>
          <DialogDescription>From {shown.source}. Read it before you add it.</DialogDescription>
        </DialogHeader>
        <SkillReviewBody review={shown} />
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={() => setShown(null)}>
            Back
          </Button>
          <Button className="btn-skill-add" disabled={busy} onClick={() => void add()}>
            Add to the library
          </Button>
        </div>
      </>
    );
  }

  return (
    <>
      <DialogHeader>
        <DialogTitle>Import a skill</DialogTitle>
        <DialogDescription>
          A GitHub folder, a link to a SKILL.md, or a zip. You will see every file before anything is added.
        </DialogDescription>
      </DialogHeader>
      <div className="flex flex-col gap-3">
        <div>
          <Label htmlFor="skill-url">Address</Label>
          <div className="mt-1 flex gap-2">
            <Input
              id="skill-url"
              value={url}
              placeholder="https://github.com/owner/repo/tree/main/skills/name"
              onChange={(e) => setUrl(e.target.value)}
            />
            <Button disabled={busy || !url.trim()} onClick={() => void look(() => previewImport(token, url.trim()))}>
              Read
            </Button>
          </div>
        </div>
        <div>
          <Label htmlFor="skill-zip">Or a zip</Label>
          <input
            id="skill-zip"
            type="file"
            accept=".zip,application/zip"
            className="mt-1 block text-[13px]"
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) void look(() => previewUpload(token, f));
            }}
          />
        </div>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </div>
    </>
  );
}

/** What a skill from outside, or an Agent's proposal, says and holds: every
 * file listed, SKILL.md in full, and each script in full, since it runs with
 * the Agent's access. */
function SkillReviewBody({ review, current }: { review: SkillReview; current?: Record<string, string | null> | null }) {
  const scripts = review.files.filter((f) => f.script);
  return (
    <div className="flex flex-col gap-3" data-testid="skill-review">
      <p className="text-[13px] text-gray-800">
        <span className="font-mono font-semibold">{review.name}</span> — {review.description}
      </p>
      {scripts.length > 0 && (
        <p className="flex gap-2 rounded-lg bg-warn-bg px-3 py-2 text-[13px] text-warn-foreground">
          <IconAlertTriangle size={16} className="mt-0.5 shrink-0" />
          It holds {scripts.length === 1 ? "a script" : `${scripts.length} scripts`}, which run with the Agent's
          access. Read {scripts.length === 1 ? "it" : "them"} below.
        </p>
      )}
      {review.files.map((f) => {
        const before = current?.[f.path];
        return (
          <section key={f.path} className="card overflow-hidden">
            <div className="flex items-center gap-2 border-b border-gray-200 px-3 py-1.5 text-[12.5px]">
              <span className="font-mono">{f.path}</span>
              {f.script && <span className="pill pill-warn">runs</span>}
              {current && before === undefined && <span className="pill pill-success">new</span>}
              <span className="ml-auto text-muted-foreground">{sizeOf(f.size)}</span>
            </div>
            {f.text === null ? (
              <p className="px-3 py-2 text-[12.5px] text-muted-foreground">Not text: added as it is.</p>
            ) : current && typeof before === "string" ? (
              <Diff before={before} after={f.text} />
            ) : (
              <pre className="max-h-64 overflow-auto px-3 py-2 font-mono text-[12px]">{f.text}</pre>
            )}
          </section>
        );
      })}
    </div>
  );
}

function ProposalReview({
  id,
  agentName,
  onDecided,
}: {
  id: string;
  agentName: (id: string | null) => string;
  onDecided: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const [p, setP] = useState<SkillProposalDetail | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    readProposal(token, id)
      .then(setP)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : "It could not be read."));
  }, [token, id]);

  const decide = async (accept: boolean) => {
    try {
      await decideProposal(token, id, accept);
      onDecided();
    } catch (e) {
      setError(e instanceof Error ? e.message : "That did not work.");
    }
  };

  return (
    <>
      <DialogHeader>
        <DialogTitle>{p ? `${agentName(p.agent_id)} proposes ${p.current ? "a change to" : "a new skill:"} ${p.name}` : "A proposal"}</DialogTitle>
        <DialogDescription>Nothing changes until you accept it. Accepting keeps a new version.</DialogDescription>
      </DialogHeader>
      {p && <SkillReviewBody review={p} current={p.current} />}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      {p?.state === "open" && (
        <div className="flex justify-end gap-2">
          <Button variant="outline" className="btn-proposal-decline" onClick={() => void decide(false)}>
            Decline
          </Button>
          <Button className="btn-proposal-accept" onClick={() => void decide(true)}>
            Accept
          </Button>
        </div>
      )}
    </>
  );
}

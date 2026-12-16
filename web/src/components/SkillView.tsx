/**
 * One of an Agent's skills, in that Agent's config (skills.md §3; a skill is
 * the Agent's own — Archer, 2026-12-13): what it says and holds, on or off,
 * edit, archive and restore, its versions with a diff and Restore — and the
 * dialogs its Skills section opens: write one, import one through a review,
 * and decide what the Agent proposed.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { IconAlertTriangle, IconFileCode } from "@tabler/icons-react";

import {
  addImport,
  archiveSkill,
  createSkill,
  decideProposal,
  previewImport,
  previewUpload,
  readProposal,
  readSkill,
  restoreSkill,
  saveSkill,
  switchSkill,
  unarchiveSkill,
  type SkillDetail,
  type SkillProposalDetail,
  type SkillReview,
} from "../api/skills";
import { formatWhen } from "../lib/formatWhen";
import { lineDiff } from "../lib/lineDiff";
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

export type SkillOpen =
  | { what: "edit"; skill: SkillDetail | null }
  | { what: "import" }
  | { what: "proposal"; id: string };

export function origin(s: { origin: string; origin_detail: string | null }, agentName: (id: string | null) => string): string {
  if (s.origin === "agent") return `written by ${agentName(s.origin_detail)}`;
  if (s.origin === "import") {
    if (s.origin_detail?.startsWith("Octopus's built-in")) return `copied from ${s.origin_detail}`;
    try {
      return `imported from ${new URL(s.origin_detail ?? "").host}`;
    } catch {
      return `imported from ${s.origin_detail ?? "a file"}`;
    }
  }
  return "written by you";
}

/** One skill: what it says, its files, its Agents, its history. */
export function SkillView({
  id,
  agentId,
  agentName,
  onBack,
  onEdit,
  onToggleSidebar,
  dialog,
}: {
  id: string;
  /** The Agent whose skill it is. */
  agentId: string;
  agentName: (id: string | null) => string;
  /** Back to the Agent's config. */
  onBack: () => void;
  onEdit: (skill: SkillDetail) => void;
  onToggleSidebar: () => void;
  dialog: React.ReactNode;
}) {
  const token = useSessionStore((s) => s.token);
  const [skill, setSkill] = useState<SkillDetail | null>(null);
  const [shownVersion, setShownVersion] = useState<number | null>(null);
  const [compare, setCompare] = useState<{ version: number; text: string } | null>(null);
  const [file, setFile] = useState<string | null>(null);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    if (!token) return;
    try {
      setSkill(await readSkill(token, agentId, id, shownVersion ?? undefined));
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "The skill could not be loaded.");
    }
  }, [token, agentId, id, shownVersion]);

  useEffect(() => {
    if (!token) return;
    let live = true;
    readSkill(token, agentId, id, shownVersion ?? undefined)
      .then((s) => {
        if (!live) return;
        setSkill(s);
        setError("");
      })
      .catch((e: unknown) => live && setError(e instanceof Error ? e.message : "The skill could not be loaded."));
    return () => {
      live = false;
    };
  }, [token, agentId, id, shownVersion]);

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
    const old = await readSkill(token, agentId, id, version);
    setCompare({ version, text: old.skill_md });
  };

  const shownFile = skill?.files.find((f) => f.path === file) ?? null;

  return (
    <div className="skill-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={[
          "Agents",
          <button key="agent" type="button" className="crumb-agent-back hover:underline" onClick={onBack}>
            {agentName(agentId)}
          </button>,
          skill?.name ?? "…",
        ]}
        onToggleSidebar={onToggleSidebar}
        actions={
          skill && (
            <>
              {/* A phone's header drops the leading crumbs, the Agent among
                  them: the way back is a button of its own there. */}
              <Button size="sm" variant="ghost" className="btn-skill-back md:hidden" onClick={onBack}>
                ← {agentName(agentId)}
              </Button>
              {skill.archived ? (
                <Button size="sm" variant="outline" onClick={() => void act(() => unarchiveSkill(token, agentId, id))}>
                  Restore
                </Button>
              ) : (
                <>
                  <label className="skill-switch flex items-center gap-1.5 text-[13px] text-gray-800">
                    <input
                      type="checkbox"
                      checked={skill.enabled}
                      onChange={(e) => {
                        // Shown at once; put back if the server refuses.
                        const on = e.target.checked;
                        const before = skill;
                        setSkill({ ...skill, enabled: on });
                        switchSkill(token, agentId, id, on)
                          .then(() => setError(""))
                          .catch((err: unknown) => {
                            setSkill(before);
                            setError(err instanceof Error ? err.message : "That did not work.");
                          });
                      }}
                      aria-label={`${skill.name} on`}
                    />
                    On
                  </label>
                  <Button size="sm" variant="outline" className="btn-skill-archive" onClick={() => void act(() => archiveSkill(token, agentId, id))}>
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
                            <button type="button" className="underline" onClick={() => void act(() => restoreSkill(token, agentId, id, v.version))}>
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

export function stripFrontMatter(md: string): string {
  if (!md.startsWith("---")) return md;
  const end = md.indexOf("\n---", 3);
  return end < 0 ? md : md.slice(md.indexOf("\n", end + 1) + 1);
}

export function sizeOf(n: number): string {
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
export function SkillDialogs({
  agentId,
  open,
  onClose,
  onSaved,
  agentName,
}: {
  agentId: string;
  open: SkillOpen | null;
  onClose: () => void;
  onSaved: (id: string | null) => void;
  agentName: (id: string | null) => string;
}) {
  return (
    <Dialog open={open !== null} onOpenChange={(v) => !v && onClose()}>
      {open && (
        <DialogContent className="skill-dialog max-h-[90dvh] max-w-2xl overflow-y-auto">
          {open.what === "edit" && <SkillEditor agentId={agentId} skill={open.skill} onSaved={onSaved} />}
          {open.what === "import" && <SkillImport agentId={agentId} onAdded={onSaved} />}
          {open.what === "proposal" && (
            <ProposalReview agentId={agentId} id={open.id} agentName={agentName} onDecided={() => onSaved(null)} />
          )}
        </DialogContent>
      )}
    </Dialog>
  );
}

function SkillEditor({
  agentId,
  skill,
  onSaved,
}: {
  agentId: string;
  skill: SkillDetail | null;
  onSaved: (id: string) => void;
}) {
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
      const saved = skill ? await saveSkill(token, agentId, skill.id, body) : await createSkill(token, agentId, body);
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

function SkillImport({ agentId, onAdded }: { agentId: string; onAdded: (id: string) => void }) {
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
      onAdded((await addImport(token, agentId, shown.draft)).id);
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
            Add it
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
            <Button disabled={busy || !url.trim()} onClick={() => void look(() => previewImport(token, agentId, url.trim()))}>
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
              if (f) void look(() => previewUpload(token, agentId, f));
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
  agentId,
  id,
  agentName,
  onDecided,
}: {
  agentId: string;
  id: string;
  agentName: (id: string | null) => string;
  onDecided: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const [p, setP] = useState<SkillProposalDetail | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    readProposal(token, agentId, id)
      .then(setP)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : "It could not be read."));
  }, [token, agentId, id]);

  const decide = async (accept: boolean) => {
    try {
      await decideProposal(token, agentId, id, accept);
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

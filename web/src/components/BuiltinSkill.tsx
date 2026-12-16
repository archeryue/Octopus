/**
 * A skill Octopus gives every Agent, read in the Agent's config
 * (platform-skills.md): what it says and its files, never changed here. To
 * change it, a person makes it the Agent's own — a copy that stands in for the
 * built-in one until it is archived.
 */

import { useEffect, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { IconCopy, IconFileCode } from "@tabler/icons-react";

import { copyBuiltinSkill, readBuiltinSkill, type BuiltinSkillDetail } from "../api/skills";
import { useSessionStore } from "../stores/sessionStore";
import { sizeOf, stripFrontMatter } from "./SkillView";
import { Button } from "./ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "./ui/dialog";

export function BuiltinSkillDialog({
  agentId,
  name,
  replaced,
  onClose,
  onCopied,
}: {
  agentId: string;
  /** The built-in skill open, or null for none. */
  name: string | null;
  /** The Agent already has its own of this name. */
  replaced: boolean;
  onClose: () => void;
  onCopied: (skillId: string) => void;
}) {
  const token = useSessionStore((s) => s.token);
  const [skill, setSkill] = useState<BuiltinSkillDetail | null>(null);
  const [file, setFile] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!name) return;
    let live = true;
    readBuiltinSkill(token, agentId, name)
      .then((s) => {
        if (!live) return;
        setSkill(s);
        setError("");
      })
      .catch((e: unknown) => live && setError(e instanceof Error ? e.message : "It could not be read."));
    return () => {
      live = false;
      setSkill(null);
      setFile(null);
    };
  }, [token, agentId, name]);

  const copy = async () => {
    if (!name) return;
    setBusy(true);
    try {
      const own = await copyBuiltinSkill(token, agentId, name);
      onCopied(own.id);
    } catch (e) {
      setError(e instanceof Error ? e.message : "That did not work.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={name !== null} onOpenChange={(v) => !v && onClose()}>
      {name !== null && (
        <DialogContent className="builtin-skill-dialog max-h-[90dvh] max-w-2xl overflow-y-auto" data-testid="builtin-skill">
          <DialogHeader>
            <DialogTitle className="font-mono">{name}</DialogTitle>
            <DialogDescription>
              Built into Octopus and given to every Agent; it is updated with Octopus. To change it, make it this
              Agent&apos;s own.
            </DialogDescription>
          </DialogHeader>
          {skill && (
            <div className="flex flex-col gap-4">
              <section className="card prose-chat max-w-none px-5 py-4 text-[14px]" data-testid="builtin-skill-md">
                <Markdown remarkPlugins={[remarkGfm]}>{stripFrontMatter(skill.skill_md)}</Markdown>
              </section>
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
                      {file === f.path && (
                        <pre className="max-h-80 overflow-auto bg-gray-50 px-4 py-3 font-mono text-[12px] text-gray-900">
                          {f.text ?? "Not text: it is kept as it is."}
                        </pre>
                      )}
                    </li>
                  ))}
                </ul>
              </section>
            </div>
          )}
          {error && (
            <p role="alert" className="text-sm text-destructive">
              {error}
            </p>
          )}
          <div className="flex flex-wrap items-center justify-end gap-2">
            {replaced ? (
              <span className="text-[12.5px] text-gray-700">This Agent has its own copy, which it uses instead.</span>
            ) : (
              <Button className="btn-builtin-copy" variant="outline" disabled={busy || !skill} onClick={() => void copy()}>
                <IconCopy size={15} /> Make it this Agent&apos;s own
              </Button>
            )}
            <Button variant="ghost" onClick={onClose}>
              Close
            </Button>
          </div>
        </DialogContent>
      )}
    </Dialog>
  );
}

import { useState } from "react";
import { Button } from "./ui/button";

/** Something to paste into another app, with its Copy button. */
export function CopyField({ value, label }: { value: string; label: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
    } catch {
      // No clipboard here: the text is on screen and selects in one tap.
      setCopied(false);
    }
  };
  return (
    <div className="flex items-center gap-2">
      <code
        aria-label={label}
        className="copy-field min-w-0 flex-1 select-all break-all rounded-lg border border-gray-400 bg-gray-50 px-3 py-2 font-mono text-[12.5px] text-gray-950"
      >
        {value}
      </code>
      <Button type="button" variant="secondary" size="sm" className="btn-copy shrink-0" onClick={copy}>
        {copied ? "Copied" : "Copy"}
      </Button>
    </div>
  );
}

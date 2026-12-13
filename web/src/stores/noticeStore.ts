/**
 * One short notice at the foot of the screen (interaction-review.md §3): what
 * a quiet action did — "Archived Daily digest", with Undo — or why it did not.
 * A new one replaces the last; each goes by itself after a while, sooner for
 * one with nothing to do.
 */

import { create } from "zustand";

export interface Notice {
  id: number;
  text: string;
  tone: "info" | "error";
  action?: { label: string; run: () => void | Promise<void> };
}

let nextId = 1;
let timer: ReturnType<typeof setTimeout> | undefined;

interface NoticeStore {
  notice: Notice | null;
  show: (notice: Omit<Notice, "id">) => void;
  dismiss: (id?: number) => void;
}

export const useNoticeStore = create<NoticeStore>((set, get) => ({
  notice: null,
  show: (n) => {
    const notice = { ...n, id: nextId++ };
    if (timer) clearTimeout(timer);
    // Long enough to read and reach Undo; an error stays a little longer.
    timer = setTimeout(() => get().dismiss(notice.id), n.action || n.tone === "error" ? 8000 : 4000);
    set({ notice });
  },
  dismiss: (id) => {
    if (id !== undefined && get().notice?.id !== id) return;
    if (timer) clearTimeout(timer);
    timer = undefined;
    set({ notice: null });
  },
}));

/** Say something from anywhere: a store action, a callback, a fetch's catch. */
export const notify = (n: Omit<Notice, "id">) => useNoticeStore.getState().show(n);

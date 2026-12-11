/**
 * The side panel beside a conversation (apps-in-the-conversation.md §5).
 *
 * One panel per session, one app in it at a time, with a back stack: opening
 * a link pushes it, Back returns to what was shown before, and the app moving
 * itself around (`octopus:v1:location`) updates the page being shown without
 * pushing — that is the app's own history, not the panel's.
 *
 * Every entry carries a `seq`, new each time Octopus *asks* the app to be
 * somewhere (an open, a Back). The panel navigates the frame when the current
 * `seq` changes and never when only `target` does, so an app reporting where
 * it went is never sent back there.
 *
 * Its own store, not a slice of sessionStore: it is keyed by session but
 * shares nothing else with it, and the split width is a per-device setting.
 */

import { create } from "zustand";

import type { AppLink } from "../api";
import { linkKey } from "../lib/appLink";

export interface PanelEntry extends AppLink {
  target: string;
  seq: number;
  /** A Connector's page shown beside the chat (PluginView.tsx), instead of an app. */
  view?: string;
}

export const PANEL_MIN_PX = 360;
const WIDTH_KEY = "octopus.panelWidth";
const DEFAULT_WIDTH = 480;

function storedWidth(): number {
  try {
    const n = Number(window.localStorage.getItem(WIDTH_KEY));
    return Number.isFinite(n) && n >= PANEL_MIN_PX ? n : DEFAULT_WIDTH;
  } catch {
    return DEFAULT_WIDTH;
  }
}

let nextSeq = 1;

interface PanelStore {
  /** Session id → its panel's entries, oldest first; the last is shown. */
  panels: Record<string, PanelEntry[]>;
  width: number;
  open: (sessionId: string, link: AppLink & { view?: string }) => void;
  back: (sessionId: string) => void;
  close: (sessionId: string) => void;
  /** The app says it is now at `target` (and, if it said, titled `title`). */
  located: (sessionId: string, target: string, title: string | null) => void;
  setWidth: (px: number) => void;
}

export const usePanelStore = create<PanelStore>((set) => ({
  panels: {},
  width: storedWidth(),

  open: (sessionId, link) =>
    set((s) => {
      const entries = s.panels[sessionId] ?? [];
      const current = entries[entries.length - 1];
      const entry: PanelEntry = { ...link, target: link.target ?? "", seq: nextSeq++ };
      // Opening what is already shown is "go there again", not a new page.
      const kept =
        current && linkKey(current) === linkKey(entry) && current.view === entry.view
          ? entries.slice(0, -1)
          : entries;
      return { panels: { ...s.panels, [sessionId]: [...kept, entry] } };
    }),

  back: (sessionId) =>
    set((s) => {
      const entries = s.panels[sessionId] ?? [];
      if (entries.length < 2) return {};
      const previous = { ...entries[entries.length - 2], seq: nextSeq++ };
      return { panels: { ...s.panels, [sessionId]: [...entries.slice(0, -2), previous] } };
    }),

  close: (sessionId) =>
    set((s) => {
      if (!(sessionId in s.panels)) return {};
      const panels = { ...s.panels };
      delete panels[sessionId];
      return { panels };
    }),

  located: (sessionId, target, title) =>
    set((s) => {
      const entries = s.panels[sessionId];
      if (!entries?.length) return {};
      const current = entries[entries.length - 1];
      if (current.target === target && (title === null || current.title === title)) return {};
      const moved = { ...current, target, ...(title ? { title } : {}) };
      return { panels: { ...s.panels, [sessionId]: [...entries.slice(0, -1), moved] } };
    }),

  setWidth: (px) => {
    const width = Math.max(PANEL_MIN_PX, Math.round(px));
    try {
      window.localStorage.setItem(WIDTH_KEY, String(width));
    } catch {
      // A private window without storage keeps the width for this tab only.
    }
    set({ width });
  },
}));

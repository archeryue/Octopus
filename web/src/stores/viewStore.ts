/**
 * Plugin pages, per session (mcp-apps-host.md §7), and what the person
 * allowed a Connector's pages to do. Its own store, as the panel's is: it is
 * keyed by session and shares nothing else with sessionStore.
 */

import { create } from "zustand";

import type { PluginViewInfo } from "../api/views";

interface ViewStore {
  views: Record<string, PluginViewInfo[]>;
  /** Connectors whose pages the person let show this once, in this tab. */
  shownOnce: Record<string, true>;
  setViews: (sessionId: string, views: PluginViewInfo[]) => void;
  upsertView: (sessionId: string, view: PluginViewInfo) => void;
  allowOnce: (installationId: string) => void;
}

export const useViewStore = create<ViewStore>((set) => ({
  views: {},
  shownOnce: {},
  setViews: (sessionId, views) => set((s) => ({ views: { ...s.views, [sessionId]: views } })),
  upsertView: (sessionId, view) =>
    set((s) => {
      const have = s.views[sessionId] ?? [];
      const others = have.filter((v) => v.id !== view.id);
      return { views: { ...s.views, [sessionId]: [...others, view] } };
    }),
  allowOnce: (installationId) => set((s) => ({ shownOnce: { ...s.shownOnce, [installationId]: true } })),
}));

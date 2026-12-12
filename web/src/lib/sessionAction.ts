/**
 * The one way out of what is drawn in a conversation (plugins.md §5, rule 3).
 *
 * A card's click and a page's request both end here, and the policy is here:
 *
 * | Action | Card            | Page                         | What happens                       |
 * |--------|-----------------|------------------------------|------------------------------------|
 * | open   | open, full, item| ui/request-display-mode      | beside the chat, or full width     |
 * | send   | send            | ui/message                   | the person's next message          |
 * | call   | —               | tools/call                   | a tool of the same provider        |
 * | link   | —               | ui/open-link                 | a new tab, after naming the site   |
 * | tell   | —               | ui/update-model-context      | to the Agent with the next turn    |
 *
 * A card's click is the person's, on a button Octopus drew, so it acts at once.
 * A page's request is a program's: `open` needs a click inside it a moment
 * before, `send` asks until its person says always, and `link` names the site.
 */

import { usePanelStore } from "../stores/panelStore";
import type { AppLink } from "../api";
import { useSessionStore } from "../stores/sessionStore";

/** How long after its person used a page it may take itself beside the chat. */
export const GESTURE_MS = 5000;

export type Action =
  | { do: "open"; sessionId: string; entry: AppLink & { view?: string } }
  | { do: "full"; app: string; target: string }
  | { do: "close"; sessionId: string }
  | { do: "send"; text: string; deliver: (text: string) => unknown }
  | { do: "call"; run: () => Promise<unknown> }
  | { do: "link"; url: string }
  | { do: "tell"; deliver: () => Promise<void> };

/** What a page may be asked, and how its person answers (the page's own dialog). */
export interface Asking {
  kind: "send" | "link";
  /** The message to send, or the site to open. */
  subject: string;
}

/** Who acts: the person on something Octopus drew, or a page. */
export type By =
  | { by: "person" }
  | {
      by: "page";
      /** When its person last used the page (focus moved into its frame). */
      usedAt: number;
      /** Whether its provider's pages may send unasked. */
      sendTrusted: boolean;
      /** Ask the person; resolves with the choice: "no", "yes" or "always". */
      ask: (q: Asking) => Promise<string>;
      /** Keep "always" for this provider's pages. */
      trustSend: () => Promise<void>;
    };

/** Why a page's request was not done: what the page is told. */
export class Declined extends Error {}

/** The host of a web address a page asks to open, or null if it is not one. */
export function linkHost(url: string): string | null {
  try {
    const u = new URL(url);
    return u.protocol === "https:" || u.protocol === "http:" ? u.host : null;
  } catch {
    return null;
  }
}

/** Do one action for whoever acts, by the policy above. Resolves with what was
 * done (a call's answer; `false` for an `open` a page was not allowed). */
export async function act(action: Action, who: By): Promise<unknown> {
  switch (action.do) {
    case "open":
      if (who.by === "page" && Date.now() - who.usedAt > GESTURE_MS) return false;
      usePanelStore.getState().open(action.sessionId, action.entry);
      return true;
    case "full":
      useSessionStore.getState().openApplication(action.app, action.target);
      return true;
    case "close":
      usePanelStore.getState().close(action.sessionId);
      return true;
    case "send": {
      const text = action.text.trim();
      if (!text) throw new Declined("The message is empty.");
      if (who.by === "page" && !who.sendTrusted) {
        const go = await who.ask({ kind: "send", subject: text });
        if (go !== "yes" && go !== "always") throw new Declined("Its person did not send it.");
        if (go === "always") await who.trustSend();
      }
      return action.deliver(text);
    }
    case "call":
      return action.run();
    case "link": {
      const host = linkHost(action.url);
      if (!host) throw new Declined("That is not a web address.");
      if (who.by === "page") {
        const go = await who.ask({ kind: "link", subject: host });
        if (go !== "yes") throw new Declined("Its person did not open it.");
      }
      window.open(action.url, "_blank", "noopener,noreferrer");
      return true;
    }
    case "tell":
      return action.deliver();
  }
}

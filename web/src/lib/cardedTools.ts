import type { Message } from "../stores/sessionStore";
import { resultShownByCard } from "./appCard";
import { connectorTool } from "./connectorTool";
import { cardedCall, type CardedCall } from "./octoCall";

/**
 * Calls whose card says *every* thing their result can say, a refusal
 * included: the bg chip ("not started: …", `bgRunOutcome`), the app link and
 * the artifact card (`appLinkOutcome` / `artifactOutcome`). For these the raw
 * result row under the card repeats it as JSON, so the transcript shows the
 * card alone.
 *
 * A call belongs here only when its card covers the refusal. The delegation
 * card does not — a "No agent named …" answer leaves it at "starting" — so a
 * delegation keeps its result row: hiding it would hide the only place the
 * failure is written.
 */
const CARD_SAYS_ALL: ReadonlySet<CardedCall["kind"]> = new Set([
  "bg_run",
  "apps_open",
  "artifacts_publish",
  // `octox ask`: asked (the form is below) or why not (interaction-review.md §2.7).
  "ask_user",
  // `octox notify`: told (to how many devices), or why not (agent-notify.md §5).
  "notify",
  // `octox agents create` / `apps create`: what it made, or why nothing.
  "agents_create",
  "apps_create",
]);

/** The tool_use ids, among `messages`, of calls whose results are shown by
 *  their card, not as a row of their own: every call above, and a call to
 *  an app's tool (app-tools-and-cards.md §6) whose result drew a card or
 *  failed — one answered with text alone keeps its row, because then the
 *  text is the only thing showing what happened. A result whose call is not
 *  among the messages held (it is on an older page not yet loaded) is not in
 *  the set, so it shows as a row until its call arrives with its card. */
export function cardedResultIds(messages: readonly Message[]): ReadonlySet<string> {
  const ids = new Set<string>();
  let results: Map<string, Message> | null = null;
  for (const m of messages) {
    if (m.type !== "tool_use" || !m.tool_use_id) continue;
    // A Connector's call draws its answer in its own row (interaction-review.md §2.7).
    if (connectorTool(m.tool_name)) {
      ids.add(m.tool_use_id);
      continue;
    }
    const call = cardedCall(m);
    if (!call) continue;
    if (CARD_SAYS_ALL.has(call.kind)) {
      ids.add(m.tool_use_id);
    } else if (call.kind === "app_tool") {
      if (results === null) {
        results = new Map();
        for (const r of messages) {
          if (r.type === "tool_result" && r.tool_use_id) results.set(r.tool_use_id, r);
        }
      }
      if (resultShownByCard(results.get(m.tool_use_id))) ids.add(m.tool_use_id);
    }
  }
  return ids;
}

/** The turn that hands the person's answer to `octox ask` to the agent
 *  (`[user-answer question=<id>]`, octo-cli.md §8.3). The answer itself is
 *  already in the transcript, as the person's own bubble under the question,
 *  so this one would only say it twice. */
export const USER_ANSWER_PREFIX = "[user-answer ";

function isAnswerHandoff(m: Message): boolean {
  return (
    m.role === "user" &&
    m.type === "text" &&
    typeof m.content === "string" &&
    m.content.startsWith(USER_ANSWER_PREFIX)
  );
}

/** The messages the transcript shows: all of them but the results a card
 *  already says, and the turns that only hand an answer the transcript
 *  already shows to the agent, and what is drawn as nothing at all (`DRAWN`).
 *  Returns `messages` itself when nothing is
 *  hidden, so a memo on it does not churn. Filtering the list, rather than
 *  rendering such a row as nothing, keeps every item in the virtualized list
 *  a real row — a zero-height item throws off its measuring. */
export function shownMessages(messages: readonly Message[]): readonly Message[] {
  const carded = cardedResultIds(messages);
  const handoffs = messages.some(isAnswerHandoff);
  const undrawn = messages.some((m) => !DRAWN.has(m.type));
  if (carded.size === 0 && !handoffs && !undrawn) return messages;
  return messages.filter(
    (m) =>
      DRAWN.has(m.type) &&
      !(m.type === "tool_result" && m.tool_use_id && carded.has(m.tool_use_id)) &&
      !isAnswerHandoff(m)
  );
}

/** The kinds of message the conversation draws (`MessageBubble`, and the
 *  question and approval forms in `ChatView`). Anything else — a model's
 *  `thinking`, a sub-agent's `subagent` record, whose card is drawn from its
 *  call — is drawn as nothing, and as an item of the list it was an empty row
 *  with a row's spacing that also split a run of folded steps in two
 *  (2026-12-15: "Wrote a file", "Ran a command", "Ran a command", each on a
 *  line of its own, far apart). */
const DRAWN: ReadonlySet<string> = new Set([
  "text",
  "tool_use",
  "tool_result",
  "tool_approval_request",
  "question_request",
  "question_answer",
  "question_withdrawn",
  "result",
  "notice",
  "error",
]);

/** How far a page of older messages moved the rows already shown, as the
 *  list's `firstItemIndex` must move to keep the reader where they were.
 *
 *  Not the number of messages the page added: a page can bring the call of a
 *  result that until then showed as a row of its own (its call was on the
 *  page), and that row leaves in the same update. Results follow their
 *  calls, so it is at the top of what was shown; what counts is where the
 *  first row that stays has gone. `before` and `after` are the rows of the
 *  transcript before and after the page landed; rows are compared by `key`
 *  (identity for a message, which the store keeps across a prepend; a folded
 *  run's last message, `foldSteps.itemKey`). */
export function prependShift<T>(
  before: readonly T[],
  after: readonly T[],
  key: (item: T) => unknown = (item) => item,
): number {
  const index = new Map<unknown, number>();
  after.forEach((m, i) => index.set(key(m), i));
  for (let k = 0; k < before.length; k++) {
    const i = index.get(key(before[k]));
    if (i !== undefined) return i - k;
  }
  return after.length - before.length;
}

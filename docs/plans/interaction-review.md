# Interaction review: buttons, menus and dialogs, on a desk and a phone

> **Status:** shipped — What a review of every page, menu and dialog found on 2026-12-11, at a desk and on a phone, in order: what loses the person's work, what is invisible, dangerous on a phone or said in Octopus's own words, then the rest.

Asked for by Archer on 2026-12-11. Every page, menu and dialog was screenshotted
at a desk (1280×860) and on a phone (iPhone 13, touch), with a real Claude turn
in the conversation, and each finding was checked against the code. The
screenshots were taken on branch `connectors-mcp` (`372815c`). Line numbers are
from that commit and will move; the component names will not.

Roadmap item 6. Each group is done when its screenshots, at a desk and on a
phone, show the fix, and a test fails without it.

## 1. First: what loses work, is invisible, dangerous on a phone, or broken

1. **On a weak network, a message is lost with everything typed in it.**
   Reported by Archer on 2026-12-11: a long message, Send, and both the message
   and the text are gone. `useWebSocket`'s `send` drops a frame whenever the
   socket is not `OPEN`, saying nothing, and `ChatView` empties the composer
   and the attachments right after calling it, whatever happened. A socket
   that still reads `OPEN` on a dead network loses the frame the same way, and
   no bubble is drawn until the server's `user_message` comes back, so nothing
   on screen says a message was ever sent.
   **Built (2026-12-13):**
   - **The message is shown at once, and says how it is doing.** Send puts it in
     the browser's outbox (`stores/outboxStore.ts`, moved by `lib/outbox.ts`)
     under a `client_id` the browser made, and draws it as the message it will
     be (`OutboxBubble.tsx`): "Sending…" until Octopus answers
     `message_received`, then plain; it gives way to the transcript when
     Octopus shows it back under that id (`user_message`, `queued`, `steered`
     carry it). With no answer in 10 s it fails: a red "!", "Not sent — Octopus
     didn't answer." (or Octopus's own reason, which is then not also added to
     the chat as an error), **Retry** and **Edit**.
   - **A failed message keeps everything.** Edit puts its text back in the box,
     ahead of anything typed since, with its files; that is also how one is
     dropped, so no button throws typed words away. Unacknowledged messages are
     kept in `localStorage`; after a reload each is asked about
     (`GET /api/sessions/{id}/client-messages`): one Octopus has is left to the
     transcript, the rest say "Not sent." and are never fired by themselves. The
     box's draft is kept per conversation (`lib/drafts.ts`), across a switch
     and a reload.
   - **While offline, Send still works.** A message waits ("Waiting for the
     connection — it goes as soon as you're back online"), waiting is never
     failing, and the waiting ones go in order when the socket reconnects; one
     that was on the wire unanswered when the socket dropped goes again. The
     composer says "Offline — what you send waits here…" while it is down.
   - **A retry is never taken twice.** `send_message` claims its `client_id` in
     `client_messages` (per session, kept 7 days, released when Octopus refuses
     the message so a Retry of a refused one is a new try); a repeat is
     answered `message_received` with `duplicate: true` and starts nothing. The
     browser then reads the transcript again, since whatever showed the first
     may have been lost with its answer.
   - **Tested on a network that fails:** `tests/test_client_messages.py` (ack,
     a repeat starts no second turn, a refused one may be retried, the id on
     every event that shows it, the ids kept a week, the reload question);
     vitest for every state, the storage and the bubble; and
     `web/e2e/weak-network.spec.ts`, which stands between the page and Octopus
     with `page.routeWebSocket` (Playwright's `setOffline` does not touch an open
     WebSocket): a lost frame fails, survives a reload as "Not sent." and Edit
     gives it back; with no connection a message waits; drafts per
     conversation; and, @llm, a message sent offline goes on reconnect and is
     answered, and one whose every answer is lost fails, is retried, and is
     shown once with one turn.
2. **A Connector is disconnected by one tap on a blank spot of a phone.**
   Disconnect and Replace credentials on a Connector's card appear only on
   hover, so on a phone they are invisible and still tappable; Disconnect acts
   at once, with no confirmation, at a desk too. `ConnectorsPage.tsx` (the card's
   `btn-connector-delete`, `btn-connector-credentials`; `disconnect()`). Give
   them the shared `btn-delete` class the touch rules reveal, ask before
   disconnecting ("Disconnect Lamp House? Its Agents lose its tools, and it has
   to be signed in to again"), and show an error that happens.
   **Built (2026-12-13):** both buttons carry `btn-delete` (shown on a touch
   screen) and show on keyboard focus; Disconnect asks first, in those words;
   a disconnect that fails says why in an alert, and the card stays.
   `ConnectorsPage.test.tsx`, `connectors.spec.ts` (No keeps it, Yes
   disconnects).
3. **An answer nobody gave is shown as the person's.** When a question expires,
   `AUTO_ANSWER_TEXT` (`server/sessions/base.py`) is drawn as a blue "You"
   bubble of ten lines, a whole phone screen. The server broadcasts `auto` but
   does not keep it on the message (`server/sessions/questions.py`), so after a
   reload it cannot be told apart. Keep it on the message, and draw it as one
   line, "No one answered in time, so Octo chose", with the text folded away.
   The question form should also say when it expires (30 minutes by default).
   **Built (2026-12-13):** the text lives in `server/auto_answer.py`, and a
   stored answer equal to it is marked `auto` when history is read
   (`db/history._as_message`), as `message.octo` is, so the history format
   gains no field. It is drawn as one line, "No one answered in time, so
   <Agent> chose.", with what it was told folded away. A question carries
   `expires_at`, and its form says "Unanswered, <Agent> goes on by itself at
   14:05." The form names its Agent, not "Claude" (a §3 item).
4. **On a phone, Settings and Archived sessions open under the drawer.** They
   only set state in `App.tsx`, and the drawer (z-100) stays open over the
   dialog (z-50). Close the drawer in the same step, or make both store actions
   as the Manage pages are, so a new menu item cannot forget.
   **Built (2026-12-13):** `openDialog` in the store, which puts the drawer
   away in the same step; `app.spec.ts` checks on a phone that a tap reaches the
   dialog.
5. **On a phone, names break one letter to a line.** `overflow-wrap: anywhere`
   on the page body (`index.css`) lets a flex or grid column shrink to one
   character: "Cla / ude / Cod / e" on Harness, "Antigrav / ity" in the Agent
   form. Use `overflow-wrap: break-word`, and let the Harness rows wrap.
   **Built (2026-12-13):** `.page-body` is `break-word`; a path or an address
   breaks anywhere in its own box (`.break-anywhere`, `.schedule-prompt`). That
   alone does not stop a squeezed flex child breaking letter by letter, so the
   Harness rows (credentials and CLIs) wrap instead of squeezing. `app.spec.ts`
   checks on a phone that nothing runs off a CLI row and every engine's name is
   one line.
6. **The home screen points at a "+" that is not there.** "Start a new one with
   + on an agent", but that "+" shows only on hover and never on a phone, while
   the "+" that is always shown, by AGENTS, makes a new Agent. Session rows are
   `div`s, so they cannot be reached by keyboard. `SidebarAgents.tsx`,
   `ChatView.tsx` (the empty state). Show the "+" on the open Agent and the
   selected row, give hover-only controls a `focus-visible` state, make session
   rows buttons, and put a "New session" button in the empty state.

   **Built (2026-12-13):** the empty state's "New session with <Agent>" (the
   Agent picked in the sidebar, else the system one) opens the sidebar's form,
   on a phone with the drawer open (`requestNewSession`). Session rows are
   focusable `role="button"` rows answering Enter and Space (a row holds its
   archive button, so it cannot be a `<button>`), with `aria-current`, and the
   archive button shows on focus. The Agent's own "+" became the three-dots
   menu (skills.md §7).
## 2. Next: Octopus's own words, and what is hard to find

7. **What a person reads is Octopus's wiring.** A question is framed by its raw
   `octox ask …` command and a JSON result; a Connector's tool is shown as
   `mcp__lamp_house_61f866__pick` and its result as `[{"type":"text"…`; Monitor
   shows `engine_pss_mb` and suggests `sqlite3`; the Agent form shows
   `system_prompt` and `tool_policy`; Connectors says "Fernet" and "Needs an
   OAuth client". `lib/octoCall.ts` (no card for `ask`), `MessageBubble.tsx`
   (tool name and result as given), `MonitorPage.tsx`, `AgentFormPage.tsx`,
   `ConnectorsPage.tsx`. A card for `ask` that stands in for its call, a
   Connector's tool as "Lamp House · pick", a result unwrapped and drawn with
   its call, plain labels, and operators' tips behind "For operators".
   **Built (2026-12-13):** `octox ask` draws `AskCard` in place of its shell
   call ("Octo asked you: …", or why it couldn't), its result row left to the
   card. A Connector's call is one row, "Lamp House · pick"
   (`lib/connectorTool.ts`, from the installation the name's id prefix points
   at), its answer unwrapped from the content blocks, previewed on the row and
   in full under its arguments when opened; its result row is not drawn
   separately. Monitor names each measure in words, and the CLI and `sqlite3`
   tip sits under "For operators". The Agent form's `system_prompt` /
   `tool_policy` tags and "through octox" are gone ("Instructions", "Allowed
   tools"); Connectors no longer says "Fernet" or "OAuth client".
8. **The engine chip is not what it looks like.** "Claude Code · host default ▾"
   reads as an engine switch and opens a list of sign-ins, and its dot is always
   the warning colour beside a green "Connected" (`CredentialPicker.tsx`). On a
   phone it is hidden and nothing takes its place (`index.css`), so a
   conversation's engine can be neither seen nor changed there. Call it
   "Sign-in", keep the warning colour for one that needs reconnecting, and show
   the engine on a phone as a small chip that opens the picker as a sheet.
   **Built (2026-12-13):** the chip reads "<engine> · Sign-in: <label>" and
   its menu "Sign-in for this conversation"; its dot is amber only for a
   sign-in that needs reconnecting (green for one that works, grey for the
   host's own). On a phone it stays, as the engine alone, and its menu keeps
   inside the screen (a dropdown held 8 px from the edges, not a sheet: it fits).
9. **`/model` and `/rewind` need Enter twice.** The first only completes the
   command (`ChatView.tsx`, `completeSlash`). A command that needs no argument,
   or one whose empty argument opens a picker, runs on the first Enter.
   **Built (2026-12-13):** a command marked `opensBare` (`/schedule`,
   `/model`, `/rewind`: each bare form opens something to choose in) runs on
   the first Enter or click; Tab still completes. A command that acts by itself
   (`/fork`, `/reset`) still completes first, so one stray Enter
   cannot fork or reset.
10. **Two pages have nothing to start with.** Schedules says to type `/schedule`
   and offers "Back to chat →" (`SchedulesPage.tsx`); Channels says "Connect an
   app" with nothing to tap when the server lists no tool that can connect
   (`ChannelsPage.tsx`). A "New schedule" button; and on Channels, why nothing
   can connect and where to change that.
   **Built (2026-12-13):** Schedules has "New schedule" (in the header and the
   empty page): an Agent and "when, and what to do", the words `/schedule`
   takes, through the same `from_text` route (`api/schedules.ts`, shared with
   the command). `/api/channels` says `needs_account` when an app that signs in
   is held back for want of an account, and the empty Channels page says so
   with "Create an account".
11. **An Agent's settings are hard to find.** A double-click on its row, which
    nothing says, or "Agent settings" in the account menu, which edits whichever
    Agent is open. The account menu has Account, Settings and Agent settings, and
    the Settings dialog shows the whole token in the clear (`SidebarAgents.tsx`,
    `SidebarAccount.tsx`, `SettingsDialog.tsx`). The three-dots menu of each
    Agent row (`skills.md` §7) is the way in; the Agent's name in the chat header opens it too;
    Settings joins the Account page; the token is behind "Show".
   **Built (2026-12-13):** the three-dots menu (skills.md §7), and the Agent's
   name and avatar in a conversation's header, open its settings; the account
   menu is "Account and settings", "Archived sessions" and "Sign out". The
   Settings dialog is now sections of the Account page (`BrowserSettings.tsx`):
   the server, the token masked until Show and copied with "Copied", changing
   the install token only while there are no accounts (the route refuses it
   after), and notifications.
12. **An Agent's form shows example text as if it were the Agent's own.** The
    grey "Production stability triage…" and a long SRE prompt read as Octo's
    real description and prompt; Octo's greyed-out name says no reason; "Denied
    tools" wants names a person cannot know (`AgentFormPage.tsx`). "e.g." hints
    under the fields, "Octo's name is fixed", and the tool lists under Advanced.
   **Built (2026-12-13):** no placeholder in a field; "e.g." under it. The
   system Agent's name says why it is fixed. The tool lists are under
   "Advanced: limit its tools", which says what a tool name is and opens by
   itself when either list has something in it.
13. **Grey text is too faint.** `--muted-foreground` (`#7f8ba0`, about 3.4:1 on
    white) and gray-600 (`#9aa6ba`, about 2.5:1) carry 10–12 px labels, hints
    and option descriptions (`styles/tokens.css`). At least `#667085` for text.
   **Built (2026-12-13):** `--gray-700` (and so `--muted-foreground`) is
   `#646f84`, 5:1 on white and 4.8:1 on the sidebar; `--gray-600` is for icons
   and dots only (3:1), and the 26 places that set text in it use 700.
   `styles/tokens.test.ts` reads tokens.css and holds every text grey to 4.5:1
   and 600 to 3:1.
14. **On a phone, a page's title goes before its count.** The header's meta is
    `shrink-0` (`PageHeader.tsx`), so titles read "Harn…", "Agen…", "M"; Monitor's
    window buttons are about 20 px tall (`MonitorPage.tsx`). The meta gives way
    first, and Monitor's picker moves into the page.
   **Built (2026-12-13):** the header's meta shrinks a hundred times faster
   than the title and truncates; Monitor's window picker is in the page, with
   36 px buttons, leaving Refresh in the header.
15. **On a phone, an Agent's Save is likely off the screen.** Inferred, not seen:
    for any Agent but Octo the header also has "Archive agent", and the actions,
    all `shrink-0`, need about 450 px of a 390 px screen (`AgentFormPage.tsx`).
    Checked with Weber open; the tabs and Archive move into the page on a phone.

   **Built (2026-12-13):** below `md` the Agent form's tabs and Archive, and
   the Application form's tabs, are drawn at the top of the page instead of
   the header (`hooks/useNarrow.ts`, so each control is drawn once), leaving
   Cancel and Save there; checked on a phone with a non-system Agent.

16. **An Agent's own working buries what it says.** Most of a transcript is
    a shell command and its output, a file read, an edit — and a person
    almost never wants them (Archer, 2026-12-14). Everything else must stay as
    it is: what anyone says, and what the Agent does beyond its own desk.

   **Built (2026-12-15):** each run of routine steps is one row — "Ran 3
   commands, edited 2 files", how many failed, and while the turn works what
   it is doing now — opened with a click into the same rows as before
   (`lib/foldSteps.ts`, `components/StepsRow.tsx`). Never folded: text,
   questions and answers, notices, errors; an `octox` call with a card (a
   background task, asking another Agent or the person, an artifact, an app,
   a skill); a Connector's or any MCP tool; a native sub-agent. A run is one
   item of the virtualized list, so a conversation still opens at its newest
   message, and a page of older messages that extends the run at the top
   moves the view by what it added (`prependShift` keys a run by its last
   message) — both held by `e2e/chat-scroll.spec.ts`. A run that grows while
   it is open stays open (kept by its calls' ids).
## 3. Smaller

- Copying the token says nothing; archiving a session cannot be undone and
  hides a failure (`SidebarAccount.tsx`, `SidebarAgents.tsx`): "Copied", and
  "Archived · Undo".
- The "Latest" pill covers the last line even at the bottom (`ChatView.tsx`).
- On a phone every message shows its time, and empty rows stack theirs
  (`MessageTime.tsx`, `index.css`): one per run of the same minute.
- Small or hidden targets on a phone: the drawer's button is 32 px
  (`PageHeader.tsx`); "+ working dir · engine" is 10.5 px text
  (`SidebarAgents.tsx`); "Rewind to here", an app link's "Open full width" and
  the file viewer's code toolbar are hidden and still tappable; an app's header
  icons have labels only on hover (`ApplicationView.tsx`).
- AgentBoard shows raw Markdown and cuts the start of a sentence
  (`apps/agent-board/app.js`).
- "Claude is asking", then "Octo asked" (`QuestionPrompt.tsx`); the typed answer
  does not submit on Enter.
- The application form's icon is an unlabelled box under "One-line goal"; the
  Agent form has a picker (`ApplicationFormPage.tsx`).
- A cut-off session name has no tooltip; Monitor's "30d" and Harness's green dot
  with nothing signed in say nothing true (`SidebarAgents.tsx`,
  `SidebarManage.tsx`).
- Monitor's table scrolls sideways with only a clipped number to say so.
- "Harness" is a word for engines that a person has to learn.

**Built (2026-12-13):**

- Copying the token is on the Account page and says "Copied" (§2.11).
  Archiving a session says "Archived <name>" with **Undo**, or why it could
  not (`stores/noticeStore.ts`, `NoticeBar.tsx`); a refused archive no longer
  takes the row away.
- The list's footer leaves room for the "Latest" pill while it shows.
- A message's time is marked `repeat` when the one before it was in the same
  minute; a touch screen shows only the first of a run, a hover still any.
- The drawer's button has a 44 px target; "+ working dir · engine" is 12.5 px;
  "Rewind to here", an app link's "Open full width" and a code block's toolbar
  show on a touch screen; on a phone an app's header icons are a "More
  actions" menu with their names.
- AgentBoard: the Ledger's one-line texts drop their Markdown before their
  lines are joined (`ledger.unmark`), and a reply's end starts at a sentence
  when one starts in the first two thirds of what fits. Rows written before
  keep their text until their session's next turn: its line breaks are already
  gone, so its marks cannot be told apart reliably.
- The question form names its Agent (§1.3), and a typed answer is sent with
  Enter (not the Enter that commits an IME's words).
- The application form's icon is the Agent form's picker ("Choose an icon").
- A session's name has its whole text as a tooltip; the Monitor row has no
  "30d"; the Engines row's dot is grey with no sign-ins.
- Monitor's tables keep their first column in view and say "more →" at the
  right edge until scrolled to it.
- "Harness" is "Engines" wherever a person reads it (the sidebar, the page,
  the Agent form, the 401 message, the brief an update's Agent is given); the
  code keeps its names. Archer first kept "Harness" for the rhythm of the
  Manage list's lengths — longer than Monitor, shorter than Channels — and took
  "Engines" once Monitor left the list (below).

**Follow-ups (Archer, 2026-12-13):**

- **An Agent's config is in tabs:** General (name, avatar, what it is for,
  instructions, engine and sign-in), Skills, Tools (what it can do through
  `octox`, Connectors, sub-agents, the tool limits under Advanced) and Sharing
  (who reads its work, Channels). One Save keeps every tab; a dot marks a tab
  with something unsaved; a skill card opens Skills, the row's Config opens
  General (`agentFormTab` in the store).
- **An Application row has a three-dots menu** like an Agent's, holding only
  what is usually done with an app: Open in side panel (when a conversation is
  open and the app is ready), Open in a new tab, Pin / Unpin. No Archive there.
- **Monitor is an application**, shipped with Octopus (`apps/monitor/`) for
  whoever operates the install (`BundledApp.admin_only`: installed for an
  admin, or the install before accounts; put away for anyone else), pinned to
  the sidebar, reading `/api/v1/monitor/overview`. The Manage page, its row and
  the old `/api/monitor` route are gone.


## 4. What works, and stays

The connector dialogs (catalog, an address first, "Use a key instead", the tool
and Agent lists); the question form (large options with descriptions, a typed
answer, Submit only when something is chosen); the slash menu; an Agent's
capabilities as plain sentences; one page header everywhere; on a phone, 16 px
fields, a large Send, Enter as a new line, a drawer that puts itself away, and
dialogs that fit and close.

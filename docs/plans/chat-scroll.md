# Chat scroll: open at the newest message, and stay there

> **Status:** shipped — A session opens at its newest message and stays there while the reader is at the bottom; late content has its size reserved; reconnects keep loaded pages; a 100-message window.

> **Implementation status: SHIPPED** (2026-11-27, to main; not yet deployed).
> `lib/stickToBottom.ts` + `hooks/useStickToBottom.ts` wired into `ChatView`
> (list, header and footer heights all watched; Virtuoso's `followOutput`
> off; `defaultItemHeight` 46, measured); `applyTranscript` merges; image
> dimensions recorded at upload (`server/image_size.py`) and backfilled at
> startup; thumbnails, markdown images, bg-task and delegation placeholders
> reserve their size; `models.MESSAGE_WINDOW = 100`; `e2e/chat-scroll.spec.ts`.
> The WebKit project is opt-in (`OCTOPUS_E2E_WEBKIT=1`) until the box has
> WebKit's system libraries.

Opening a session often leaves the view somewhere in the middle of the
conversation instead of at its newest message — most often in long sessions,
on every device. This plan records the cause as measured, and the fix.

---

## 1. The cause

A session is "parked" at its newest message once, when it opens
(`ChatView.tsx`, the park effect: `scrollToIndex("LAST")` re-issued for three
frames). After that, nothing keeps it there.

- The browser measures scroll position **from the top**. Parking sets it to
  "total height minus viewport". When something near the bottom then grows,
  the position stays the same distance from the top, and the bottom moves away
  from the screen.
- react-virtuoso (4.18.6) follows growth back to the bottom only in a 100 ms
  window after the item count changes (`followOutput`'s `SIZE_INCREASED`
  handler unsubscribes after `setTimeout(…, 100)`). Growth after that window
  is not followed.

Three things in a transcript grow after it is parked:

| Content | How it grows |
|---|---|
| Images: attachment thumbnails, images in markdown | No reserved size; a thumbnail is 0 px tall until it has downloaded |
| bg-task chips | The placeholder ("Loading bg task…") is one row; the chip, once its record is fetched, adds a second row with the last line of output |
| Delegation cards | A placeholder until the delegation record arrives (polled every 2 s), then an extra line |

Long sessions contain many of them, so the effect is frequent; every one that
grows after parking pushes the newest message further below the screen.

**Measured** (Playwright, sandbox, 2026-11-16): four images arriving 800 ms
after open left the view 900 px above the bottom, permanently. The same
transcript without late content parked at 0 px.

**Ruled out** by the same measurements, in a phone-sized touch viewport with
the CPU slowed 4×, on a 300-message transcript of long markdown, code and
tables — every case parked within 1 px of the bottom:

- first open, and reopening a session already in the store;
- the WebSocket dropping and reconnecting, which replaces the active
  session's transcript (what a backgrounded phone or tablet tab goes through);
- paging back to older messages, returning to the end, then reconnecting.

Length and device are therefore not causes in themselves; they multiply the
late-growing content. Not covered by the measurements: real iOS Safari (only
Chromium is installed on the box), and messages that arrive while a tab is
away; §9 closes both.

---

## 2. The rule

**While the reader is at the bottom, the conversation is anchored to its
bottom.** Anything that changes its height — a new message, streamed text, an
image arriving, a card filling in — keeps the newest content on screen. Once
the reader scrolls up, nothing moves the view until they come back.

This is the established pattern for chat lists (§2.1), and it replaces three
mechanisms that each did part of the job: the three-frame park, Virtuoso's
`followOutput`, and its 100 ms growth window.

Reserving the size of late content (§5) is the second half: it keeps the view
still for a reader who has scrolled up, where the bottom anchor does not apply.

### 2.1 Prior art, and where this differs

The design follows what the established implementations do, checked against
their code and documentation (2026-11-16):

- **[`use-stick-to-bottom`](https://github.com/stackblitz-labs/use-stick-to-bottom)**
  (StackBlitz), widely used in AI chat interfaces: a lock flag, a
  `ResizeObserver` on the content that scrolls to the bottom while locked, the
  lock released by scrolling up and re-engaged by scrolling back down to within
  70 px of the bottom, and no re-pinning while the reader is selecting text.
- **[assistant-ui's thread virtualization guide](https://www.assistant-ui.com/docs/guides/virtualization)**:
  with a virtualized list, own the scroll container and re-pin from a
  `ResizeObserver` while a sticky flag is set; leave the virtualizer's own
  auto-scroll off, because "the two scroll writers fight" while text streams.
- **[Stream's `VirtualizedMessageList`](https://getstream.io/chat/docs/sdk/react/v11/components/core-components/virtualized-list/)**
  is built on react-virtuoso and sets `defaultItemHeight` when message heights
  vary widely, so one tall first message does not skew every estimate.
- **CSS scroll anchoring (`overflow-anchor`)** would do part of this natively,
  but [Safari does not ship it](https://caniuse.com/css-overflow-anchor) — WebKit
  has tracked it since 2017 and it exists only behind a flag in Technology
  Preview. The iPhone and iPad are where this is read most, so it is not relied
  on.
- **[`VirtuosoMessageList`](https://virtuoso.dev/message-list/)**, react-virtuoso's
  chat list, anchors to the bottom natively but is commercially licensed.

**One deliberate difference.** `use-stick-to-bottom` treats any upward scroll as
the reader's, and ignores only the scroll events its own resizes cause. That
holds for a list where every message is mounted. In a virtualized list it does
not: Virtuoso corrects estimated item heights by writing `scrollTop` itself,
sometimes upward, and those writes would read as the reader leaving. So here a
scroll counts as the reader's only when it comes with the reader's input
(§3.2). `use-stick-to-bottom` also has no touch handling of its own; §3.2 does,
because the touch devices are the main ones here.

---

## 3. Stick to bottom

### 3.1 The state

A pure module, `web/src/lib/stickToBottom.ts`, holds the decision; `ChatView`
feeds it events and performs what it returns. Pure so that every transition is
unit-tested without a browser.

State: `{ stuck: boolean, settled: boolean, unseen: number, selecting: boolean }`.

The gap is `scrollHeight − scrollTop − clientHeight` of the scroller, computed
by the module's caller on every event; nothing depends on Virtuoso's own
at-bottom report.

| Event | Effect |
|---|---|
| Session opened (active id changes) | `stuck = true`, `settled = false`, `unseen = 0` |
| Content height changed | If `stuck`, not `selecting`, and the gap is over 1 px: scroll to the bottom |
| The gap reaches 1 px or less while `stuck` | The first time after open, `settled = true` |
| The reader scrolls **up** (§3.2) | `stuck = false` — however small the scroll, so reading the line just above the bottom is not undone |
| The reader scrolls **down** to a gap of 70 px or less, and the gesture has ended (§3.2) | `stuck = true`, `unseen = 0`, scroll to the bottom |
| A text selection inside the list starts | `selecting = true` |
| The selection ends (collapsed, or moved outside the list) | `selecting = false`; if `stuck` and the gap is over 1 px, scroll to the bottom |
| Message appended while not stuck | `unseen += 1` |
| The reader sends a message | `stuck = true`, scroll to the bottom |
| "Latest" button pressed (§6) | `stuck = true`, scroll to the bottom |

**Why 70 px to re-engage.** It is `use-stick-to-bottom`'s value, and on a touch
screen momentum rarely stops a fling at exactly the bottom; a tighter band
leaves a reader who came back to the end not following it.

**Why selection pauses it.** Streamed text grows the footer on every delta; a
re-pin then moves the content under a selection the reader is still dragging.
`selectionchange`, with the selection's anchor inside the list, drives
`selecting`.

### 3.2 Telling the reader's scroll from ours

Only the reader can unstick the view. A scroll caused by content growing, by
Virtuoso correcting an estimated item size, or by our own scroll-to-bottom must
never count — otherwise a correction above the viewport (which moves
`scrollTop`) would unstick a reader who never touched anything.

So unsticking needs **intent**. The scroller listens for the reader's input:

- `wheel` with `deltaY < 0`;
- touch: a `touchmove` whose finger moves down (the content scrolls up);
- keys, while the list has focus: `PageUp`, `ArrowUp`, `Home`, `Shift+Space`;
- `pointerdown` on the scroller, which covers dragging the scrollbar.

Intent is held while a touch or pointer is down, for 250 ms after a wheel or
key event, and — after a touch ends — until scroll events have stopped for
150 ms, because iOS keeps scrolling with momentum after the finger lifts.

A `scroll` event during intent is the reader's: `scrollTop` lower than at the
previous event is "scrolls up", higher is "scrolls down" (§3.1). A `scroll`
event without intent changes nothing. Re-engaging waits for the gesture to end
so that snapping to the bottom never fights a finger still on the screen.

### 3.3 Observing height

A `ResizeObserver` on each part of the scrolled height: Virtuoso's item list
(`ChatView` supplies Virtuoso's `List` component, so it can attach the
anchor's `listRef`), and the header and footer, which sit outside the list —
streamed text and the running indicator live in the footer (`ChatView`'s
`footer`), the "earlier messages" notice in the header. All three feed
"content height changed".

The observer reports after layout and before paint, so the view is back at the
bottom in the very frame the content grew in. Virtuoso's own
`totalListHeightChanged` is not used, and must not be: it reports a new total
*before* its spacers are in the DOM, so the gap read there is still the old
one — 0 — and nothing scrolls. The list then grows with no further event, and
the view stays a row short until the next streamed delta resizes the footer.
That is what a streamed turn's "keeps the view at the bottom" e2e caught on
2026-12-03 (a painted 17 px gap), after an earlier version of the same test
had been reading the gap between a delta and its correction.

Scrolling to the bottom goes through the list — `scrollToIndex({ index:
"LAST", align: "end" })`, §3.5. The first scroll lands on estimated sizes;
Virtuoso then renders and measures the last items, the height changes, the
observer fires, and the next scroll lands on real sizes. That loop converges in
a few frames and is what replaces the fixed three-frame park.

Anchored, a scroll the reader did not make that leaves the view off the bottom
— Virtuoso correcting an estimate moves `scrollTop` with no height change to
report it — is answered the same way: back to the bottom. Without it a session
could open a few px short of its end and stay there.

### 3.4 What it replaces in `ChatView`

- The park effect and its frame counter go.
- `followOutput` goes (`false`): following is the observer's job, and
  Virtuoso's smooth follow would compete with it.
- `initialTopMostItemIndex` stays: on a remount with messages already in the
  store it avoids one frame at the top.
- `defaultItemHeight` is set. Without it Virtuoso estimates every unmeasured
  message from the first one it measures, and a first message with an
  attachment or a long tool output skews the whole list. The value is the
  median message height over the longest real sessions, measured read-only from
  the deployed install's transcripts while implementing, and written next to
  the prop with how it was obtained.
- `atBottomStateChange` is no longer read for stickiness (§3.1 computes the gap
  itself); `atTopStateChange` stays, for paging back.
- `parked`, which arms paging back, becomes `settled`: paging is armed once the
  view has reached the bottom after opening, the same guarantee as today.

### 3.5 One writer of the scroll position

The anchor decides *when* to go to the bottom; the list does the going. It never
writes `scrollTop` itself while it has the list's handle.

Virtuoso keeps its own account of the scroll position, and on iOS WebKit (it
detects iPhone/iPad from the user agent) it handles the difference between
estimated and measured heights by holding it in an offset of its own and
applying it with its own `scrollBy` once scrolling settles. A `scrollTop`
written underneath disagrees with that account, and Virtuoso puts it back.
Measured under mobile Safari's engine, on a 160-message session whose
assistant messages are long: the anchor wrote 22,450, Virtuoso wrote 6,658,
every ~50 ms, and the view stayed 15,792 px short of the end. The same session
in Chromium opened at the bottom, which is why no Chromium test saw it.

| To the bottom by | Mobile Safari | Chromium |
|---|---|---|
| `scrollTop = scrollHeight` | 15,792 px short | at the bottom |
| `handle.scrollTo({ top })` | 15,792 px short | at the bottom |
| `handle.scrollToIndex({ index: "LAST", align: "end" })` | at the bottom | at the bottom |

`scrollToIndex` to the last item aligned to its end adds the footer's height
(react-virtuoso 4.18, the `align === "end"` branch: `ut === gt && (St +=
footerHeight)`), so streamed text in the footer is in view too. Before the
list's handle exists there is nothing to scroll; the hook falls back to the
scroller for that case only.

---

## 4. A snapshot never removes what is held before its window

`applyTranscript` replaces a session's messages with the snapshot. When older
pages had been loaded (paging back), the replacement removes them from the
front of the list while `firstItemIndex` still accounts for them, so Virtuoso's
indices no longer match the data. The measurements did not catch a visible
jump from this, but the state is inconsistent and the next prepend computes
from it.

The snapshot is authoritative for its own range and says nothing about what
lies before it. So `applyTranscript` **merges**:

- keep the held messages with `seq` below the snapshot's `oldest_loaded_seq`;
- take the snapshot for everything from there on;
- keep the held `oldestSeq` and `hasMoreMessages` when held messages were kept,
  since they describe the older end.

The front of the list then only ever changes through `prependMessages`, which
already adjusts `firstItemIndex` in the same tick. It applies to all three
callers: opening a session, the reconnect refetch, and the archived viewer.

---

## 5. Reserve the size of what arrives late

### 5.1 Attachment images

The server records an image's dimensions when it is uploaded, and the
thumbnail renders at its final size before a byte has arrived.

- `AttachmentMetadata` gains `width` and `height` (optional ints). It is stored
  as JSON on the message row, so there is no schema change.
- `server/attachments.py` reads them from the file header — PNG (`IHDR`), JPEG
  (`SOFn`), GIF, WebP (`VP8`, `VP8L`, `VP8X`) — with a stdlib parser rather
  than a new dependency for four headers.
- **JPEG orientation:** browsers apply EXIF orientation (`image-orientation:
  from-image` is the default), so orientations 5–8 swap width and height. Phone
  photos are exactly this case.
- Anything unparsed (HEIC, SVG, a truncated file) has no dimensions and falls
  back to a fixed box (below).
- **Existing attachments:** a backfill at startup fills in the dimensions of
  every image attachment already referenced by a message, read from its file
  on disk. It lives in `server/attachments.py` and is called from the
  lifespan, not among the `_migrate_*` steps in `server/db/base.py`, because it
  reads files and those steps only touch the database. Idempotent: it skips
  entries that already have dimensions, and leaves missing files alone.
- `MessageBubble`'s thumbnail computes its box from the dimensions and the
  existing limits (160 px tall, 16 rem wide, contained) and sets it as an
  explicit `width`/`height`. Without dimensions it renders a fixed 160 px-tall
  box with the image contained in it.

### 5.2 Images in markdown

An agent's markdown image has no known size. `MessageBubble` gives the markdown
renderer an `img` component that places it in a fixed-height frame (240 px,
full width, `object-fit: contain`), opening the full image on click. Today such
an image renders at its natural size, which can be anything.

### 5.3 bg-task chips

The placeholder takes the shape of the collapsed chip: the header row **and**
the output row, the second one empty. The "Waiting for bg task to register…"
placeholder takes the same shape. Expanding a chip remains a height change, but
one the reader caused.

### 5.4 Delegation cards

The placeholder renders the card's full layout — name, status, request line
and the reply line — with the values it does not have yet left blank.

---

## 6. A way back to the newest

When the view is not stuck, a "Latest ↓" button floats above the composer,
with the count of messages that arrived since the reader left the bottom
(`unseen`). Pressing it scrolls to the bottom and sticks. It disappears once
the view is stuck again. On a phone it is a 44 px touch target (`mobile.md`).

---

## 7. Open with 100 messages, not 200

`MESSAGE_WINDOW` drops from 200 to 100. The window exists to make opening fast
(`polish-2026-09.md` §4 B2), and with long tool output a message is often tens
of kilobytes. Rendering cost does not depend on it — the list renders only what
is on screen — but transfer, parsing and the store do. Paging back fetches the
same size, so reading older history is unchanged apart from one more fetch per
100 messages.

The value is declared twice today: `MESSAGE_WINDOW` in `routers/sessions.py`
and a copied `_ARCHIVED_MESSAGE_WINDOW` in `sessions/lifecycle.py`. It moves to
one constant in `server/models.py`, next to the response models that describe
the window, and both import it.

---

## 8. Files

| File | Change |
|---|---|
| `web/src/lib/stickToBottom.ts` | New: the state module of §3.1 |
| `web/src/components/ChatView.tsx` | Intent listeners, the two observers, the button; the park effect and `followOutput` removed; `parked` → `settled` |
| `web/src/lib/transcript.ts` | `applyTranscript` merges (§4) |
| `web/src/components/MessageBubble.tsx` | Thumbnail box from dimensions; markdown `img` frame |
| `web/src/components/BgTaskChip.tsx` | Placeholders in the collapsed chip's shape |
| `web/src/components/AgentDelegationRequestCard.tsx` | Placeholder in the card's shape |
| `server/attachments.py` | Header parser; dimensions on upload; the startup backfill |
| `server/models.py` | `AttachmentMetadata.width`/`height`; `MESSAGE_WINDOW = 100` |
| `server/routers/sessions.py`, `server/sessions/lifecycle.py` | Import the one constant |
| `server/main.py` | Call the backfill in the lifespan |

---

## 9. Tests

**Frontend unit (vitest)**

- `stickToBottom`: every transition in §3.1, including that a height change
  while not stuck or while selecting does nothing, that a scroll without intent
  never unsticks, that a small upward scroll unsticks and does not re-engage
  until the reader scrolls down within 70 px, and that re-engaging waits for
  the gesture (and its momentum) to end; and that, anchored, a scroll without
  intent that leaves a gap goes back to the bottom.
- `useStickToBottom`: going to the bottom calls the list's `scrollToIndex` and
  writes `scrollTop` not once (§3.5); with no handle yet, it falls back to the
  scroller.
- `applyTranscript`: a snapshot keeps held messages older than its window and
  keeps the older-end cursor; with nothing older held it replaces as today.
- Thumbnail box: computed size from dimensions, for landscape, portrait and
  oversized images, and the fixed box without dimensions.

**Backend (pytest)**

- The header parser on PNG, JPEG (each EXIF orientation), GIF and the three
  WebP variants, plus truncated and non-image input (no dimensions, no error).
- An upload records dimensions; a non-image does not.
- The backfill fills existing rows, is idempotent, and skips missing files.
- Opening returns 100 messages, and a page back returns the 100 before them.

**E2E (Playwright), `web/e2e/chat-scroll.spec.ts`**

Cases 3, 8 and 9 need a real turn — streamed text comes only from one, and a
message can only be sent over the socket, which starts one — so they sit in a
describe titled `@llm`. The rest need no model and run in the fast bucket.

Each case asserts the gap to the bottom (`scrollHeight − scrollTop −
clientHeight`), not that the last message is "visible":

1. Images that arrive late (a route delayed by 800 ms): the gap is within 2 px
   after they load.
2. bg-task chips whose records arrive late (the `bg-tasks` route delayed): the
   same.
3. Streamed text growing in the footer keeps the view at the bottom.
4. Scrolled up, then late content grows below: the message at the top of the
   screen does not move.
5. Scrolled up: the "Latest" button appears with its count; pressing it
   returns to the bottom and it disappears.
6. The socket drops and reconnects while at the bottom, and while scrolled back
   through older pages: at the bottom it stays there; scrolled back, the
   message on screen stays on screen and the older pages are still loaded.
7. Touch: a phone viewport (`isMobile`, `hasTouch`), a downward finger drag
   unsticks, and content growth afterwards does not move the view; a fling back
   that stops within 70 px of the bottom re-engages once it has stopped.
8. Selecting text in the last message while text streams: the selection stays
   where it is until released, then the view returns to the bottom.
9. Messages that arrive while the tab is away: with the first page's socket
   closed, a second page sends to the same session; after the first page
   reconnects, the new message and its reply are at its bottom.
10. Touch paging: a phone viewport, a 160-message session with long assistant
    messages (100 open, 60 behind). It opens at the bottom; finger drags reach
    the top. The older page's response is held until the screen has settled,
    then released: the message being read is at the same place after it
    lands (measured 0 px in both engines). The first message is reachable and
    there once, and "Latest" shows. Positions are read once the list is at
    rest: on iOS WebKit, mid-correction (§3.5), they read thousands of px off
    for a frame or two, and whether a device paints that is for the devices
    below to show.

Cases 1, 5, 7 and 10 also run under **WebKit** in a mobile-Safari profile
(`iPhone 13`), since the iPhone and iPad are where this is read most — and
case 10 is how §3.5 was found. The profile is opt-in (`OCTOPUS_E2E_WEBKIT=1`)
because WebKit needs system libraries: `npx playwright install webkit`, then
`sudo npx playwright install-deps webkit`. Without root,
`OCTOPUS_E2E_WEBKIT_EXECUTABLE` names a launcher that puts libraries unpacked
from the same packages (`apt-get download`, `dpkg -x`) on the path; WebKit's
own launcher overwrites `LD_LIBRARY_PATH`, so setting it outside does nothing.

The end-to-end cases do not reliably reproduce §3.5's fight — it depends on
timing, and with `scrollTop` written directly case 10 still passed on some
runs — so the rule is pinned by the `useStickToBottom` unit test, which fails
on every run without it.

WebKit has no `Touch` constructor, so the spec's touches are plain events of
the same type there; the anchor reads only that a finger is down. Playwright
has no mouse wheel in mobile WebKit, so drags there are `scrollTop` writes
inside a touch — the same scroll events a finger produces. Momentum after a
real fling is what neither engine reproduces, and is left to the devices
below.

The two existing scroll tests (`new-features.spec.ts`: "opens at the newest…"
and "renders long conversation…pins to bottom") change their "last message is
visible" assertion to the same gap assertion.

**On the user's devices**, after shipping: a long real session opened on the
iPhone, the iPad and the PC, each landing at the newest message.

---

## What this defers

- **Restoring the last reading position per session.** Some products reopen a
  conversation where it was left rather than at the newest message. Octopus
  keeps opening at the newest; changing that is a product decision, not part of
  this fix.
- **`VirtuosoMessageList`**, react-virtuoso's commercially licensed chat list,
  which anchors to the bottom natively. §3 gives the same behaviour on the free
  list.

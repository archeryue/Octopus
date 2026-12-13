# Interface principles: one product on a desk, an iPad and a phone

The rules every change to Octopus's interface follows. They are what
`plans/console-redesign.md`, `plans/mobile.md`, `plans/interaction-review.md`
and `plans/chat-scroll.md` found the hard way, kept here as standing rules
rather than as the history of one change. A change that breaks one either
fixes it in the same change or says here why the rule moved.

Archer, 2026-12-13: *PC, iPad and phone must all be supported. Nothing core
may be missing, or impossible to use, on a phone.*

## 1. Three surfaces, all first

Octopus is used from a laptop, an iPad and a phone, often on the same
conversation within the hour: started at the desk, checked from a bus. None of
them is a reduced version of another.

**Everything core is reachable and usable on every one of them.** Core means:
reading and writing a conversation, answering a question or a Confirm,
starting and stopping work, opening an app or an artifact, an Agent's
settings, Schedules, Connectors, Channels and Engines, signing in. If a thing
can be done at the desk, it can be done on a phone; it may take a tap more,
never a desk.

What a smaller screen may give up is *context*, never *function*: a header
drops its leading crumbs before it drops a button (`mobile.md` §4), and
nothing that acts moves into a place nobody can find.

## 2. Three triggers, kept apart

| trigger | governs | why apart |
|---|---|---|
| `max-width: 768px` | **layout**: the sidebar becomes a drawer, headers shed context | |
| `hover: none` | **input**: hit areas, and what hover would reveal | an iPad is wide *and* touch: desk layout, touch input |
| `env(safe-area-inset-*)` | **hardware**: notch, home indicator | |

Never use width to mean "touch" or the reverse. An iPad in landscape has the
desk layout and no hover; a laptop with a touchscreen has hover. Every rule
about what is *shown* on touch lives under `@media (hover: none)`, every rule
about *where things go* under `max-width`.

## 3. Hover is not a way in

Anything revealed by hover needs a way in without it, or it does not exist on
a touch screen.

- **In a list with a selection, an action shows on the row you chose and on
  no other.** Choosing a session or an app is selecting it; choosing an Agent
  is unfolding its conversations. A column of buttons down every row is noise
  under the thumb, and the selection says "this one" exactly as hover does.
  Two taps for an action on a row, never zero and never none.
  (`.session-item.active`, `.application-item.active`, `.agent-item.expanded`
  in `index.css`; the three-dots menus since 2026-12-13.)
- **Hidden is also untappable.** A button at `opacity: 0` still takes taps:
  the row's right edge would open a menu nobody can see instead of the row.
  Hide with `pointer-events: none` as well; an open menu stays visible.
- **In a list without a selection** (credential cards, schedule rows), one
  action per item is what the list is for: it shows on every item.
- **Information is not an action.** A message's time is shown, quieter, not
  hidden (`interaction-review.md` §3).

## 4. Menus hold what is usually done, in the order it is done

A row's three-dots menu holds the common actions only, most used first
(Archer, 2026-12-13): an Agent's is New chat, Config, Unpin; an app's is Open
in side panel, Open in a new tab, Unpin. Rare and destructive actions —
Archive — live on the thing's own page, behind its own confirmation, not one
tap from a sidebar row. Rows of the same kind of thing have menus of the same
shape.

## 5. One name for one thing, in the person's words

- **One name everywhere.** The panel beside a conversation is *the side
  panel*: on the menu, on every card's label and tooltip, and in what `octox`
  tells an agent, so an agent says to its person what the interface says.
  Renaming a thing renames it everywhere in the same change.
- **The person's own names first.** A sign-in is shown by the name its person
  gave it; the engine's name only where they gave none. What engine and whose
  sign-in go in the title and the menu's heading, not on the chip.
- **No internal words on screen.** A query's column name, a capability's key,
  a route — each gets the words a person would use (`interaction-review.md`
  §2.7).
- **Say a thing once.** A card that says everything its result can say,
  refusal included, replaces the raw result row under it.

## 6. Alignment is measured, not eyeballed

Controls that read as a column line up to the pixel: every sidebar row's
three-dots sits under its section's "+". Borders count — a row with a 1px
border (kept transparent so selecting it moves nothing) needs 1px less
padding than one without. An alignment that matters has an e2e test that
measures it (`app.spec.ts`, "each row's dots sit under its section's +").

## 7. Dense, with targets a finger can hit

The console is dense on purpose: 18px icons, 13–14px text. Targets are not:
on touch a hit area grows past its box with a pseudo-element to at least
38px, rows get an `:active` state because `:hover` never fires, everything
tappable has `touch-action: manipulation`, and every field is at least 16px
so iOS does not zoom into it (`mobile.md` §3, §5).

## 8. The reader's place is theirs

Nothing that arrives moves what the person is reading. Older messages loading
above, a card filling in, an image arriving: the message on screen stays on
screen, and the view follows new output only while the reader is at the
bottom (`chat-scroll.md`). Whatever a list renders from — the rows and where
they start — changes in one update, so no frame can show one without the
other (`headShift`, 2026-12-13).

## 9. The interface depends on nobody else's servers

Everything the page needs to draw itself — scripts, styles, fonts, icons — is
served by Octopus. Google Fonts was removed on 2026-12-13: mainland China
cannot reach it, so the page there waited on a request that never finished
and Chinese text never got its font. A new dependency is bundled, not linked.
`fonts.spec.ts` fails for any request to another host while signing in.

## 10. Testing it

- **Touch is tested as touch.** A touch test sets `isMobile` and `hasTouch`
  and first asserts `matchMedia("(hover: none)")`; a narrow viewport alone
  matches the layout rules and none of the input rules, which is how a rule
  once shipped revealing every row's delete button.
- **Three sizes:** a phone (390×844), an iPad (1180×820, touch), a desk.
- **Measure what must line up, and that nothing overflows** sideways at
  320–412px.
- **Look at it on the device.** A screenshot from a real iPad or phone is
  evidence a test was missing; the fix comes with the test that would have
  caught it.

## Checklist for a change to the interface

1. Can every new action be reached and done on a phone, an iPad and a desk?
2. Does anything appear only on hover? Then what shows it on touch — and is
   it untappable while hidden?
3. Is anything new named differently from the same thing elsewhere, or in
   words a person would not use?
4. Does a menu gain a rare or destructive item? It belongs on the page.
5. Does anything line up with something else? Is that measured?
6. Can arriving data move what the person is reading?
7. Does the page now fetch anything from another host?
8. Are the touch, iPad and phone cases in the tests?

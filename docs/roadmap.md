# Roadmap — back in the US (from 2026-12)

What to build when Archer is back in the US, in his order. Each item links to
the plan that holds its design; this page is the list, not the design.

What was here before and is finished: the multi-tenancy gaps
([`plans/multi-tenancy-gaps.md`](plans/multi-tenancy-gaps.md), every item
fixed), the Runtime architecture through `runtime-2.0`
([`plans/runtime-providers.md`](plans/runtime-providers.md) — files, offline,
history in the runtime and the wire protocol; the first remote provider,
[Octopus-Runtime](https://github.com/archeryue/Octopus-Runtime), implements it
in its own repository), and chat scroll
([`plans/chat-scroll.md`](plans/chat-scroll.md)).

Suggested sequencing, by dependency rather than by number:

1. Item 2, step 1 first: it is step 0 of item 1.
2. Then item 1.
3. Item 3 after item 2, step 1: device control is part of `octo` and stands on
   its interface layer, bearers and scopes.

---

## 1. The Router architecture

Plan: [`plans/agent-router-and-channels.md`](plans/agent-router-and-channels.md) §7.

1. The **Ledger**, and the **Board as an official Application**: bundled
   Applications, app scopes.
2. The **Agent Chat** and the **Router**: worker mode of delegation, slots,
   reclamation, rotation.
3. **Channels**: the adapter framework, one external source (GitHub or an IM),
   Threads and subscriptions.
4. Router **notes** to hand-made sessions, and **hand-over**.
5. **Watchdog**.
6. **Ontology**, with its own plan and official Application.

Invariant at every step: a hand-made session's time-to-first-token and per-turn
tokens do not change, enforced by a regression test.

## 2. `octo` — the CLI and its interface layer

Plan: [`plans/octo-cli.md`](plans/octo-cli.md) §3.

1. `/api/v1` for what exists (sessions, agents, schedules, bg, monitor), with
   scopes and tenant checks; `octo` over it; the session bearer and base URL in
   every turn's environment.
   *Done when* the nightly SRE check runs on `octo` alone.
2. Ledger and Board routes, built on it from day one.
3. Application permissions: manifest scopes, confirmation, scoped app tokens.
4. MCP namespaces re-pointed at the interface layer; measure which pure-data ones
   retire.
5. Ontology routes.
6. A static binary, when a VM image wants it.

## 3. Devices

Plan: [`plans/devices.md`](plans/devices.md) §6. Starts after `octo` step 1 (item 2).

1. Shell devices: the `octod` daemon (pairing, outbound connection, `exec`,
   files, forward), the device registry and per-Agent grants, `octo device …`,
   Ledger records.
2. Long jobs on devices (`octo bg run --device`), queueing for offline devices,
   phone approvals for sensitive actions.
3. Phones as capability devices.
4. Cloud device providers, Lambda first.

A Device is never a Runtime: a Runtime is always online, a Device may go
offline at any time, and the two get different designs.

"""What tokens would cost at each provider's API list price (usage.md §5).

A subscription has no per-token price, so a usage record's money is an
*equivalent*: the same tokens at the provider's published list price, the unit
the published measurements of plan limits use. Nothing here is a bill.

Sources, per million tokens, standard tier:

- Anthropic — the model table of Anthropic's API documentation (cached
  2026-11-03). Cache writes are 1.25× input for 5 minutes and 2× for an hour;
  cache reads are per model. Claude's own `costUSD` is on this basis
  (`costBasis: "list"`), and a turn priced here matched it on 2026-12-23.
- Google — the Gemini API pricing page (aistudio.google.com/docs/pricing),
  read 2026-12-23. Gemini bills no cache write; reads are its context-cache
  price.
- OpenAI — the API pricing page (developers.openai.com/api/docs/pricing),
  read 2026-12-23, short-context rates. No cache write is billed; reads are
  "cached input".

A model is found by its exact id, else by the longest family id it starts
with (`gemini-4-neon-high` → `gemini-4-neon`, `claude-opus-5-5-20261101` →
`claude-opus-5-5`); one this table does not know is left unpriced, never
guessed.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..harness import TokenCounts


@dataclass(frozen=True)
class Price:
    """Dollars per million tokens."""

    input: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float
    output: float


def _anthropic(inp: float, out: float, read: float) -> Price:
    return Price(input=inp, cache_write_5m=inp * 1.25, cache_write_1h=inp * 2, cache_read=read, output=out)


def _flat(inp: float, out: float, read: float) -> Price:
    """A provider that bills no cache write: written tokens cost as input."""
    return Price(input=inp, cache_write_5m=inp, cache_write_1h=inp, cache_read=read, output=out)


PRICES: dict[str, Price] = {
    # Anthropic
    "claude-fable-5-2": _anthropic(8.00, 40.00, 0.20),
    "claude-mythos-5-2": _anthropic(8.00, 40.00, 0.20),
    "claude-fable-5-1": _anthropic(10.00, 50.00, 0.25),
    "claude-mythos-5-1": _anthropic(10.00, 50.00, 0.25),
    "claude-fable-5": _anthropic(10.00, 50.00, 1.00),
    "claude-mythos-5": _anthropic(10.00, 50.00, 1.00),
    "claude-opus-5-5": _anthropic(4.00, 20.00, 0.20),
    "claude-opus-5": _anthropic(5.00, 25.00, 0.50),
    "claude-opus-4-8": _anthropic(5.00, 25.00, 0.50),
    "claude-opus-4-7": _anthropic(5.00, 25.00, 0.50),
    "claude-opus-4-6": _anthropic(5.00, 25.00, 0.50),
    "claude-sonnet-5-5": _anthropic(2.00, 10.00, 0.10),
    "claude-sonnet-5": _anthropic(2.00, 10.00, 0.20),
    "claude-sonnet-4-6": _anthropic(3.00, 15.00, 0.30),
    "claude-haiku-5-5": _anthropic(0.10, 0.50, 0.01),
    "claude-haiku-4-5": _anthropic(1.00, 5.00, 0.10),
    # Google
    "gemini-4-carbon": _flat(4.00, 20.00, 0.20),
    "gemini-4-neon": _flat(3.00, 15.00, 0.15),
    "gemini-4-hydrogen": _flat(1.50, 7.50, 0.075),
    "gemini-3.8-flash": _flat(0.75, 3.75, 0.075),
    "gemini-3.6-flash": _flat(0.75, 3.75, 0.075),
    "gemini-3.5-flash-lite": _flat(0.30, 2.50, 0.03),
    "gemini-3.1-pro-preview": _flat(2.00, 12.00, 0.20),
    "gemini-3.1-flash-lite": _flat(0.25, 1.50, 0.025),
    "gemini-3-flash-preview": _flat(0.50, 3.00, 0.05),
    # OpenAI
    "gpt-6.3-astra": _flat(8.00, 40.00, 0.40),
    "gpt-6.2-astra": _flat(8.00, 40.00, 0.40),
    "gpt-6-astra": _flat(10.00, 50.00, 1.00),
    "gpt-6.2-sol": _flat(2.00, 10.00, 0.10),
    "gpt-6.1-sol": _flat(2.00, 10.00, 0.10),
    "gpt-6-sol": _flat(2.00, 10.00, 0.20),
    "gpt-6.1-terra": _flat(1.00, 5.00, 0.05),
    "gpt-6-luna": _flat(0.10, 0.50, 0.01),
    "gpt-5.6-sol": _flat(5.00, 30.00, 0.50),
    "gpt-5.6-terra": _flat(2.00, 12.00, 0.20),
    "gpt-5.6-luna": _flat(0.20, 1.20, 0.02),
    "gpt-5.5": _flat(5.00, 30.00, 0.50),
    "gpt-5.4": _flat(2.50, 15.00, 0.25),
    "gpt-5.4-mini": _flat(0.75, 4.50, 0.075),
    "gpt-5.4-nano": _flat(0.20, 1.25, 0.02),
    "gpt-5.3-codex": _flat(1.75, 14.00, 0.175),
    "gpt-5.2": _flat(1.75, 14.00, 0.175),
    "gpt-5.1": _flat(1.25, 10.00, 0.125),
}

# Longest first, so `gpt-5.4-mini` wins over `gpt-5.4` for `gpt-5.4-mini-x`.
_FAMILIES = sorted(PRICES, key=len, reverse=True)


def price_for(model: str | None) -> Price | None:
    """The list price of `model`, or None when this table does not know it."""
    if not model:
        return None
    key = model.strip().lower()
    if key in PRICES:
        return PRICES[key]
    for family in _FAMILIES:
        if key.startswith(family + "-") or key.startswith(family + "@"):
            return PRICES[family]
    return None


def list_cost(model: str | None, counts: TokenCounts) -> float | None:
    """`counts` at `model`'s list price, in dollars; None when unpriced."""
    p = price_for(model)
    if p is None:
        return None
    return (
        counts.input * p.input
        + counts.cache_write_5m * p.cache_write_5m
        + counts.cache_write_1h * p.cache_write_1h
        + counts.cache_read * p.cache_read
        + counts.output * p.output
    ) / 1_000_000

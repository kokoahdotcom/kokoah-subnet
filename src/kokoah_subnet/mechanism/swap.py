"""The swap track's scores (specification section 17), as pure functions.

A Kokoah Swap trade settles with two hash locks under one hash: one on an outside EVM chain (`HashEscrow`), one on
Bittensor's EVM (`HashPayIn`). The validator checks each trade on chain (`validator/swap.py`) and hands the facts
here. A settled trade scores `size × swap_reward_rate × speed`, where the size is the USD value of the coin locked on
the outside chain and the speed factor is up to `1 + swap_speed_bonus` for a filler that locks at once. A trade that
did not pay the fee, a fill more than `swap_max_spread_bps` worse than the pool after the fee, and a coin validators
do not price score nothing. The day's scores earn `swap_emission_per_scored_usd` each, in alpha at the day's price:
at most `swap_most_per_usd` of a trade's size at that price, less than its fee, so trading with oneself loses money.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .params import Params

SPREAD_ROUNDING = 1e-6  # whole-unit rounding of a quote exactly at the limit


@dataclass(frozen=True)
class SwapTrade:
    """One trade as the validator verified it."""

    trade_id: str  # the hash both locks share
    kind: str  # "pay_in" (the customer pays a coin for TAO, alpha or Gamma) or "cash_out" (the reverse)
    filler: str  # the filler's EVM address, lowercase
    hotkey: str | None  # the miner hotkey the fill pays (section 17: the filler's coldkey), None: not a miner
    size_usd: float  # the coin locked on the outside chain, in USD at its lock
    improvement: float  # what the customer got against the pool after the fee: -0.01 is 1% worse
    seconds: float  # how long after the customer's lock the filler locked
    fee_paid: bool
    reason: str | None = None  # why the trade failed a check: it scores nothing


def speed_factor(seconds: float, params: Params) -> float:
    return 1 + params.swap_speed_bonus * max(0.0, 1 - max(0.0, seconds) / params.swap_speed_window_s)


def within_spread(improvement: float, params: Params) -> bool:
    return improvement >= -params.swap_max_spread_bps / 1e4 - SPREAD_ROUNDING


def trade_score(t: SwapTrade, params: Params) -> float:
    """A trade's score in USD (section 17)."""
    if t.reason is not None or t.hotkey is None or not t.fee_paid or t.size_usd <= 0:
        return 0.0
    if not within_spread(t.improvement, params):
        return 0.0
    if t.kind == "cash_out" and not params.swap_score_cash_outs:
        return 0.0
    return t.size_usd * params.swap_reward_rate * speed_factor(t.seconds, params)


def swap_scores(trades: Iterable[SwapTrade], params: Params) -> dict[str, float]:
    """The day's score per miner hotkey; each trade id counts once, for its first entry that passed the checks: an entry
    that failed them (a wrong list row) never hides a valid one (a miner's addition of the same trade)."""
    seen: set[str] = set()
    out: dict[str, float] = {}
    for t in trades:
        if t.reason is not None or t.trade_id in seen:
            continue
        seen.add(t.trade_id)
        s = trade_score(t, params)
        if s > 0 and t.hotkey is not None:
            out[t.hotkey] = out.get(t.hotkey, 0.0) + s
    return out


def swap_emission_alpha(scores: Mapping[str, float], price_usd: float, params: Params) -> float:
    """`E_d`: what the day's scores earned, in alpha at `price_usd` (the safe price, section 17). No price, nothing."""
    total = sum(v for v in scores.values() if v > 0)
    if total <= 0 or price_usd <= 0:
        return 0.0
    return total * params.swap_emission_per_scored_usd / price_usd

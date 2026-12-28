"""The skill reward from `weekly_skill_from` on (specification section 7b): the last seven days alone.

    V, F   credited perpetual notional and credited builder fees of the last `week_days` days, today included
    P      the account's profit after fees over the same days
    P'     min(P, (P - best) / (1 - week_best_day_share))      the best day is at most that share of what counts
    score  min(P', F) when V >= week_min_volume_usd, else 0    USD

A day pays at most `score / week_days`, so over time an account's skill reward is never more than the builder fees it
paid. Only days after the account joined count, and no day before the last `week_days` is read.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .params import Params


@dataclass(frozen=True)
class WeekScore:
    volume_usd: float
    fees_usd: float
    profit_usd: float | None  # None: a day's profit is unknown, and it is never estimated
    counted_profit_usd: float  # after the best-day rule
    score_usd: float
    reason: str | None  # why there is no score


def counted_profit(days: Sequence[float], params: Params) -> float:
    """The days' profit, of which the best day may be at most `week_best_day_share`; never below 0."""
    total = sum(days)
    rest = total - max(days, default=0.0)
    return max(0.0, min(total, rest / (1 - params.week_best_day_share)))


def week_score(profits: Sequence[float | None], volume_usd: float, fees_usd: float, params: Params) -> WeekScore:
    """`profits`: the profit after fees of each of the last `week_days` days since joining (None: unknown)."""
    known = [p for p in profits if p is not None]
    total = sum(known) if len(known) == len(profits) else None
    counted = counted_profit(known, params) if total is not None else 0.0
    reason = None
    if not volume_usd >= params.week_min_volume_usd:
        reason = f"under ${params.week_min_volume_usd:,.0f} of volume in {params.week_days} days"
    elif total is None:
        reason = "a day's profit is unknown"
    elif not total > 0:
        reason = f"no profit after fees in {params.week_days} days"
    elif counted <= 0:
        reason = "all the profit came from one day"
    elif not fees_usd > 0:
        reason = "no builder fees in the window"
    score = min(counted, fees_usd) if reason is None else 0.0
    return WeekScore(volume_usd, fees_usd, total, counted, score, reason)

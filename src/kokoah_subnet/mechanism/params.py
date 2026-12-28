"""Mechanism parameters (specification section 12).

Frozen and validated, so a scoring run cannot drift from the published values by accident.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

SPEC_VERSION = "7.3"


@dataclass(frozen=True)
class Params:
    """Every number the mechanism uses. Money is USD, rates are fractions, windows are days."""

    # Kokoah's builder fee, 0.045% of notional per fill: the most a fill seen only in an address's own history may
    # have paid and still be a Kokoah fill (a lower fee counts too). Credit is always the fee each fill actually paid
    builder_fee_rate: float = 0.00045
    maker_credit: float = 1.0  # maker fills earn their builder fee in full (the fee is charged on both)
    smoothing: float = 0.3  # today's weight in the daily smoothing (70/30): before `no_smoothing_from` for the credit
    # from `no_smoothing_from` on (spec 7.1): a day's fee credit counts in full on that day only, never carried into
    # later days. The smoothed credit built before it keeps counting for `legacy_days` days, (1 - smoothing) less each
    # day, and is gone after them. A day on which nobody trades and no earlier credit is left pays by the credit of
    # the last day that had trading. Every validator switches on that day, if it updated before scoring it
    no_smoothing_from: str = "2026-11-30"
    legacy_days: int = 14
    # the two pools: the whole miner emission is paid out, nothing is capped or burned
    volume_share: float = 0.80  # shared by the eligible volume weights (the day's builder fees, spec 7.1)
    skill_share: float = 0.20  # shared by skill weight; empty: joins the volume pool
    # skill score (section 7)
    return_cap: float = 0.10
    confidence_days: int = 60
    quality_days: int = 30
    quality_half_life_days: float = 10.0
    psr_benchmark: float = 0.03  # benchmark daily Sharpe ratio
    psr_min_days: int = 10
    gpr_full: float = 1.2  # gain-to-pain of 2.2 scores a full quality
    blowup_threshold: float = -0.10
    blowup_count: int = 2
    blowup_days: int = 60
    g_full: float = 0.65
    # skill pool
    skill_floor: float = 0.25  # s = max(0, (g' - floor) / (1 - floor))
    skill_volume_cap_usd: float = 1_000_000.0  # v = min(1, eligible Kokoah notional over the window / cap)
    skill_volume_days: int = 30
    entry_days: int = 90  # entry test: PSR of the capped daily returns since joining, at most this many days
    entry_min_days: int = 30  # fewer known returns since joining: no entry
    record_start_weight: float = 0.8  # skill weight x this at entry_min_days, rising evenly to 1 at entry_days
    entry_psr: float = 0.95  # must reach this (benchmark `psr_benchmark`)
    agent_bonus: float = 0.10  # skill weight x (1 + bonus) for a verified sealed-machine agent account
    # from `weekly_skill_from` on (spec 7.3, section 7b): the skill pool reads the last `week_days` days alone, never an
    # older one. A miner takes part with at least `week_min_volume_usd` of credited perpetual notional and a profit
    # after fees in them; its score is the smaller of that profit and the builder fees it paid in them, and a day pays
    # at most a `week_days`-th of the score. What the skill pool does not pay joins the volume pool. The entry test,
    # the skill score, the record's length and the activity gates no longer decide anything. Every validator switches
    # on that day, whenever it updated
    weekly_skill_from: str = "2026-12-29"
    week_days: int = 7
    week_min_volume_usd: float = 3_000_000.0
    week_best_day_share: float = 0.5  # the best day is at most this share of the profit that counts
    # activity gates (section 9): for the skill pool before `weekly_skill_from`
    gate_days: int = 30
    gate_round_trips: int = 10
    gate_active_days: int = 7
    gate_mean_equity_usd: float = 500.0  # before `no_floor_from`
    gate_mean_equity_from_usd: float = 100.0  # from `no_floor_from` on (spec 7.0)
    # eligibility (section 9a): no emission on a day the account is below the floor or before qualifying
    min_equity_usd: float = 5_000.0  # the day's time-weighted average account value, from `min_equity_from` on
    min_equity_before_usd: float = 10_000.0  # the floor of the days before `min_equity_from`
    min_equity_from: str = "2026-11-24"  # every validator switches on that day, whenever it updated (spec 6.8)
    # from `no_floor_from` on (spec 7.0): no equity floor, any balance is eligible for both pools. A day's return is
    # still measured over at least the return floor (`return_floor_for`), so money kept out of the account at the
    # exchange's recorded points never makes a small balance carry the day. Every validator switches on that day,
    # whenever it updated
    no_floor_from: str = "2026-11-27"
    equity_window: str = "perpWeek"  # before `whole_value_from`: the history read for the value (perps account value)
    equity_origin_window: str = "perpAllTime"  # its first point marks when the account's history begins
    # from `whole_value_from` on (spec 6.7): the account's whole value as the exchange records it, spot included (in a
    # unified account the collateral sits in spot and the perps value tells little); the profit stays the perps
    # account's, so a spot token's price never counts as a trading return. Every validator switches on that day,
    # whenever it updated
    whole_value_from: str = "2026-11-27"
    # from `spot_from` on (spec 6.9): spot fills with the builder code count like perpetual fills for the volume pool
    # (their builder fees earn credit, they qualify a new identity), never for the skill pool (a spot token's price is
    # no trading return, and the skill pool's volume and activity gates stay perpetual). Every validator switches on
    # that day, whenever it updated
    spot_from: str = "2026-11-27"
    value_window: str = "week"
    value_origin_window: str = "allTime"
    profit_window: str = "perpWeek"
    equity_min_points: int = 4  # fewer recorded points inside the day: the average is unknown (never estimated)
    qualify_trades: int = 3  # a new identity's first trades: qualifying trades needed
    qualify_notional_usd: float = 1_000.0  # and their eligible notional
    # data plane (section 3): the builder file is incomplete, the address's own history is the primary source
    file_deadline_hours: float = 12.0  # after the day ends: no file by then, the day is scored from the histories
    # after the day ends: no file by then (the exchange writes it usually two to three hours after the day, at times
    # six or seven), a day on which no bound address's own history shows a builder fee is scored at once; until then a
    # missing file is simply waited for
    file_quiet_hours: float = 8.0
    # from `recorded_proof_from` on (spec 7.2): a day is scored `score_after_hours` after it ends from the addresses'
    # own fill histories alone, each fill that paid a builder fee proven to come from an order the address signed with
    # Kokoah's builder, from the transactions recorded through the day (validator/recorder.py); the exchange's builder
    # file is never waited for and never counted, only compared once it comes. Every validator switches on that day,
    # whenever it updated
    recorded_proof_from: str = "2026-12-03"
    score_after_hours: float = 1.0
    max_linked_accounts: int = 25  # linked accounts per address whose trades are read to name counterparties
    # the swap track (section 17): swap miners fill Kokoah Swap trades and are paid from the day's miner pool first,
    # up to what their scored trades earned and never more than `swap_share_max` of it; the rest is the trading pool,
    # split exactly as before. Off while `swap_from` is empty: the pools are then the trading pools alone
    swap_from: str = ""  # the first UTC day the swap track counts; every validator switches on that day
    swap_share_max: float = 0.20  # a ceiling on the swap pool, not a target
    swap_reward_rate: float = 0.00225  # a settled trade's score per USD of its size
    swap_speed_bonus: float = 0.5  # up to +50% for a filler that locks at once
    swap_speed_window_s: float = 120.0  # the bonus falls evenly to nothing over this many seconds
    swap_max_spread_bps: float = 200.0  # a fill this much worse than the pool after the fee scores nothing
    swap_score_cash_outs: bool = True  # sales of TAO or alpha score like purchases
    swap_emission_per_scored_usd: float = 2.0  # the emission, in USD, a scored USD earns
    swap_fee_bps: int = 75  # Kokoah Swap's fee: a trade that paid less scores nothing
    # a trade counts on the UTC day of its outside lock, only when every leg completed within this many hours after
    # that day ends. A swap day is paid with the next day: its list, additions and checks are read when that day is
    # scored, so the traders' day keeps its hour and never waits for the swap side
    swap_settle_hours: float = 2.0
    # exclusions (section 3)
    mark_clip: float = 0.005
    mirror_window_s: float = 60.0
    mirror_size_tolerance: float = 0.20
    mirror_correlation: float = -0.8
    mirror_min_days: int = 10
    mirror_exclude_share: float = 0.25
    mirror_zero_share: float = 0.50
    mirror_zero_days: int = 30
    thin_market_share: float = 0.25  # above this share of a coin's day volume, the address's own trades set its marks
    # calendar: day index 0 (penalty windows count from here; the same for every validator)
    day_zero: str = "2026-10-19"
    # chain (section 1)
    daily_emission_alpha: float = 7200.0
    miner_slot: float = 0.41  # owner 0.18, validators 0.41, miners 0.41 (the chain's default)
    price_samples: int = 20

    def __post_init__(self) -> None:
        if not 0 < self.smoothing <= 1:
            raise ValueError("smoothing must be in (0, 1]")
        if self.legacy_days < 0:
            raise ValueError("legacy_days must be non-negative")
        if abs(self.volume_share + self.skill_share - 1.0) > 1e-9 or min(self.volume_share, self.skill_share) < 0:
            raise ValueError("volume_share + skill_share must be 1, both non-negative")
        if self.builder_fee_rate <= 0:
            raise ValueError("builder_fee_rate must be positive")
        if self.gate_mean_equity_from_usd < 0:
            raise ValueError("gate_mean_equity_from_usd must be non-negative")
        if not 0 < self.maker_credit <= 1:
            raise ValueError("maker_credit must be in (0, 1]")
        if not 0 <= self.skill_floor < 1:
            raise ValueError("skill_floor must be in [0, 1)")
        if self.skill_volume_cap_usd <= 0 or self.agent_bonus < 0:
            raise ValueError("skill_volume_cap_usd must be positive and agent_bonus non-negative")
        if not 0.5 < self.entry_psr < 1 or not self.psr_min_days <= self.entry_min_days <= self.entry_days:
            raise ValueError("entry_psr must be in (0.5, 1) and psr_min_days <= entry_min_days <= entry_days")
        if self.week_days < 1 or self.week_min_volume_usd < 0 or not 0 < self.week_best_day_share < 1:
            raise ValueError("the skill week needs a day, a non-negative volume and a best-day share in (0, 1)")
        if not 0 < self.record_start_weight <= 1:
            raise ValueError("record_start_weight must be in (0, 1]")
        if (
            min(self.min_equity_usd, self.min_equity_before_usd) < 0
            or self.qualify_trades < 1
            or self.qualify_notional_usd < 0
        ):
            raise ValueError("eligibility thresholds must be non-negative and at least one trade")
        if self.equity_min_points < 2:
            raise ValueError("equity_min_points must be at least 2")
        if not 0 < self.file_quiet_hours <= self.file_deadline_hours:
            raise ValueError("file_quiet_hours must be in (0, file_deadline_hours]")
        if not 0 <= self.score_after_hours < self.file_deadline_hours:
            raise ValueError("score_after_hours must be in [0, file_deadline_hours)")
        if not 0 <= self.swap_share_max < 1 or min(self.swap_reward_rate, self.swap_emission_per_scored_usd) < 0:
            raise ValueError("swap_share_max must be in [0, 1) and the swap rates non-negative")
        if self.swap_speed_bonus < 0 or self.swap_speed_window_s <= 0 or self.swap_max_spread_bps < 0:
            raise ValueError("the swap speed bonus and spread must be non-negative, the speed window positive")
        if self.swap_most_per_usd >= self.swap_fee_bps / 1e4:
            # a trade could earn as much emission as the fee it pays: a filler trading with itself would profit
            raise ValueError("a swap's most emission must stay below its fee")
        if not 0 <= self.swap_settle_hours <= self.swap_scored_after_hours - 2:
            raise ValueError("swap_settle_hours must leave 2 h for the legs to be final before the swap day is scored")

    @property
    def builder_fee_bps(self) -> float:
        return self.builder_fee_rate * 1e4

    @property
    def miner_pool_alpha(self) -> float:
        return self.daily_emission_alpha * self.miner_slot

    def min_equity_for(self, day: str) -> float:
        """The equity floor of `day`'s eligibility: none from `no_floor_from` on (spec 7.0)."""
        if day >= self.no_floor_from:
            return 0.0
        return self.return_floor_for(day)

    def return_floor_for(self, day: str) -> float:
        """The least capital `day`'s return is measured over (spec 6.6, 6.8): $5,000 from `min_equity_from`, $10,000
        before; unchanged by `no_floor_from`, which drops only the eligibility floor."""
        return self.min_equity_usd if day >= self.min_equity_from else self.min_equity_before_usd

    def gate_mean_equity_for(self, day: str) -> float:
        """The activity gates' least mean account value on `day` (spec 7.0: lower from `no_floor_from` on)."""
        return self.gate_mean_equity_from_usd if day >= self.no_floor_from else self.gate_mean_equity_usd

    def no_smoothing(self, day: str) -> bool:
        """Whether `day`'s fee credit counts on that day only (spec 7.1), not smoothed into later days."""
        return day >= self.no_smoothing_from

    def recorded_proof(self, day: str) -> bool:
        """Whether `day` is scored from the histories and recorded orders alone, at a fixed hour (spec 7.2)."""
        return day >= self.recorded_proof_from

    def weekly_skill(self, day: str) -> bool:
        """Whether `day`'s skill pool reads the last seven days alone (spec 7.3, section 7b)."""
        return day >= self.weekly_skill_from

    @property
    def swap_most_per_usd(self) -> float:
        """The most emission, in USD, one USD of a swap's size can earn (at the fastest fill)."""
        return self.swap_emission_per_scored_usd * (1 + self.swap_speed_bonus) * self.swap_reward_rate

    def swap_day(self, day: str) -> str | None:
        """The swap day paid with scoring day `day` (section 17): the day before, when the swap track counts it."""
        before = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        return before if self.swap_on(before) else None

    @property
    def swap_scored_after_hours(self) -> float:
        """How long after a swap day ends it is scored: with the next day, `score_after_hours` after that day ends.
        Miners' additions for it close then."""
        return 24 + self.score_after_hours

    def swap_on(self, day: str) -> bool:
        """Whether the swap track counts `day`'s trades (section 17): never while `swap_from` is empty. They are paid
        with the next day (`swap_day`)."""
        return bool(self.swap_from) and day >= self.swap_from

    def spot_counts(self, day: str) -> bool:
        """Whether `day`'s spot fills count for the volume pool (spec 6.9)."""
        return day >= self.spot_from

    def day_of(self, day_index: int) -> str:
        """The UTC day (YYYY-MM-DD) `day_index` days after `day_zero`."""
        return (date.fromisoformat(self.day_zero) + timedelta(days=day_index)).isoformat()

    def windows_for(self, day: str) -> tuple[str, str, str]:
        """The exchange's portfolio windows read for `day`: (value, history origin, profit)."""
        if day >= self.whole_value_from:
            return self.value_window, self.value_origin_window, self.profit_window
        return self.equity_window, self.equity_origin_window, self.equity_window

    def month_windows_for(self, day: str) -> tuple[str, str]:
        """The month-long windows a first-time address's history is backfilled from, scoring `day`: (value, profit)."""
        if day >= self.whole_value_from:
            return "month", "perpMonth"
        return "perpMonth", "perpMonth"


DEFAULT = Params()

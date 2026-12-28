"""One scoring day, end to end, as a pure function (the specification).

`score_day` takes everything a validator fetched for the day and returns the allocation, the weights and the new
per-miner states. It never touches a network, so a replay of recorded days is the same code path as production.

Per miner: the day's fills after the exclusions (§3); eligibility and qualification (§9a); the credited part of
the day, which is the volume weight (§4: from `no_smoothing_from` on, the day's credit in full plus what is left of
the credit smoothed before it; smoothed into `Φ̂` before it); the skill score smoothed into `g` (§7). Then the two
pools (§5): the volume pool shared by the volume weight among eligible miners, the skill pool shared by skill weight
among miners that pass its entry rules. From `no_smoothing_from` on, a day without any volume weight pays the volume
pool by the last day that had trading. From `weekly_skill_from` on, the skill pool reads the last seven days alone
(§7b).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from .credit import DayFees, day_fees
from .eligibility import Qualification, fresh_identity, identity_change, qualify
from .exclusions import (
    bound_counterparty_notional,
    clip_to_mark,
    drop_bound_counterparties,
    drop_cluster_matches,
    mirror_action,
    mirror_position_share,
)
from .fills import Fill, by_user, counts, is_perp
from .gates import active_days, passes_gates, round_trips
from .params import Params
from .payout import Allocation, allocate, weights
from .skill import SkillParts, skill_factor, skill_raw
from .skillpool import (
    adjusted_skill,
    entry_psr,
    record_days,
    skill_weight,
    volume_factor,
)
from .state import MinerState, advance, legacy_credit
from .swap import swap_emission_alpha
from .weekly import WeekScore, week_score


@dataclass(frozen=True)
class MinerInputs:
    """What the validator fetched about one bound address for the day."""

    hotkey: str
    address: str  # lowercase
    returns: Sequence[float] = ()  # daily returns since the address joined, newest last, flows removed, uncapped
    mean_equity_usd: float = 0.0  # over the gate window
    staked_min_alpha: float = 0.0  # recorded for information
    collateral_min_alpha: float = 0.0  # recorded
    collateral_locked_alpha: float = 0.0  # recorded
    window_fills: Sequence[Fill] = ()  # the gate window's builder-code fills (for round trips and active days)
    start_positions: Mapping[str, float] = field(default_factory=dict)
    exchange_rates_bps: tuple[float, float] | None = None  # (taker, maker) fallback for unknown total fees
    round_trips_window: int | None = None  # precomputed gate counts (the live loop); else from window_fills
    active_days_window: int | None = None
    # eligibility (section 9a)
    # the day's time-weighted average account value; None = unknown (ineligible before `no_floor_from`, spec 7.0)
    avg_equity_usd: float | None = None
    registered_block: int | None = None  # the hotkey's registration block (a new registration is a fresh identity)
    # skill pool
    credited_notional_prior_usd: float = 0.0  # credited Kokoah notional over the window's earlier days
    agent_verified: bool = False  # a verified sealed-machine agent account (the skill bonus)
    # the skill week (section 7b): its days after the address joined
    week_profits_usd: Sequence[float | None] = ()  # each day's profit after fees, today included; None = unknown
    week_notional_prior_usd: float = 0.0  # credited perpetual notional of its earlier days
    week_fees_prior_usd: float = 0.0  # credited builder fees of its earlier days


@dataclass(frozen=True)
class DayInputs:
    day_index: int
    price_usd: float  # the day's average alpha price in USD (recorded: pay in USD)
    fills: Sequence[Fill]  # the day's builder-code fills, total fees matched where possible
    miners: Sequence[MinerInputs]
    states: Mapping[str, MinerState]  # by hotkey; missing hotkeys start fresh
    cluster_of: Mapping[str, str] = field(default_factory=dict)  # address -> its owner's cluster
    transfer_pairs: frozenset[tuple[str, str]] = frozenset()  # cluster pairs a transfer between them links
    positions: Mapping[str, Mapping[str, Sequence[float]]] = field(default_factory=dict)  # mirror rule inputs
    # address -> its owner's group (hotkeys on one coldkey, a master and its sub-accounts): the position mirror rule
    # compares only addresses in one group
    owner_group_of: Mapping[str, str] = field(default_factory=dict)
    pool_alpha: float | None = None
    penalized_until: Mapping[str, int] = field(default_factory=dict)  # address -> day index: a report follows it
    # the swap track (section 17), used only on a day it is on: the day's swap scores by miner hotkey (USD), and the
    # alpha price in USD their earnings are converted at (the safe side: the day's highest sampled price)
    swap_scores: Mapping[str, float] = field(default_factory=dict)
    swap_price_usd: float = 0.0


@dataclass(frozen=True)
class MinerRecord:
    """The published per-miner artifact of the day."""

    hotkey: str
    address: str
    fees: DayFees  # everything traded today (recorded)
    credited: DayFees  # the part that earned credit (eligible trades only)
    credited_perp_notional: float  # its perpetual notional, the skill pool's volume (spot earns in the volume pool)
    mirrored_share: float
    credit_factor: float
    reported: bool
    eligible: bool
    ineligible_reason: str | None
    avg_equity_usd: float | None
    qualified: bool
    qual_trades: int
    qual_notional: float
    qualified_at_ms: int | None
    identity_reset: str | None
    # the volume weight the day was paid by: the smoothed credit before `no_smoothing_from`; from it on, today's
    # credit plus `legacy_credit`, or on a day without any, the last trading day's credit (spec 7.1)
    phi_hat: float
    legacy_credit: float  # the credit smoothed before `no_smoothing_from` still counting today
    fee_hat: float
    # skill
    confidence: float
    quality: float
    skill_raw: float
    g: float
    skill: float  # g' in [0, 1]
    gates_pass: bool
    round_trips_window: int
    active_days_window: int
    returns_days: int
    zeroed: bool  # a mirror penalty is active: no skill pool
    # skill pool
    entry_psr: float | None
    entry_pass: bool
    skill_adjusted: float  # s
    volume_window_usd: float  # V over the window
    volume_factor: float  # v
    agent_verified: bool
    skill_weight: float
    skill_pool_reason: str | None  # why not in the skill pool
    # the skill week (section 7b); None before `weekly_skill_from`
    week_profit_usd: float | None  # None from then on too when a day's profit is unknown
    week_fees_usd: float | None
    week_score_usd: float | None
    # pay
    volume_pay_alpha: float
    skill_pay_alpha: float
    pay_alpha: float
    counterparty_share: float = 0.0
    position_share: float = 0.0


@dataclass(frozen=True)
class DayResult:
    day_index: int
    allocation: Allocation
    records: list[MinerRecord]
    states: dict[str, MinerState]

    def weights(self, fallback_hotkey: str) -> dict[str, float]:
        return weights(self.allocation, fallback_hotkey)


@dataclass
class _Work:
    m: MinerInputs
    state: MinerState
    reset: str | None
    fees: DayFees
    legacy: float  # the credit smoothed before `no_smoothing_from` still counting today (spec 7.1)
    new_credit: float  # today's credited credit after the mirror factor
    credited: DayFees
    credited_perp: float
    qual: Qualification
    eligible: bool
    reason: str | None
    mirrored: float
    credit_factor: float
    reported: bool
    zeroed: bool
    parts: SkillParts
    g: float
    skill: float
    gates: bool
    rt: int
    ad: int
    phi_hat: float
    fee_hat: float
    cp_share: float
    pos_share: float
    psr: float | None
    entry: bool
    s: float
    volume_window: float
    v: float
    weight: float
    pool_reason: str | None
    week: WeekScore | None


def score_day(inputs: DayInputs, params: Params) -> DayResult:
    # exclusions on the day's fills
    day = params.day_of(inputs.day_index)
    # perpetual fills, and spot fills once spot counts (spec 6.9); a spot fill before then counts for nothing
    counted = [f for f in inputs.fills if counts(f.coin, params.spot_counts(day))]
    fills = clip_to_mark(drop_cluster_matches(counted, inputs.cluster_of, inputs.transfer_pairs), params)
    bound = {m.address for m in inputs.miners}
    bound_fills = {a: f for a, f in by_user(fills).items() if a in bound}
    against_bound = bound_counterparty_notional(bound_fills)  # measured before the fills are dropped
    bound_fills = {a: drop_bound_counterparties(f, bound) for a, f in bound_fills.items()}
    position_share = mirror_position_share(inputs.positions, params, inputs.owner_group_of)

    flat = params.no_smoothing(day)  # the day's credit counts today only (spec 7.1)
    weekly = params.weekly_skill(day)  # the skill pool reads the last seven days alone (spec 7.3)
    floor = params.min_equity_for(day)  # the scored day's own floor: none from `no_floor_from` on (spec 7.0)
    work: list[_Work] = []
    for m in inputs.miners:
        state = inputs.states.get(m.hotkey, MinerState())
        reset = identity_change(state, m.address, m.registered_block)
        if reset is not None:
            state = fresh_identity(state)  # credit and qualification never pass to a fresh identity
        own = bound_fills.get(m.address, [])
        fees = day_fees(own, params, m.exchange_rates_bps)  # everything traded today, recorded
        qual = qualify(own, state.qualified, state.qual_trades, state.qual_notional, params)
        # without a floor the balance is never checked, so an unknown average stops no one
        equity_ok = floor <= 0 or (m.avg_equity_usd is not None and m.avg_equity_usd >= floor)
        eligible = qual.qualified and equity_ok
        reason = None
        if not qual.qualified:
            reason = "not yet qualified"
        elif not equity_ok:
            reason = "average equity unknown" if m.avg_equity_usd is None else "average equity below the minimum"
        # only trades made while eligible earn credit; an ineligible day adds nothing and the smoothing decays
        credited = day_fees(qual.credited, params, m.exchange_rates_bps) if eligible else DayFees.zero()
        # the skill pool's volume is perpetual volume; a spot fill's fee still counts in the week's fees (section 7b)
        credited_perp = sum(f.notional for f in qual.credited if is_perp(f.coin)) if eligible else 0.0
        gross = fees.notional + against_bound.get(m.address, 0.0)
        cp_share = against_bound.get(m.address, 0.0) / gross if gross > 0 else 0.0  # recorded: removed, not reported
        pos_share = position_share.get(m.address, 0.0)
        mirrored = pos_share
        action = mirror_action(mirrored, params)
        zeroed = (
            action.zero_multiplier
            or state.is_zeroed(inputs.day_index)
            or inputs.penalized_until.get(m.address, -1) > inputs.day_index
        )
        parts = skill_raw(m.returns, params)
        g = (1 - params.smoothing) * state.g + params.smoothing * parts.raw
        skill = skill_factor(g, params)
        rt = (
            m.round_trips_window if m.round_trips_window is not None else round_trips(m.window_fills, m.start_positions)
        )
        ad = m.active_days_window if m.active_days_window is not None else active_days(m.window_fills)
        gates = passes_gates(rt, ad, m.mean_equity_usd, params, params.gate_mean_equity_for(day))
        new_credit = credited.credit * action.credit_factor
        legacy = legacy_credit(state, params, inputs.day_index) if flat else 0.0
        # the volume weight: from `no_smoothing_from` on today's credit in full plus the fading earlier credit; before
        # it, the smoothed credit
        phi_hat = (
            new_credit + legacy if flat else (1 - params.smoothing) * state.phi_hat + params.smoothing * new_credit
        )
        fee_hat = (1 - params.smoothing) * state.fee_hat + params.smoothing * credited.total_fee
        # the skill pool
        psr = entry_psr(m.returns, params) if not weekly else None
        entry = psr is not None and psr >= params.entry_psr
        s = adjusted_skill(skill, params)
        volume_window = m.credited_notional_prior_usd + credited_perp
        v = volume_factor(volume_window, params)
        week = None
        if weekly:
            volume_window = m.week_notional_prior_usd + credited_perp
            week = week_score(m.week_profits_usd, volume_window, m.week_fees_prior_usd + credited.credit, params)
            v = min(1.0, volume_window / params.week_min_volume_usd) if params.week_min_volume_usd > 0 else 1.0
        pool_reason = None
        if not eligible:
            pool_reason = "not eligible today"
        elif zeroed:
            pool_reason = "mirror penalty"
        elif week is not None:
            pool_reason = week.reason
        elif not gates:
            pool_reason = "activity gates"
        elif not entry:
            pool_reason = (
                "entry test" if psr is not None else f"fewer than {params.entry_min_days} days of returns since joining"
            )
        elif s <= 0:
            pool_reason = "skill at or below the floor"
        elif v <= 0:
            pool_reason = "no Kokoah volume in the window"
        weight = 0.0
        if pool_reason is None and week is not None:
            entry = True
            weight = week.score_usd * (1 + params.agent_bonus if m.agent_verified else 1.0)
        elif pool_reason is None:
            weight = skill_weight(skill, volume_window, m.agent_verified, params, days=record_days(m.returns, params))
        work.append(
            _Work(
                m, state, reset, fees, legacy, new_credit, credited, credited_perp, qual, eligible, reason, mirrored,
                action.credit_factor, action.zero_multiplier, zeroed, parts, g, skill, gates, rt, ad, phi_hat,
                fee_hat, cp_share, pos_share, psr, entry, s, volume_window, v, weight, pool_reason, week,
            )
        )  # fmt: skip

    skill_weights = {w.m.hotkey: w.weight for w in work}
    volume_weights = {w.m.hotkey: w.phi_hat for w in work if w.eligible}
    # from `no_smoothing_from` on: a day with trading sets every miner's last weight, the day's own credit; a day
    # without any volume weight (nobody traded and no earlier credit is left) pays by the last day that had trading
    traded = flat and any(w.new_credit > 0 for w in work if w.eligible)
    if flat and not any(v > 0 for v in volume_weights.values()):
        for w in work:
            w.phi_hat = w.state.last_weight if w.eligible else 0.0
        volume_weights = {w.m.hotkey: w.phi_hat for w in work if w.eligible}
    swap: dict[str, float] = {}
    earned = 0.0
    if params.swap_day(day) is not None:  # the day before's swaps; off: the pools are exactly the trading pools
        swap = {hk: v for hk, v in inputs.swap_scores.items() if v > 0}
        earned = swap_emission_alpha(swap, inputs.swap_price_usd, params)
    limits: dict[str, float] | None = None
    if weekly:  # a day pays at most a `week_days`-th of the week's score
        per_day = params.week_days * inputs.price_usd
        limits = {
            w.m.hotkey: w.week.score_usd / per_day for w in work if w.week is not None and w.weight > 0 and per_day > 0
        }
    allocation = allocate(
        volume_weights, skill_weights, inputs.price_usd, params, inputs.pool_alpha, swap, earned, limits
    )

    records: list[MinerRecord] = []
    states: dict[str, MinerState] = dict(inputs.states)
    if traded:  # the last weight is the day's credit only: a hotkey not scored today has none
        scored = {w.m.hotkey for w in work}
        states = {hk: s if hk in scored else replace(s, last_weight=0.0) for hk, s in states.items()}
    for w in work:
        vp = allocation.volume_pays.get(w.m.hotkey, 0.0)
        sp = allocation.skill_pays.get(w.m.hotkey, 0.0)
        q = w.qual
        records.append(
            MinerRecord(
                hotkey=w.m.hotkey,
                address=w.m.address,
                fees=w.fees,
                credited=w.credited,
                credited_perp_notional=w.credited_perp,
                mirrored_share=w.mirrored,
                credit_factor=w.credit_factor,
                reported=w.reported,
                eligible=w.eligible,
                ineligible_reason=w.reason,
                avg_equity_usd=w.m.avg_equity_usd,
                qualified=q.qualified,
                qual_trades=q.trades,
                qual_notional=q.notional,
                qualified_at_ms=q.qualified_at_ms,
                identity_reset=w.reset,
                phi_hat=w.phi_hat,
                legacy_credit=w.legacy,
                fee_hat=w.fee_hat,
                confidence=w.parts.confidence,
                quality=w.parts.quality,
                skill_raw=w.parts.raw,
                g=w.g,
                skill=w.skill,
                gates_pass=w.gates,
                round_trips_window=w.rt,
                active_days_window=w.ad,
                returns_days=len(w.m.returns),
                zeroed=w.zeroed,
                entry_psr=w.psr,
                entry_pass=w.entry,
                skill_adjusted=w.s,
                volume_window_usd=w.volume_window,
                volume_factor=w.v,
                agent_verified=w.m.agent_verified,
                skill_weight=skill_weights.get(w.m.hotkey, 0.0),
                skill_pool_reason=w.pool_reason,
                week_profit_usd=w.week.profit_usd if w.week is not None else None,
                week_fees_usd=w.week.fees_usd if w.week is not None else None,
                week_score_usd=w.week.score_usd if w.week is not None else None,
                volume_pay_alpha=vp,
                skill_pay_alpha=sp,
                pay_alpha=vp + sp,
                counterparty_share=w.cp_share,
                position_share=w.pos_share,
            )
        )
        advanced = advance(
            w.state,
            w.credited,
            w.parts.raw,
            vp + sp,
            params,
            credit_factor=w.credit_factor,
            zero_from_day=inputs.day_index if w.reported else None,
            day_index=inputs.day_index,
        )
        states[w.m.hotkey] = replace(
            advanced,
            qualified=q.qualified,
            qual_trades=q.trades,
            qual_notional=q.notional,
            address=w.m.address,
            registered_block=w.m.registered_block or w.state.registered_block,
            last_weight=(w.new_credit if w.eligible else 0.0) if traded else w.state.last_weight,
        )

    return DayResult(inputs.day_index, allocation, records, states)

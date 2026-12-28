"""The skill week (specification section 7b): seven days alone, $3M of volume, a profit after fees, and a reward that
is never more than the builder fees paid."""

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest

from kokoah_subnet.mechanism import DEFAULT, Fill, MinerState, Params, allocate, weights
from kokoah_subnet.mechanism.day import DayInputs, DayResult, MinerInputs, score_day
from kokoah_subnet.mechanism.weekly import counted_profit, week_score

A, B = "0xaaaa000000000000000000000000000000000001", "0xbbbb000000000000000000000000000000000002"
START = next(i for i in range(200) if DEFAULT.day_of(i) == DEFAULT.weekly_skill_from)
POOL = DEFAULT.miner_pool_alpha
EVEN = [300.0] * 7  # $2,100 over the week


def fills(user: str, notional: float, day_index: int = START) -> list[Fill]:
    t = 1792454400000 + (day_index - 1) * 86_400_000
    fee = notional / 4 * DEFAULT.builder_fee_rate
    return [
        Fill(t + i * 60_000, user, "BTC", "BA"[i % 2], 100_000.0, notional / 4e5, True, fee, counterparty="0xcafe")
        for i in range(4)
    ]


def trader(hotkey: str, address: str, profits: Sequence[float | None], prior: float = 3e6, **more: Any) -> MinerInputs:
    base = MinerInputs(
        hotkey=hotkey,
        address=address,
        week_profits_usd=profits,
        week_notional_prior_usd=prior,
        week_fees_prior_usd=prior * DEFAULT.builder_fee_rate,
    )
    return replace(base, **more)


def score(miners: list[MinerInputs], price: float = 1.5, day_index: int = START, today: float = 1e5) -> DayResult:
    day = [f for m in miners for f in fills(m.address, today, day_index)]
    states = {m.hotkey: MinerState(qualified=True, address=m.address) for m in miners}
    return score_day(DayInputs(day_index=day_index, price_usd=price, fills=day, miners=miners, states=states), DEFAULT)


def test_the_score_is_the_smaller_of_profit_and_fees() -> None:
    assert week_score([700.0] * 7, 3e6, 1350.0, DEFAULT).score_usd == 1350.0
    assert week_score([50.0] * 7, 3e6, 1350.0, DEFAULT).score_usd == pytest.approx(350.0)


def test_the_volume_minimum_is_three_million_in_the_week() -> None:
    assert week_score(EVEN, 2_999_999.0, 1350.0, DEFAULT).reason == "under $3,000,000 of volume in 7 days"
    assert week_score(EVEN, 3_000_000.0, 1350.0, DEFAULT).reason is None


def test_a_losing_or_unknown_week_scores_nothing() -> None:
    assert week_score([500.0, -600.0], 3e6, 1350.0, DEFAULT).reason == "no profit after fees in 7 days"
    assert week_score([], 3e6, 1350.0, DEFAULT).score_usd == 0.0  # joined today
    unknown = week_score([500.0, None, 500.0], 3e6, 1350.0, DEFAULT)
    assert unknown.reason == "a day's profit is unknown" and unknown.profit_usd is None and unknown.score_usd == 0.0


def test_one_day_is_at_most_half_of_the_profit_that_counts() -> None:
    assert counted_profit(EVEN, DEFAULT) == pytest.approx(2100.0)
    assert counted_profit([1000.0, 100.0], DEFAULT) == pytest.approx(200.0)
    assert counted_profit([1000.0, -200.0, 50.0], DEFAULT) == 0.0
    assert week_score([900.0] + [0.0] * 6, 3e6, 1350.0, DEFAULT).reason == "all the profit came from one day"


def test_a_winner_is_paid_a_seventh_of_its_score_and_the_rest_goes_to_volume() -> None:
    res = score([trader("hkA", A, EVEN), trader("hkB", B, [-300.0] * 7)])
    a, b = res.records
    fees = 3.1e6 * DEFAULT.builder_fee_rate  # the six days before and today
    assert a.week_fees_usd == pytest.approx(fees) and a.week_score_usd == pytest.approx(fees)
    assert a.entry_pass and a.skill_pool_reason is None and a.volume_window_usd == pytest.approx(3.1e6)
    assert a.skill_pay_alpha == pytest.approx(fees / 7 / 1.5)
    assert b.skill_pay_alpha == 0.0 and b.skill_pool_reason == "no profit after fees in 7 days"
    assert a.volume_pay_alpha == pytest.approx(b.volume_pay_alpha)  # equal fees, equal volume pay
    assert res.allocation.paid_alpha == pytest.approx(POOL) and res.allocation.burn_alpha == 0.0


def test_a_full_skill_pool_is_shared_by_score() -> None:
    res = score([trader("hkA", A, [3e4] * 7, prior=6e7), trader("hkB", B, [3e4] * 7, prior=3e7)], today=0.0)
    a, b = res.records
    assert a.skill_pay_alpha + b.skill_pay_alpha == pytest.approx(0.2 * POOL)
    assert a.skill_pay_alpha == pytest.approx(2 * b.skill_pay_alpha)


def test_the_agent_bonus_never_lifts_a_reward_above_its_limit() -> None:
    quiet = score([trader("hkA", A, EVEN, agent_verified=True), trader("hkB", B, EVEN)]).records
    assert quiet[0].skill_pay_alpha == pytest.approx(quiet[1].skill_pay_alpha)  # both at their limit
    rich = [3e4] * 7
    full = score([trader("hkA", A, rich, prior=6e7, agent_verified=True), trader("hkB", B, rich, prior=6e7)]).records
    assert full[0].skill_pay_alpha == pytest.approx(1.1 * full[1].skill_pay_alpha)


def test_older_days_never_count() -> None:
    bad = trader("hkA", A, EVEN, returns=[-0.05] * 90, round_trips_window=0, active_days_window=0)
    good = trader("hkB", B, [-1.0] * 7, returns=[0.01, 0.012] * 45, mean_equity_usd=1e6, round_trips_window=99)
    a, b = score([bad, good]).records
    assert a.skill_pay_alpha > 0 and b.skill_pay_alpha == 0.0
    assert a.entry_psr is None and b.entry_psr is None


def test_the_day_before_the_switch_keeps_the_old_rule() -> None:
    old = score([trader("hkA", A, EVEN)], day_index=START - 1).records[0]
    assert old.week_score_usd is None and old.skill_pay_alpha == 0.0 and old.skill_pool_reason == "activity gates"


def test_a_mirror_penalty_keeps_a_winner_out() -> None:
    m = trader("hkA", A, EVEN)
    inputs = DayInputs(day_index=START, price_usd=1.5, fills=fills(A, 1e5), miners=[m], states={},
                       penalized_until={A: START + 5})  # fmt: skip
    r = score_day(replace(inputs, states={"hkA": MinerState(qualified=True, address=A)}), DEFAULT).records[0]
    assert r.skill_pool_reason == "mirror penalty" and r.skill_pay_alpha == 0.0 and r.volume_pay_alpha > 0


def test_what_nobody_earns_goes_to_the_fallback_hotkey() -> None:
    alloc = allocate({}, {"s": 700.0}, 1.0, DEFAULT, skill_limits={"s": 100.0})
    assert alloc.skill_pays == {"s": 100.0} and alloc.burn_alpha == pytest.approx(POOL - 100.0)
    w = weights(alloc, "burn")
    assert sum(w.values()) == pytest.approx(1.0) and w["s"] == pytest.approx(100.0 / POOL)


def test_params_validation() -> None:
    wrongs: tuple[dict[str, Any], ...] = ({"week_days": 0}, {"week_min_volume_usd": -1.0}, {"week_best_day_share": 1.0})
    for wrong in wrongs:
        with pytest.raises(ValueError):
            Params(**wrong)

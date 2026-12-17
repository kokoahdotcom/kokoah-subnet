"""The swap track (specification section 17): the swap pool first, capped by what the scored swaps earned and by
`swap_share_max`; the rest split exactly as the trading pools; off until the day after `swap_from`."""

import random
from dataclasses import replace

import pytest
from test_mechanism_day import A as ADDR_A
from test_mechanism_day import B as ADDR_B
from test_mechanism_day import taker_fills

from kokoah_subnet.mechanism import DEFAULT, MinerState, Params, allocate, weights
from kokoah_subnet.mechanism.day import DayInputs, MinerInputs, score_day
from kokoah_subnet.mechanism.swap import SwapTrade, speed_factor, swap_emission_alpha, swap_scores, trade_score

POOL = DEFAULT.miner_pool_alpha
ON = replace(DEFAULT, swap_from="2026-10-19")  # day 1 pays the swaps of 2026-10-19
DAY = 1  # 2026-10-20


def trade(hotkey: str | None = "s", size: float = 1000.0, **kw: object) -> SwapTrade:
    base = {
        "trade_id": f"0x{random.getrandbits(128):032x}",
        "kind": "pay_in",
        "filler": "0xf",
        "hotkey": hotkey,
        "size_usd": size,
        "improvement": 0.0,
        "seconds": 1e9,  # no speed bonus
        "fee_paid": True,
    }
    return SwapTrade(**{**base, **kw})  # type: ignore[arg-type]


def day_inputs(
    swap: dict[str, float] | None = None, price: float = 2.0, states: dict[str, MinerState] | None = None
) -> DayInputs:
    miners = [
        MinerInputs("ha", ADDR_A, avg_equity_usd=20_000.0),
        MinerInputs("hb", ADDR_B, avg_equity_usd=20_000.0),
    ]
    qualified = MinerState(qualified=True, qual_trades=3, qual_notional=5_000.0)
    day_ms = 1792454400000 + 86_400_000  # 2026-10-21 00:00 UTC is day index 2; DAY is 2026-10-20
    fills = taker_fills(ADDR_A, 4, 10_000.0, day_ms - 86_400_000) + taker_fills(
        ADDR_B, 2, 10_000.0, day_ms - 86_400_000
    )
    return DayInputs(
        day_index=DAY,
        price_usd=price,
        fills=fills,
        miners=miners,
        states=states if states is not None else {"ha": qualified, "hb": qualified},
        swap_scores=swap or {},
        swap_price_usd=price,
    )


# --- off until launch -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "params", [DEFAULT, replace(DEFAULT, swap_from="2026-10-21"), replace(DEFAULT, swap_from="2026-10-20")]
)
def test_off_or_before_the_start_day_the_weights_are_exactly_today(params: Params) -> None:
    # the start day itself still pays no swaps: its swaps are paid with the next day
    today = score_day(day_inputs(), DEFAULT)
    with_swaps = score_day(day_inputs({"s": 500.0, "ha": 50.0}), params)
    assert with_swaps.weights("burn") == today.weights("burn")
    assert with_swaps.allocation == today.allocation
    assert with_swaps.records == today.records and with_swaps.states == today.states


def test_on_without_any_swap_the_weights_are_exactly_today() -> None:
    assert score_day(day_inputs(), ON).weights("burn") == score_day(day_inputs(), DEFAULT).weights("burn")
    assert score_day(day_inputs({"s": 0.0}), ON).allocation == score_day(day_inputs(), DEFAULT).allocation


def test_allocate_without_swaps_is_unchanged() -> None:
    plain = allocate({"a": 3.0, "b": 1.0}, {"b": 0.2}, 1.0, DEFAULT)
    assert allocate({"a": 3.0, "b": 1.0}, {"b": 0.2}, 1.0, DEFAULT, None, {}, 0.0) == plain
    assert allocate({"a": 3.0, "b": 1.0}, {"b": 0.2}, 1.0, DEFAULT, None, {"s": 1.0}, 0.0) == plain
    assert plain.swap_pool == 0.0 and plain.swap_pays == {}


# --- the split ----------------------------------------------------------------------------------------------------


def test_a_small_swap_day_pays_what_the_swaps_earned() -> None:
    price = 2.0
    scores = {"s": 45.0}  # e.g. $20,000 of trades at 0.225%
    earned = swap_emission_alpha(scores, price, ON)
    assert earned == pytest.approx(45.0 * 2.0 / price) and earned < 0.2 * POOL
    r = score_day(day_inputs(scores, price), ON)
    a = r.allocation
    assert a.swap_pool == pytest.approx(earned) and a.swap_pays == {"s": pytest.approx(earned)}
    rest = POOL - earned  # the trading pool, split as today: here nobody has skill weight, so all of it is volume
    assert a.volume_pool == pytest.approx(rest) and a.skill_pool == 0.0
    assert sum(a.volume_pays.values()) == pytest.approx(rest)
    assert a.volume_pays["ha"] == pytest.approx(rest * 2 / 3)  # A paid twice B's fees
    assert a.paid_alpha == pytest.approx(POOL) and a.burn_alpha == 0.0


def test_a_big_swap_day_is_capped_at_the_share() -> None:
    scores = {"s": 3e6, "t": 1e6}
    r = score_day(day_inputs(scores), ON)
    a = r.allocation
    assert a.swap_earned > 0.2 * POOL
    assert a.swap_pool == pytest.approx(0.2 * POOL)
    assert a.swap_pays == {"s": pytest.approx(0.15 * POOL), "t": pytest.approx(0.05 * POOL)}
    assert a.volume_pool == pytest.approx(0.8 * POOL) and a.paid_alpha == pytest.approx(POOL)


def test_the_trading_pool_keeps_its_80_20_split() -> None:
    a = allocate({"a": 1.0}, {"b": 1.0}, 1.0, ON, None, {"s": 1.0}, 100.0)
    rest = POOL - 100.0
    assert a.swap_pool == pytest.approx(100.0)
    assert a.volume_pool == pytest.approx(0.8 * rest) and a.skill_pool == pytest.approx(0.2 * rest)


def test_one_uid_earns_both_kinds_of_pay() -> None:
    r = score_day(day_inputs({"ha": 30.0}), ON)
    a = r.allocation
    assert a.swap_pays["ha"] == pytest.approx(30.0)  # 30 USD x 2 / 2 USD per alpha
    assert a.pays["ha"] == pytest.approx(a.volume_pays["ha"] + a.swap_pays["ha"])
    w = r.weights("burn")
    assert w["ha"] == pytest.approx(a.pays["ha"] / POOL) and "burn" not in w


def test_nothing_of_the_swap_share_is_burned() -> None:
    for scores in ({"s": 1.0}, {"s": 300.0}, {"s": 1e9}):
        r = score_day(day_inputs(scores), ON)
        w = r.weights("burn")
        assert "burn" not in w and sum(w.values()) == pytest.approx(1.0)
        assert r.allocation.burn_alpha == 0.0 and r.allocation.paid_alpha == pytest.approx(POOL)


def test_the_fallback_is_unchanged() -> None:
    # nobody with any weight of either kind: everything to the fallback hotkey, as today
    nobody = allocate({"a": 0.0}, {}, 1.0, ON, None, {}, 0.0)
    assert weights(nobody, "burn") == {"burn": 1.0}
    # swap pay but no trading weight: the swap miners get what they earned, never more; the trading pool, which
    # nobody has any weight for, goes to the fallback hotkey as on any day without weight
    only_swaps = allocate({}, {}, 1.0, ON, None, {"s": 1.0}, 100.0)
    assert only_swaps.swap_pays == {"s": pytest.approx(100.0)}
    assert only_swaps.burn_alpha == pytest.approx(POOL - 100.0)
    w = weights(only_swaps, "burn")
    assert w == {"s": pytest.approx(100.0 / POOL), "burn": pytest.approx(1 - 100.0 / POOL)}


def test_the_day_without_trading_rule_is_unchanged() -> None:
    # a day without any trading pays the trading pool by the last trading day's credit, as today
    params = replace(DEFAULT, swap_from="2026-12-01")  # the day before is a swap day
    last = MinerState(qualified=True, qual_trades=3, qual_notional=5_000.0, last_weight=4.0)
    idle = DayInputs(
        day_index=50,
        price_usd=2.0,
        fills=[],
        miners=[MinerInputs("ha", ADDR_A, avg_equity_usd=20_000.0)],
        states={"ha": last},
        swap_scores={"s": 20.0},
        swap_price_usd=2.0,
    )
    r = score_day(idle, params)
    a = r.allocation
    assert a.swap_pays == {"s": pytest.approx(20.0)}
    assert a.volume_pays == {"ha": pytest.approx(POOL - 20.0)} and a.burn_alpha == 0.0
    off = score_day(replace(idle, swap_scores={}), DEFAULT)
    assert off.allocation.volume_pays == {"ha": pytest.approx(POOL)}


# --- the scores ---------------------------------------------------------------------------------------------------


def test_a_trade_scores_size_times_rate_times_speed() -> None:
    assert trade_score(trade(size=1000.0), ON) == pytest.approx(2.25)
    assert trade_score(trade(size=1000.0, seconds=0), ON) == pytest.approx(2.25 * 1.5)
    assert trade_score(trade(size=1000.0, seconds=60), ON) == pytest.approx(2.25 * 1.25)
    assert speed_factor(-5, ON) == pytest.approx(1.5) and speed_factor(500, ON) == 1.0


def test_what_scores_nothing() -> None:
    assert trade_score(trade(fee_paid=False), ON) == 0.0
    assert trade_score(trade(improvement=-0.0201), ON) == 0.0  # more than 2% worse than the pool
    assert trade_score(trade(improvement=-0.02), ON) > 0  # at the limit
    assert trade_score(trade(improvement=0.05), ON) == trade_score(trade(), ON)  # a better price changes nothing
    assert trade_score(trade(hotkey=None), ON) == 0.0  # not a miner
    assert trade_score(trade(reason="mismatched hash"), ON) == 0.0
    assert trade_score(trade(size=0.0), ON) == 0.0  # a coin validators do not price
    assert trade_score(trade(kind="cash_out"), ON) > 0
    assert trade_score(trade(kind="cash_out"), replace(ON, swap_score_cash_outs=False)) == 0.0


def test_a_trade_counts_once() -> None:
    t = trade()
    again = replace(t, hotkey="other")  # listed twice, or added by two miners
    assert swap_scores([t, again, trade(hotkey="other")], ON) == {
        "s": pytest.approx(2.25),
        "other": pytest.approx(2.25),
    }


def test_no_price_earns_nothing() -> None:
    assert swap_emission_alpha({"s": 10.0}, 0.0, ON) == 0.0


def test_trading_with_yourself_always_loses_money() -> None:
    # whatever the trade, its emission at the conversion price is below the fee it paid
    assert ON.swap_most_per_usd == pytest.approx(0.00675) and ON.swap_most_per_usd < ON.swap_fee_bps / 1e4
    rng = random.Random(7)
    for _ in range(500):
        size, price = rng.uniform(1, 1e6), rng.uniform(0.01, 100)
        t = trade(size=size, seconds=rng.uniform(0, 300), improvement=rng.uniform(-0.02, 0.1))
        earned_usd = swap_emission_alpha(swap_scores([t], ON), price, ON) * price
        assert earned_usd < size * ON.swap_fee_bps / 1e4


def test_unsafe_settings_are_refused() -> None:
    with pytest.raises(ValueError):
        Params(swap_emission_per_scored_usd=2.3)  # 2.3 x 1.5 x 0.225% = 0.776% >= 0.75%
    with pytest.raises(ValueError):
        Params(swap_fee_bps=60)
    with pytest.raises(ValueError):
        Params(swap_share_max=1.0)
    with pytest.raises(ValueError):
        Params(swap_settle_hours=24.0)  # must settle within the day after
    assert (
        DEFAULT.swap_day("2026-10-20") is None
        and replace(DEFAULT, swap_from="2026-10-19").swap_day("2026-10-20") == "2026-10-19"
    )  # a swap day is paid with the next day
    assert DEFAULT.swap_scored_after_hours == 25.0  # its additions close then: 01:00 UTC the day after next

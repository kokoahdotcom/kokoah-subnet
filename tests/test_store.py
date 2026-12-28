"""The validator's store: series, windows, states, bindings, days."""

from pathlib import Path

import pytest

from kokoah_subnet.binding import AcceptedBinding
from kokoah_subnet.mechanism import MinerState
from kokoah_subnet.validator.store import Store, profit_key


def test_equity_returns_skip_gaps_and_remove_flows(tmp_path: Path) -> None:
    s = Store(tmp_path / "v.sqlite")
    s.put_equity("0xA", "2026-10-01", 100_000.0, 0.0)
    s.put_equity("0xA", "2026-10-02", 110_000.0, 5_000.0)
    s.put_equity("0xA", "2026-10-04", 120_000.0, 0.0)  # 10-03 missing: no return across the gap
    s.put_equity("0xA", "2026-10-05", 114_000.0, 0.0)
    # no recorded points: each day at once, over the capital at work (10-02: 5,000 moved in, 5,000 made)
    assert s.returns("0xa", 60) == pytest.approx([5_000 / 105_000, -0.05])
    assert s.mean_equity("0xA", 30, "2026-10-05") == pytest.approx((100_000 + 110_000 + 120_000 + 114_000) / 4)
    assert s.equity_series("0xA", 2) == [("2026-10-04", 120_000.0, 0.0), ("2026-10-05", 114_000.0, 0.0)]


def test_a_small_account_s_return_is_over_at_least_the_eligibility_floor(tmp_path: Path) -> None:
    """$1,000 that makes $100: +1% over the $10,000 floor, not +10%, so a balance kept small at the recorded points
    never carries the day."""
    s = Store(tmp_path / "v.sqlite")
    _record(s, "0xA", "2026-11-13", [(0, 1_000.0, 0.0), (24, 1_100.0, 100.0)])
    s.put_equity("0xA", "2026-11-12", 1_000.0, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-13", 1_100.0, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-14", 1_000.0, 0.0, offmarket_moves=())  # no points: the whole day, the same floor
    assert s.dated_returns("0xA", 5) == {"2026-11-13": pytest.approx(0.01), "2026-11-14": pytest.approx(-0.01)}


H = 3_600_000


def _ms(day: str, hour: float = 0.0) -> int:
    from datetime import UTC, datetime

    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp() * 1000 + hour * H)


def _record(s: Store, address: str, day: str, points: list[tuple[float, float, float]]) -> None:
    """The exchange's recorded (hour of `day`, value, profit) points, as a validator keeps them."""
    from kokoah_subnet.mechanism import DEFAULT

    s.put_equity_points(address, DEFAULT.equity_window, [(_ms(day, h), v) for h, v, _ in points], day)
    s.put_equity_points(address, profit_key(day), [(_ms(day, h), p) for h, _, p in points], day)


def test_returns_keep_the_return_floor_without_the_equity_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec 7.0 drops only the eligibility floor: a $100 account making $10 the day the floor goes is still measured
    over the $5,000 return floor (so money kept out of the account at the recorded points never carries the day)."""
    from dataclasses import replace

    import kokoah_subnet.validator.store as store_module
    from kokoah_subnet.mechanism import DEFAULT

    params = replace(DEFAULT, min_equity_from="2026-11-10", no_floor_from="2026-11-14")
    monkeypatch.setattr(store_module, "DEFAULT", params)
    assert params.min_equity_for("2026-11-14") == 0.0 and params.return_floor_for("2026-11-14") == 5_000.0
    s = Store(tmp_path / "v.sqlite")
    s.put_equity("0xA", "2026-11-13", 100.0, 0.0, offmarket_moves=())
    _record(s, "0xA", "2026-11-14", [(0, 100.0, 0.0), (24, 110.0, 10.0)])
    s.put_equity("0xA", "2026-11-14", 110.0, 0.0, offmarket_moves=())
    assert s.dated_returns("0xA", 5) == {"2026-11-14": pytest.approx(10 / 5_000)}


def test_the_return_floor_follows_the_day_s_eligibility_floor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """$1,000 that makes $100 the day before the floor drops: +1% over $10,000; losing $100 on the day it drops: −2%
    over $5,000."""
    from dataclasses import replace

    import kokoah_subnet.validator.store as store_module
    from kokoah_subnet.mechanism import DEFAULT

    monkeypatch.setattr(store_module, "DEFAULT", replace(DEFAULT, min_equity_from="2026-11-14"))
    s = Store(tmp_path / "v.sqlite")
    _record(s, "0xA", "2026-11-13", [(0, 1_000.0, 0.0), (24, 1_100.0, 100.0)])
    s.put_equity("0xA", "2026-11-12", 1_000.0, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-13", 1_100.0, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-14", 1_000.0, 0.0, offmarket_moves=())
    assert s.dated_returns("0xA", 5) == {"2026-11-13": pytest.approx(0.01), "2026-11-14": pytest.approx(-0.02)}


def test_a_deposit_day_s_return_is_over_the_capital_at_work(tmp_path: Path) -> None:
    """An account holding a few dollars takes a deposit and loses a little that day: about −0.36%, not the −1,080% of
    the old base (yesterday's few dollars). A day the recorded points don't cover is read whole."""
    s = Store(tmp_path / "v.sqlite")
    _record(
        s, "0xA", "2026-11-13", [(0, 3.98, 0.0), (2, 11_903.98, 0.0), (20, 11_860.98, -43.0), (24, 11_860.98, -43.0)]
    )
    s.put_equity("0xA", "2026-11-12", 3.98, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-13", 11_860.98, 11_900.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-14", 11_860.98 * 1.01, 0.0, offmarket_moves=())
    assert s.dated_returns("0xA", 5) == {
        "2026-11-13": pytest.approx(-43 / 11_903.98),
        "2026-11-14": pytest.approx(0.01),  # no points to the end of the day: the whole day
    }


def test_a_past_day_without_recorded_points_is_read_whole_over_the_capital_at_work(tmp_path: Path) -> None:
    """A day stored before this validator kept the exchange's points (or backfilled when it began): the whole day,
    over yesterday's value plus what was moved in, next to a day read over its points."""
    s = Store(tmp_path / "v.sqlite")
    _record(s, "0xA", "2026-11-14", [(0, 11_860.98, 0.0), (24, 11_979.59, 118.61)])
    s.put_equity("0xA", "2026-11-12", 3.98, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-13", 11_860.98, 11_900.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-14", 11_979.59, 0.0, offmarket_moves=())
    assert s.dated_returns("0xA", 5) == {
        "2026-11-13": pytest.approx(-43 / 11_903.98),
        "2026-11-14": pytest.approx(118.61 / 11_860.98),
    }


def test_a_gain_made_on_a_few_dollars_before_a_deposit_counts_over_the_capital_at_work(tmp_path: Path) -> None:
    """$100 makes $10 by 02:00, then $10,000 comes in by 04:00: the day's gain is $10 over at least the $10,000
    floor, not the +10% the few dollars made (which a deposit after the fact would otherwise carry)."""
    s = Store(tmp_path / "v.sqlite")
    _record(s, "0xA", "2026-11-13", [(0, 100.0, 0.0), (2, 110.0, 10.0), (4, 10_110.0, 10.0), (24, 10_110.0, 10.0)])
    s.put_equity("0xA", "2026-11-12", 100.0, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-13", 10_110.0, 10_000.0, offmarket_moves=())
    assert s.dated_returns("0xA", 5) == {"2026-11-13": pytest.approx(10 / 10_000)}


def test_money_moved_in_off_market_is_taken_off_where_it_came(tmp_path: Path) -> None:
    """$100, then $1,000 moved in through an off-market fill at 01:00 and $100,000 deposited by 04:00: no return."""
    s = Store(tmp_path / "v.sqlite")
    _record(
        s,
        "0xA",
        "2026-11-13",
        [(0, 100.0, 0.0), (2, 1_100.0, 1_000.0), (4, 101_100.0, 1_000.0), (24, 101_100.0, 1_000.0)],
    )
    s.put_equity("0xA", "2026-11-12", 100.0, 0.0, offmarket_moves=())
    s.put_equity(
        "0xA",
        "2026-11-13",
        101_100.0,
        100_000.0,
        offmarket_pnl=1_000.0,
        offmarket_moves=[(_ms("2026-11-13", 1), 1_000.0)],
    )
    assert s.dated_returns("0xA", 5) == {"2026-11-13": pytest.approx(0.0)}


def test_a_day_whose_profit_does_not_count_shows_only_its_loss(tmp_path: Path) -> None:
    """A thin market's or a cut history's day: its profit is held back (`offmarket_pnl` beyond the off-market fills),
    so a gain shows as nothing; a loss still counts."""
    s = Store(tmp_path / "v.sqlite")
    _record(s, "0xA", "2026-11-13", [(0, 100_000.0, 0.0), (24, 105_000.0, 5_000.0)])
    _record(s, "0xA", "2026-11-14", [(24, 100_000.0, 0.0)])
    s.put_equity("0xA", "2026-11-12", 100_000.0, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-13", 105_000.0, 0.0, offmarket_pnl=5_000.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-14", 100_000.0, 0.0, offmarket_moves=())
    assert s.dated_returns("0xA", 5) == {"2026-11-13": 0.0, "2026-11-14": pytest.approx(-5_000 / 105_000)}


def test_a_day_recorded_before_off_market_times_were_kept_is_read_whole(tmp_path: Path) -> None:
    """A row from an older release with money moved in off-market has no times for it: the whole day, never above
    what it was scored at then. One without any is read over the recorded points."""
    s = Store(tmp_path / "v.sqlite")
    _record(s, "0xA", "2026-11-13", [(0, 100_000.0, 0.0), (12, 200_000.0, 3_000.0), (24, 200_000.0, 3_000.0)])
    _record(s, "0xB", "2026-11-13", [(0, 100_000.0, 0.0), (12, 200_000.0, 3_000.0), (24, 200_000.0, 3_000.0)])
    for address, held in (("0xA", 2_000.0), ("0xB", 0.0)):
        s.put_equity(address, "2026-11-12", 100_000.0, 0.0)
        s.put_equity(address, "2026-11-13", 200_000.0, 97_000.0, offmarket_pnl=held)
    assert s.dated_returns("0xA", 5) == {"2026-11-13": pytest.approx(1_000 / 199_000)}  # not 1,000 / 100,000 of then
    assert s.dated_returns("0xB", 5) == {"2026-11-13": pytest.approx(3_000 / 197_000)}


def test_the_skill_record_counts_only_days_after_joining(tmp_path: Path) -> None:
    """The backfilled history before the binding stays stored (the record page shows it) but the skill test reads
    only the returns of the days after the address joined: a lucky past cannot be brought in."""
    s = Store(tmp_path / "v.sqlite")
    for i, value in enumerate((100_000.0, 110_000.0, 121_000.0, 133_100.0, 119_790.0)):
        s.put_equity("0xA", f"2026-10-{i + 1:02d}", value, 0.0)
    assert s.returns("0xA", 90) == pytest.approx([0.1, 0.1, 0.1, -0.1])
    assert s.returns("0xA", 90, after="2026-10-03") == pytest.approx([0.1, -0.1])
    assert list(s.dated_returns("0xA", 90, "2026-10-04", after="2026-10-03")) == ["2026-10-04"]
    assert s.returns("0xA", 90, after="2026-10-05") == []


def test_a_commitment_with_a_nul_character_is_kept_as_hex(tmp_path: Path) -> None:
    """Any hotkey can commit any bytes, and Postgres text refuses NUL: such data is stored as 0x-hex so the day
    still scores; other data is stored as it is."""
    from sqlalchemy import select

    from kokoah_subnet.validator import schema as S

    s = Store(tmp_path / "v.sqlite")
    raw = "\x00\x08\x0eexample.org/model\x00\x00"
    row = {"block": 1, "is_binding": False, "valid": None, "address": None, "previous_address": None}
    s.put_commitments(
        "2026-11-08",
        [
            {**row, "hotkey": "hkNul", "data": raw, "encrypted": False},
            {**row, "hotkey": "hkText", "data": "plain text", "encrypted": False},
        ],
    )
    with s._engine.begin() as c:
        stored = {r.hotkey: r.data for r in c.execute(select(S.commitments.c.hotkey, S.commitments.c.data))}
    assert stored == {"hkNul": "0x" + raw.encode().hex(), "hkText": "plain text"}
    assert "\x00" not in stored["hkNul"]


def test_messages_and_agent_checks_keep_no_nul_character(tmp_path: Path) -> None:
    """Error messages and agent checks can quote what a miner's machine sent, and Postgres text refuses NUL: each
    one is stored as U+FFFD."""
    from sqlalchemy import select

    from kokoah_subnet.validator import schema as S

    s = Store(tmp_path / "v.sqlite")
    s.put_error("2026-11-08", "hk", None, "agent checks", 'unknown key "a\x00b"')
    s.put_agent_checks(
        "2026-11-08",
        [
            {
                "hotkey": "hk",
                "address": "0x" + "11" * 20,
                "code_sha256": "ab" * 32,
                "endpoint": "http://203.0.113.7:8080",
                "ok": False,
                "reason": 'attestation: no key "k\x00"',
                "image_digest": None,
                "hardware": None,
                "instance_id": None,
            }
        ],
    )
    with s._engine.begin() as c:
        message = c.execute(select(S.errors.c.message)).scalar_one()
        reason = c.execute(select(S.agent_checks.c.reason)).scalar_one()
    assert message == 'unknown key "a\ufffdb"' and reason == 'attestation: no key "k\ufffd"'


def test_positions_aligned_over_days(tmp_path: Path) -> None:
    s = Store(tmp_path / "v.sqlite")
    s.put_positions("0xA", "2026-10-01", {"BTC": 1000.0, "ETH": -500.0})
    s.put_positions("0xA", "2026-10-03", {"BTC": 800.0})
    s.put_positions("0xB", "2026-10-02", {"BTC": -1000.0, "SOL": 0.0})
    series = s.position_series(["0xA", "0xB"], ["2026-10-01", "2026-10-02", "2026-10-03"])
    assert series["0xa"]["BTC"] == [1000.0, 0.0, 800.0]
    assert series["0xa"]["ETH"] == [-500.0, 0.0, 0.0]
    assert series["0xb"] == {"BTC": [0.0, -1000.0, 0.0]}


def test_activity_window(tmp_path: Path) -> None:
    from datetime import date, timedelta

    s = Store(tmp_path / "v.sqlite")
    for d in range(40):
        day = (date(2026, 9, 1) + timedelta(days=d)).isoformat()
        s.put_activity("0xA", day, 1, 2 if d % 2 == 0 else 0, 100.0)
    rt, active, notional = s.activity_window("0xA", 30, "2026-10-10")  # 2026-09-11 to 2026-10-10
    assert rt == 30 and active == 15 and notional == 3000.0


def test_gates_count_only_the_last_30_calendar_days(tmp_path: Path) -> None:
    """Bound for 40 days, away for 60, back today: the gates see today's activity only, not 30 stored days from two
    months ago; the mean account value leaves out days whose value is not the exchange's recorded one."""
    from datetime import date, timedelta

    s = Store(tmp_path / "c.sqlite")
    start = date(2026, 6, 1)
    for d in range(40):
        day = (start + timedelta(days=d)).isoformat()
        s.put_activity("0xA", day, 2, 5, 1000.0)
        s.put_equity("0xA", day, 50_000.0, 0.0)
    today = (start + timedelta(days=100)).isoformat()
    s.put_activity("0xA", today, 1, 3, 500.0)
    s.put_equity("0xA", today, 800.0, 0.0)
    s.put_equity("0xA", (start + timedelta(days=99)).isoformat(), 90_000.0, 0.0, known=False)  # a live value
    assert s.activity_window("0xA", 30, today) == (1, 1, 500.0)
    assert s.mean_equity("0xA", 30, today) == pytest.approx(800.0)
    assert s.mean_equity("0xA", 30, (start + timedelta(days=200)).isoformat()) == 0.0


def test_states_bindings_days_meta(tmp_path: Path) -> None:
    s = Store(tmp_path / "v.sqlite")
    states = {
        "hk": MinerState(
            phi_hat=1.0,
            fee_hat=2.0,
            g=0.3,
            paid=(1.0, 2.0),
            zero_until_day=5,
            paid_days=((4, 1.0), (5, 2.0)),
            last_day=5,
        )
    }
    s.put_states(states)
    assert s.states() == states
    b = {"hk": AcceptedBinding("hk", "0xa", 10, 5)}
    s.put_bindings(b)
    assert s.bindings() == b
    s.put_bindings({})
    assert s.bindings() == {}
    assert s.latest_day() is None
    s.put_day("2026-10-20", 1, '{"x": 1}')
    s.put_day("2026-10-21", 2, '{"x": 2}')
    assert s.latest_day() == ("2026-10-21", 2, '{"x": 2}')
    assert s.day("2026-10-20") == '{"x": 1}' and s.day("2026-10-19") is None
    assert s.days_list() == ["2026-10-20", "2026-10-21"]
    s.put_file("2026-10-20", "ab" * 32, 10)
    assert s.file("2026-10-20") == ("ab" * 32, 10)
    assert s.get_meta("k") is None and s.get_meta("k", "d") == "d"
    s.set_meta("k", "v")
    assert s.get_meta("k") == "v"
    s.close()


def test_penalties_swaps_and_latest_neurons(tmp_path: Path) -> None:
    s = Store(tmp_path / "v.sqlite")
    s.put_penalty("0xA", 40, "2026-10-21", "hk", "mirrored")
    s.put_penalty("0xA", 30, "2026-10-21", "hk", "shorter one is ignored")
    assert s.penalties(10) == {"0xa": 40} and s.penalties(40) == {}
    s.put_neurons("2026-10-21", 100, [{"uid": 1, "hotkey": "hkOld", "coldkey": "ck", "block_at_registration": 7}])
    s.put_neurons("2026-10-22", 200, [{"uid": 1, "hotkey": "hkNew", "coldkey": "ck", "block_at_registration": 7}])
    assert s.latest_neurons() == [{"uid": 1, "hotkey": "hkNew", "coldkey": "ck", "block_at_registration": 7}]
    # the snapshot before a day, whatever was recorded for that day itself (a retried day)
    assert s.latest_neurons(before_day="2026-10-22")[0]["hotkey"] == "hkOld"
    assert s.latest_neurons(before_day="2026-10-21") == []
    s.put_swap("2026-10-21", 1, "hkOld", "hkNew", "ck")
    s.put_swap("2026-10-23", 2, "hkA", "hkB", "ck2")
    assert s.swaps_through("2026-10-22") == [("2026-10-21", "hkOld", "hkNew")]
    assert len(s.swaps_through("2026-10-23")) == 2


def test_an_accounts_record_is_the_series_the_validator_scores_on(tmp_path: Path) -> None:
    """Returns over consecutive known days only (a day the exchange did not record has none, nor the day after it),
    the growth of 1 carried over such days, the worst fall from a peak, and the scored days' figures."""
    s = Store(tmp_path / "r.sqlite")
    a = "0x" + "aa" * 20
    s.put_equity(a, "2026-10-01", 100_000.0, 0.0)
    s.put_equity(a, "2026-10-02", 110_000.0, 0.0)  # +10%
    s.put_equity(a, "2026-10-03", 99_000.0, 0.0)  # -10%
    s.put_equity(a, "2026-10-04", 99_000.0, 0.0, known=False)  # not recorded: no return
    s.put_equity(a, "2026-10-05", 108_900.0, 0.0)  # follows an unknown day: no return
    s.put_equity(a, "2026-10-06", 119_790.0, 0.0)  # +10%
    assert s.account_record(a) is None  # never scored
    for day, agent in (("2026-10-05", False), ("2026-10-06", True)):
        s.put_miner_days(day, [{"hotkey": "hk", "address": a, "notional": 5000.0, "fills": 3, "pay_alpha": 1.5,
                                "eligible": True, "agent_verified": agent, "avg_equity_usd": 1100.0}])  # fmt: skip
    rec = s.account_record(a.upper().replace("0X", "0x"))
    assert rec is not None and rec["hotkey"] == "hk" and rec["linked"] is False
    r = rec["record"]
    assert r["record_days"] == 3 and r["return_days_90d"] == 3 and r["losing_days_90d"] == 1 and r["agent_days"] == 1
    assert r["return_90d"] == pytest.approx(0.089) and r["return_all"] == pytest.approx(0.089)
    assert r["worst_drop_90d"] == pytest.approx(0.1) and r["worst_drop_all"] == pytest.approx(0.1)
    assert (r["first_day"], r["last_day"]) == ("2026-10-01", "2026-10-06")
    days = rec["days"]
    assert [d["return"] for d in days] == [
        None,
        pytest.approx(0.1),
        pytest.approx(-0.1),
        None,
        None,
        pytest.approx(0.1),
    ]
    assert [round(d["index"], 4) for d in days] == [1.0, 1.1, 0.99, 0.99, 0.99, 1.089]
    assert [d["scored"] for d in days] == [False] * 4 + [True] * 2 and days[0]["hotkey"] is None
    assert days[-1] == {"day": "2026-10-06", "scored": True, "hotkey": "hk", "return": pytest.approx(0.1),
                        "index": pytest.approx(1.089), "avg_equity_usd": 1100.0, "volume_usd": 5000.0, "fills": 3,
                        "pay_alpha": 1.5, "planned_alpha": 1.5, "earned_alpha": 0.0, "eligible": True,
                        "agent_verified": True}  # fmt: skip
    assert "days" not in (s.account_record(a, with_days=False) or {})


def test_a_record_without_known_returns_says_so_with_nulls(tmp_path: Path) -> None:
    s = Store(tmp_path / "n.sqlite")
    a = "0x" + "bb" * 20
    s.put_miner_days("2026-10-05", [{"hotkey": "hk", "address": a}])
    r = (s.account_record(a) or {})["record"]
    assert r["record_days"] == 0 and r["return_90d"] is None and r["worst_drop_90d"] is None
    assert r["losing_days_90d"] is None and r["return_days_90d"] is None and r["return_all"] is None


def test_one_missing_day_does_not_shorten_the_return_series(tmp_path: Path) -> None:
    """199 stored days, one of them (ten days ago) missing and one unknown: the last 90 known returns are still 90,
    reaching back over the gaps, and each is the return of two consecutive known days."""
    from datetime import date, timedelta

    s = Store(tmp_path / "g.sqlite")
    start = date(2026, 4, 1)
    days = [(start + timedelta(days=i)).isoformat() for i in range(200)]
    for i, d in enumerate(days):
        if i == 189:
            continue  # no account value that day
        s.put_equity("0xA", d, 100_000.0 + 100 * i, 0.0, known=i != 150)
    dated = s.dated_returns("0xA", 90)
    assert len(dated) == 90 and len(s.returns("0xA", 90)) == 90
    assert days[189] not in dated and days[190] not in dated and days[-1] in dated
    assert list(dated) == sorted(dated)
    assert dated[days[-1]] == pytest.approx(1.0 / 1198.0)
    assert len(s.dated_returns("0xA", 500)) == 195  # every known return: 199 pairs of days, four broken


def test_window_reads_stop_at_the_scored_day(tmp_path: Path) -> None:
    """Scoring 2026-10-03 again, with later days already stored: their returns, activity and reports are not read."""
    s = Store(tmp_path / "w.sqlite")
    for i, value in enumerate((100_000.0, 110_000.0, 121_000.0, 60_000.0, 30_000.0)):
        day = f"2026-10-{i + 1:02d}"
        s.put_equity("0xA", day, value, 0.0)
        s.put_activity("0xA", day, 1, 1, 10.0)
    assert s.returns("0xA", 90, "2026-10-03") == pytest.approx([0.1, 0.1])
    assert list(s.dated_returns("0xA", 90, "2026-10-03")) == ["2026-10-02", "2026-10-03"]
    assert len(s.returns("0xA", 90)) == 4
    assert s.activity_window("0xA", 30, "2026-10-03") == (3, 3, 30.0)
    assert s.mean_equity("0xA", 30, "2026-10-03") == pytest.approx(110_333.33, abs=0.01)
    s.put_penalty("0xB", 40, "2026-10-02", "hk", "mirrored")
    s.put_penalty("0xC", 40, "2026-10-03", "hk", "mirrored")
    assert s.penalties(14, before_day="2026-10-03") == {"0xb": 40} and set(s.penalties(14)) == {"0xb", "0xc"}


def test_a_renewed_penalty_keeps_the_report_that_was_in_force_for_a_re_score(tmp_path: Path) -> None:
    """Reported on 10-16 until day 30, renewed on 10-21 until day 35: a re-score of 10-21 still sees the first
    report, and a re-score that no longer reports the address on 10-21 drops only that day's renewal."""
    s = Store(tmp_path / "p.sqlite")
    s.put_penalty("0xAA", 30, "2026-10-16", "hk", "mirrored 60%")
    s.put_penalty("0xaa", 35, "2026-10-21", "hk", "mirrored 60%")
    assert s.penalties(5, before_day="2026-10-21") == {"0xaa": 30}
    assert s.penalties(5) == {"0xaa": 35} and s.penalties(32) == {"0xaa": 35}
    s.put_penalties("2026-10-21", [("0xaa", 35, "hk", "mirrored 60%"), ("0xbb", 35, "hk", "tied to 0xaa")])
    assert s.penalties(5) == {"0xaa": 35, "0xbb": 35}
    s.put_penalties("2026-10-21", [])  # the day scored again without a report
    assert s.penalties(5) == {"0xaa": 30} and s.penalties(5, before_day="2026-10-21") == {"0xaa": 30}


def test_penalties_from_before_step_12_become_one_row_per_report(tmp_path: Path) -> None:
    from sqlalchemy import text

    path = tmp_path / "old.sqlite"
    old = Store(path)
    with old._engine.begin() as c:  # the table as it was: one row per address
        c.execute(text("DROP TABLE penalties"))
        c.execute(
            text(
                "CREATE TABLE penalties (address VARCHAR(42) NOT NULL, until_day INTEGER NOT NULL, day VARCHAR(10), "
                "hotkey VARCHAR(64), reason TEXT, PRIMARY KEY (address))"
            )
        )
        c.execute(text("INSERT INTO penalties VALUES ('0xaa', 30, '2026-10-16', 'hk', 'mirrored 60%')"))
        c.execute(text("UPDATE meta SET value = '11' WHERE key = 'schema_version'"))
    old.close()
    s = Store(path)
    assert s.migrations_applied == [
        "12: penalties: one row per report",
        "13: miner_days.joined_day",
        "14: earned_days: what the chain paid per hotkey and UTC day, from the recorded epochs",
        "15: equity.offmarket_moves",
        "16: miner_days.legacy_credit",
        "17: explorer_txs and recording_gaps (new tables, made by create_all)",
        "18: miner_days: the skill week",
    ]
    s.put_penalty("0xaa", 35, "2026-10-21", "hk", "mirrored 60%")
    assert s.penalties(5, before_day="2026-10-21") == {"0xaa": 30} and s.penalties(5) == {"0xaa": 35}
    assert Store(path).migrations_applied == []


def test_step_13_adds_the_join_day_to_an_existing_record(tmp_path: Path) -> None:
    from sqlalchemy import text

    path = tmp_path / "old.sqlite"
    old = Store(path)
    with old._engine.begin() as c:  # a record from before the join day was published
        c.execute(text("ALTER TABLE miner_days DROP COLUMN joined_day"))
        c.execute(text("UPDATE meta SET value = '12' WHERE key = 'schema_version'"))
    old.close()
    s = Store(path)
    assert s.migrations_applied == [
        "13: miner_days.joined_day",
        "14: earned_days: what the chain paid per hotkey and UTC day, from the recorded epochs",
        "15: equity.offmarket_moves",
        "16: miner_days.legacy_credit",
        "17: explorer_txs and recording_gaps (new tables, made by create_all)",
        "18: miner_days: the skill week",
    ]
    s.put_miner_days("2026-10-21", [{"hotkey": "hk", "address": "0xa", "joined_day": "2026-09-30"}])
    assert s.miner_days("hk")[0]["joined_day"] == "2026-09-30"
    assert Store(path).migrations_applied == []


def test_readers_open_the_record_without_changing_it(tmp_path: Path) -> None:
    """The interface and the health check open an existing, migrated record read-only (no schema changes); a missing
    or unmigrated one is refused with a clear message."""
    from sqlalchemy import text

    from kokoah_subnet.validator.health import check

    path = tmp_path / "r.sqlite"
    with pytest.raises(RuntimeError, match="the validator creates it"):
        Store(path, create=False)
    writer = Store(path)
    writer.put_day("2026-10-21", 2, '{"x": 1}')
    reader = Store(path, create=False)
    assert reader.migrations_applied == [] and reader.day("2026-10-21") == '{"x": 1}'
    assert "no weights submitted yet" in check(reader)["problems"]
    with writer._engine.begin() as c:
        c.execute(text("UPDATE meta SET value = '1' WHERE key = 'schema_version'"))
    with pytest.raises(RuntimeError, match="start the validator of this release first"):
        Store(path, create=False)


def _epoch(s: Store, block: int, at: str, paid: dict[str, float]) -> None:
    """One recorded epoch that ran at `at` (ISO, UTC) paying each hotkey its alpha."""
    from datetime import datetime

    rows = [{"uid": i, "hotkey": hk, "emission": alpha} for i, (hk, alpha) in enumerate(paid.items())]
    assert s.put_epoch(block, block, 360, 0.01, rows, at=datetime.fromisoformat(at))


def test_earned_is_what_the_chain_paid_each_utc_day(tmp_path: Path) -> None:
    """The epochs this validator recorded, summed per hotkey and UTC day: what a miner actually received."""
    s = Store(tmp_path / "v.sqlite")
    _epoch(s, 1_000, "2026-11-12T22:00:00+00:00", {"hkA": 147.6, "hkOwner": 10.0})
    _epoch(s, 1_360, "2026-11-12T23:30:00+00:00", {"hkA": 147.6, "hkB": 0.0})
    _epoch(s, 1_720, "2026-11-13T00:40:00+00:00", {"hkA": 147.6})
    earned = s.earned_by_day()
    assert earned["hkA"] == {"2026-11-12": pytest.approx(295.2), "2026-11-13": pytest.approx(147.6)}
    assert "hkB" not in earned  # nothing paid
    assert s.earned_by_day(["hkA"]).keys() == {"hkA"} and s.earned_by_day([]) == {}


def test_an_address_earns_what_its_hotkey_was_paid_while_it_was_scored_with_it(tmp_path: Path) -> None:
    """A day's payment counts for the address the hotkey was scored with on the latest scored day before it: after
    the hotkey moves to another address, what it is paid counts for that one."""
    from sqlalchemy import insert

    from kokoah_subnet.validator import schema as S

    s = Store(tmp_path / "v.sqlite")
    with s._engine.begin() as c:
        for day, address in (("2026-11-11", "0xold"), ("2026-11-12", "0xold"), ("2026-11-13", "0xnew")):
            c.execute(insert(S.miner_days).values(day=day, hotkey="hkA", address=address, pay_alpha=2952.0))
    _epoch(s, 1_000, "2026-11-12T10:00:00+00:00", {"hkA": 100.0})  # paid on the weights of 11-11 (0xold)
    _epoch(s, 1_360, "2026-11-13T10:00:00+00:00", {"hkA": 200.0})  # the weights of 11-12 (0xold)
    _epoch(s, 1_720, "2026-11-14T10:00:00+00:00", {"hkA": 300.0})  # the weights of 11-13 (0xnew)
    _epoch(s, 2_080, "2026-11-11T10:00:00+00:00", {"hkA": 50.0})  # before any scored day: no address yet
    assert s.earned_by_address_day("0xOLD", ["hkA"]) == {"2026-11-12": 100.0, "2026-11-13": 200.0}
    assert s.earned_by_address_day("0xnew", ["hkA"]) == {"2026-11-14": 300.0}
    assert s.miner_hotkeys() == ["hkA"]


def test_the_subnet_totals_show_what_was_planned_and_what_the_chain_paid(tmp_path: Path) -> None:
    from sqlalchemy import insert

    from kokoah_subnet.validator import schema as S

    s = Store(tmp_path / "v.sqlite")
    with s._engine.begin() as c:
        for i, (day, price) in enumerate((("2026-11-12", 1.5), ("2026-11-13", 2.0))):
            c.execute(insert(S.days).values(day=day, day_index=i, paid_alpha=2952.0, burn_alpha=0.0, price_usd=price))
            c.execute(insert(S.miner_days).values(day=day, hotkey="hkA", address="0xa", pay_alpha=2952.0))
    _epoch(s, 1_000, "2026-11-13T10:00:00+00:00", {"hkA": 100.0, "hkOwner": 999.0})  # the owner isn't a miner
    _epoch(s, 1_360, "2026-11-14T10:00:00+00:00", {"hkA": 200.0})  # today, not scored: the latest price
    totals = s.subnet_totals()
    assert totals["planned_alpha"] == totals["paid_alpha"] == pytest.approx(5904.0)
    assert totals["earned_alpha"] == pytest.approx(300.0)
    assert totals["earned_usd"] == pytest.approx(100.0 * 2.0 + 200.0 * 2.0)


def test_epochs_recorded_before_the_earned_table_are_backfilled(tmp_path: Path) -> None:
    """A store from before earned_days: the migration sums the epochs it recorded into it."""
    from datetime import datetime

    from sqlalchemy import delete, insert

    from kokoah_subnet.validator import schema as S
    from kokoah_subnet.validator.migrations import _backfill_earned

    s = Store(tmp_path / "v.sqlite")
    _epoch(s, 1_000, "2026-11-12T23:00:00+00:00", {"hkA": 100.0, "hkB": 0.0})
    _epoch(s, 1_360, "2026-11-13T01:00:00+00:00", {"hkA": 50.0})
    with s._engine.begin() as c:
        c.execute(delete(S.earned_days))  # as before the table existed
        c.execute(insert(S.epochs).values(block=2_000, at=datetime.fromisoformat("2026-11-13T02:00:00+00:00"), step=1))
        c.execute(insert(S.epoch_neurons).values(block=2_000, uid=0, hotkey="hkA", emission=25.0))
    with s._engine.begin() as c:
        _backfill_earned(c, False)
        _backfill_earned(c, False)  # run again: the same totals
    assert s.earned_by_day() == {"hkA": {"2026-11-12": 100.0, "2026-11-13": 75.0}}


def test_the_first_whole_value_day_is_read_over_its_own_points(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec 6.7: the day before the switch was measured on the perps account's value, which a unified account may have
    at nothing; the switch day's return comes from its own whole-value points and the perps profit, over the whole
    value. Days before stay on the perps windows."""
    from dataclasses import replace

    import kokoah_subnet.validator.store as store_module
    from kokoah_subnet.mechanism import DEFAULT

    params = replace(DEFAULT, whole_value_from="2026-11-14")
    monkeypatch.setattr(store_module, "DEFAULT", params)
    s = Store(tmp_path / "v.sqlite")
    # the perps window: the 13th as scored before the switch, then nothing in perps (collateral moved to spot)
    _record(s, "0xA", "2026-11-13", [(0, 10_000.0, 0.0), (24, 10_100.0, 100.0)])
    # the whole value's window from the 14th: about 10,300, a profit of 103 in the perps account's record
    s.put_equity_points(
        "0xA", "week", [(_ms("2026-11-14", h), 10_300.0 + h * 103 / 24) for h in (0, 12, 24)], "2026-11-14"
    )
    s.put_equity_points(
        "0xA",
        profit_key("2026-11-14"),
        [(_ms("2026-11-14", h), 100.0 + h * 103 / 24) for h in (0, 12, 24)],
        "2026-11-14",
    )
    s.put_equity("0xA", "2026-11-12", 10_000.0, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-13", 0.0, 0.0, offmarket_moves=())  # the perps value at the day's end: nothing
    s.put_equity("0xA", "2026-11-14", 10_403.0, 0.0, offmarket_moves=())
    returns = s.dated_returns("0xA", 5)
    assert returns["2026-11-14"] == pytest.approx(103 / 10_300.0)


def test_the_switch_day_has_no_return_without_its_points(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A switch day stored without the exchange's points around it (an address first scored long after): the day
    before holds the perps value, the day itself the whole value, so the whole day at once would count the spot
    balance as made that day. It has no return."""
    from dataclasses import replace

    import kokoah_subnet.validator.store as store_module
    from kokoah_subnet.mechanism import DEFAULT

    monkeypatch.setattr(store_module, "DEFAULT", replace(DEFAULT, whole_value_from="2026-11-14"))
    s = Store(tmp_path / "v.sqlite")
    s.put_equity("0xA", "2026-11-12", 20_000.0, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-11-13", 20_000.0, 0.0, offmarket_moves=())  # perps $20,000 (and $50,000 in spot)
    s.put_equity("0xA", "2026-11-14", 70_000.0, 0.0, offmarket_moves=())  # the whole value
    s.put_equity("0xA", "2026-11-15", 70_000.0, 0.0, offmarket_moves=())
    assert s.dated_returns("0xA", 5) == {"2026-11-13": 0.0, "2026-11-15": 0.0}


def test_a_day_s_profit_comes_from_one_request(tmp_path: Path) -> None:
    """The exchange's profit history starts from zero at each window's first point, so one moment reads differently
    from one request to the next. Points kept from two requests (the old way) show a step that was never made; the
    day's own request's points (`profit_key`) give the day's true profit, and are read first."""
    s = Store(tmp_path / "v.sqlite")
    day = "2026-11-14"
    values = [(_ms(day, h), 20_000.0) for h in (0, 6, 12, 18, 24)]
    s.put_equity_points("0xA", "perpWeek", values, day)
    # the old way: the day's first points from one request, the rest from the next (its baseline 135 lower)
    old = [
        (_ms(day, 0), 1_000.0),
        (_ms(day, 6), 1_000.0),
        (_ms(day, 12), 865.0),
        (_ms(day, 18), 865.0),
        (_ms(day, 24), 865.0),
    ]
    s.put_equity_points("0xA", "perpWeek:pnl", old, day)
    s.put_equity("0xA", "2026-11-13", 20_000.0, 0.0, offmarket_moves=())
    s.put_equity("0xA", day, 20_000.0, 0.0, offmarket_moves=())
    assert s.dated_returns("0xA", 5) == {day: pytest.approx(-135 / 20_000)}  # a loss never made
    # the day's own request: flat all day
    s.put_equity_points("0xA", profit_key(day), [(t, 865.0) for t, _ in values], day)
    assert s.dated_returns("0xA", 5) == {day: 0.0}


def test_a_day_whose_profit_does_not_count_counts_only_a_loss(tmp_path: Path) -> None:
    """A thin or cut day kept its profit back when it was scored; read again over points from another request (a day
    repaired after the update), its profit still never counts: only a loss would."""
    s = Store(tmp_path / "v.sqlite")
    day = "2026-11-14"
    s.put_equity_points("0xA", "perpWeek", [(_ms(day, h), 20_000.0) for h in (0, 12, 24)], day)
    s.put_equity_points("0xA", profit_key(day), [(_ms(day, h), 135.0 * h / 24) for h in (0, 12, 24)], day)
    s.put_equity("0xA", "2026-11-13", 20_000.0, 0.0, offmarket_moves=())
    # scored with a profit of 100 held back (a thin day); the points read later show 135
    s.put_equity("0xA", day, 20_000.0, -100.0, offmarket_pnl=100.0, offmarket_moves=())
    assert s.dated_returns("0xA", 5) == {day: 0.0}


def test_the_skill_week_reads_only_its_days_since_joining(tmp_path: Path) -> None:
    s = Store(tmp_path / "v.sqlite")
    for day, notional, fee in (("2026-12-24", 9e6, 4000.0), ("2026-12-25", 1e6, 450.0), ("2026-12-30", 2e6, 900.0)):
        s.put_miner_days(
            day, [{"hotkey": "hk", "address": "0xa", "credited_notional": notional, "credited_credit": fee}]
        )
    assert s.credited_week("hk", "2026-12-31", 6) == (3e6, 1350.0)  # 12-25 to 12-30: 12-24 is too old
    assert s.credited_week("hk", "2026-12-31", 6, after="2026-12-25") == (2e6, 900.0)
    assert s.credited_week("other", "2026-12-31", 6) == (0.0, 0.0)


def test_daily_profits_take_the_recorded_profit_and_never_guess_a_day(tmp_path: Path) -> None:
    from kokoah_subnet.mechanism import DEFAULT

    s = Store(tmp_path / "v.sqlite")
    s.put_equity("0xA", "2026-12-26", 1_000.0, 0.0, offmarket_moves=())
    s.put_equity("0xA", "2026-12-27", 1_600.0, 500.0, offmarket_moves=())  # no points: 500 moved in, 100 made
    s.put_equity("0xA", "2026-12-28", 1_550.0, 0.0, offmarket_moves=())
    # 12-29 is missing, so neither it nor the day after it is known without recorded points
    s.put_equity("0xA", "2026-12-30", 1_700.0, 0.0, offmarket_moves=())
    day = "2026-12-31"
    s.put_equity_points("0xA", DEFAULT.value_window, [(_ms(day, 0), 1_700.0), (_ms(day, 24), 1_940.0)], day)
    s.put_equity_points("0xA", profit_key(day), [(_ms(day, 0), 0.0), (_ms(day, 24), 240.0)], day)
    s.put_equity("0xA", day, 1_940.0, 0.0, offmarket_moves=())
    assert s.daily_profits("0xA", 7, day) == [None, None, pytest.approx(100.0), pytest.approx(-50.0), None, None, 240.0]
    assert s.daily_profits("0xA", 7, day, after="2026-12-30") == [240.0]
    assert s.daily_profits("0xA", 7, day, after=day) == []


def test_a_profit_held_back_counts_only_as_a_loss(tmp_path: Path) -> None:
    from kokoah_subnet.mechanism import DEFAULT

    s = Store(tmp_path / "v.sqlite")
    for day, made in (("2026-12-29", 300.0), ("2026-12-30", -80.0)):
        s.put_equity_points("0xA", DEFAULT.value_window, [(_ms(day, 0), 5e3), (_ms(day, 24), 5e3 + made)], day)
        s.put_equity_points("0xA", profit_key(day), [(_ms(day, 0), 0.0), (_ms(day, 24), made)], day)
        s.put_equity("0xA", day, 5e3 + made, 0.0, offmarket_pnl=300.0, offmarket_moves=())
    assert s.daily_profits("0xA", 2, "2026-12-30") == [0.0, pytest.approx(-80.0)]


def test_step_18_adds_the_skill_week_to_an_existing_record(tmp_path: Path) -> None:
    from sqlalchemy import text

    path = tmp_path / "old.sqlite"
    old = Store(path)
    old.put_miner_days("2026-12-27", [{"hotkey": "hk", "address": "0xa", "credited_notional": 5.0}])
    with old._engine.begin() as c:  # a record from before the skill week
        for column in ("week_profit_usd", "week_fees_usd", "week_score_usd"):
            c.execute(text(f"ALTER TABLE miner_days DROP COLUMN {column}"))
        c.execute(text("UPDATE meta SET value = '17' WHERE key = 'schema_version'"))
    old.close()
    s = Store(path)
    assert s.migrations_applied == ["18: miner_days: the skill week"]
    s.put_miner_days("2026-12-29", [{"hotkey": "hk", "address": "0xa", "week_score_usd": 1350.0}])
    rows = {r["day"]: r for r in s.miner_days("hk")}
    assert rows["2026-12-29"]["week_score_usd"] == 1350.0
    assert rows["2026-12-27"]["credited_notional"] == 5.0 and rows["2026-12-27"]["week_score_usd"] is None

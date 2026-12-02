"""Spec 7.2: the recorder (every bound address's own order transactions, kept through the day) and the proof that a
history fill came from an order placed with the scored builder."""

import json
import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from kokoah_subnet.binding import AcceptedBinding
from kokoah_subnet.mechanism.fills import Fill
from kokoah_subnet.mechanism.proof import (
    ASSETS,
    Gap,
    OrderIndex,
    OrderInfo,
    Resolution,
    _Spans,
    compact_tx,
    open_order_cloids,
    origin_count,
    parse_order_status,
)
from kokoah_subnet.validator import recorder
from kokoah_subnet.validator.hyperliquid import HyperliquidInfo
from kokoah_subnet.validator.proof import Lookups, prove_history_fills
from kokoah_subnet.validator.recorder import (
    FULL,
    INSPECT_MARGIN_MS,
    MAX_INTERVAL_S,
    MIN_INTERVAL_S,
    inspect_gaps,
    read_address,
    record_step,
    save_read,
)
from kokoah_subnet.validator.store import Store

ME, BUILDER, OTHER = "0x" + "a1" * 20, "0x" + "b1" * 20, "0x" + "c1" * 20
T0 = 1_796_000_000_000  # a time in the scored day (ms)
C1, C2, C3 = ("0x" + f"{i:032x}" for i in (1, 2, 3))
COINS = {0: "BTC"}


def _order(t: int, h: str, cloid: str | None = None, builder: str | None = BUILDER, **o: Any) -> dict[str, Any]:
    order = {"a": 0, "b": True, "p": "100", "s": "1", "r": False, "t": {"limit": {"tif": "Alo"}}, **o}
    if cloid:
        order["c"] = cloid
    action: dict[str, Any] = {"type": "order", "orders": [order], "grouping": "na"}
    if builder:
        action["builder"] = {"b": builder, "f": 10}
    return {"hash": h, "time": t, "user": ME, "action": action, "error": None}


def _edit(ref: int | str, new_cloid: str | None) -> dict[str, Any]:
    order: dict[str, Any] = {"a": 0, "b": True, "p": "101", "s": "1", "r": False, "t": {"limit": {"tif": "Alo"}}}
    if new_cloid:
        order["c"] = new_cloid
    return {"oid": ref, "order": order}


def _modify(t: int, h: str, ref: int | str, new_cloid: str | None) -> dict[str, Any]:
    return {"hash": h, "time": t, "user": ME, "action": {"type": "modify", **_edit(ref, new_cloid)}, "error": None}


def _fill(
    t: int, cloid: str | None = None, h: str | None = None, crossed: bool = False, oid: int | None = None
) -> Fill:
    return Fill(t, ME, "BTC", "B", 100.0, 1.0, crossed, 0.0, source="history", cloid=cloid, hash=h, oid=oid)


def _info(oid: int, t: int, cloid: str | None = None, sz: float = 1.0) -> OrderInfo:
    return OrderInfo(oid, "BTC", True, 100.0, sz, t, cloid)


def _r(
    index: OrderIndex, f: Fill, orders: Mapping[int, OrderInfo | None] | None = None, coins: Any = None
) -> Resolution:
    return index.evaluate(orders or {}, coins).resolve(f)


# --- the proof (pure) ---


def test_a_taker_fill_is_proven_by_its_own_transaction() -> None:
    index = OrderIndex([_order(T0, "0xaa"), _order(T0 + 5, "0xbb", builder=OTHER)], BUILDER, ME)
    assert _r(index, _fill(T0, h="0xaa", crossed=True)) is True
    assert _r(index, _fill(T0 + 5, h="0xbb", crossed=True)) is False  # another builder's
    assert _r(index, _fill(T0, h="0xaa", crossed=False)) is False  # a resting fill's hash proves nothing


def test_a_client_order_id_proves_a_fill_when_every_order_that_used_it_was_kokoahs() -> None:
    placed = _order(T0, "0x01", C1)
    assert _r(OrderIndex([placed], BUILDER, ME), _fill(T0 + 10, C1)) is True
    assert _r(OrderIndex([placed], BUILDER, ME), _fill(T0 - 10, C1)) is False  # placed after the fill
    assert _r(OrderIndex([_order(T0, "0x01", C1, builder=None)], BUILDER, ME), _fill(T0 + 10, C1)) is False
    # the same id used again by an order without the builder, before the fill: the fill could be that order's
    reused = OrderIndex([placed, _order(T0 + 5, "0x02", C1, builder=None)], BUILDER, ME)
    assert _r(reused, _fill(T0 + 10, C1)) is False
    assert _r(reused, _fill(T0 + 3, C1)) is True  # ... but not before it
    # the fill's own order settles it: placed at T0 by the Kokoah order with that id
    assert _r(reused, _fill(T0 + 10, C1, oid=4)) == frozenset({4})
    assert _r(reused, _fill(T0 + 10, C1, oid=4), {4: _info(4, T0, C1)}) is True
    assert _r(reused, _fill(T0 + 10, C1, oid=4), {4: _info(4, T0 + 5, C1)}) is False


def test_failed_transactions_other_signers_and_malformed_ones_place_nothing() -> None:
    failed = {**_order(T0, "0x01", C1), "error": "Insufficient margin"}
    other = {**_order(T0, "0x02", C2), "user": "0x" + "d1" * 20}
    junk: list[Any] = [{"time": "soon", "user": ME, "action": {"type": "order"}}, "not a map", {"user": ME}]
    index = OrderIndex([failed, other, *junk], BUILDER, ME)
    assert _r(index, _fill(T0 + 10, C1)) is False
    assert _r(index, _fill(T0 + 10, C2)) is False
    assert index.builder_hashes == set() and index.origins == []


def test_an_edit_is_traced_to_the_order_it_changed() -> None:
    """An edit names no builder: the order it changed (by client order id or by order id) must be Kokoah's."""
    by_cloid = [_order(T0, "0x01", C1), _modify(T0 + 10, "0x02", C1, C2)]
    assert _r(OrderIndex(by_cloid, BUILDER, ME), _fill(T0 + 20, C2)) is True
    not_ours = [_order(T0, "0x01", C1, builder=None), _modify(T0 + 10, "0x02", C1, C2)]
    assert _r(OrderIndex(not_ours, BUILDER, ME), _fill(T0 + 20, C2)) is False
    # the edit names the order by its order id: the exchange's orderStatus gives that order's own time and id
    by_oid = OrderIndex([_order(T0, "0x01", C1), _modify(T0 + 10, "0x02", 555, C2)], BUILDER, ME)
    assert _r(by_oid, _fill(T0 + 20, C2)) == frozenset({555})
    assert _r(by_oid, _fill(T0 + 20, C2), {555: _info(555, T0, C1)}) is True
    assert _r(by_oid, _fill(T0 + 20, C2), {555: None}) is False  # unknown to the exchange
    assert _r(by_oid, _fill(T0 + 20, C2), {555: _info(555, T0, C3)}) is False  # an id never recorded
    # batchModify, and a chain of edits: C1 -> C2 -> C3
    batch = {"hash": "0x03", "time": T0 + 20, "user": ME, "error": None}
    batch["action"] = {"type": "batchModify", "modifies": [_edit(C2, C3), _edit(C1, None)]}
    chain = OrderIndex([_order(T0, "0x01", C1), _modify(T0 + 10, "0x02", C1, C2), batch], BUILDER, ME)
    assert _r(chain, _fill(T0 + 30, C3)) is True


def test_edit_chains_cost_time_in_proportion_to_the_recording() -> None:
    """Each verdict is reached once: forty orders each edited through the same thirteen ids, and one order edited
    five hundred times (as a chart drag does), are proven at once and in full."""
    txs = []
    for i in range(40):
        t = T0 + i * 1000
        txs.append(_order(t, f"0x{i:x}00", "0xl0"))
        txs += [_modify(t + k, f"0x{i:x}{k:02x}", f"0xl{k - 1}", f"0xl{k}") for k in range(1, 13)]
    txs.append(_order(T0 + 100_000, "0xd0", C1))
    txs += [_modify(T0 + 100_000 + k, f"0xd{k:04x}", C1, C1) for k in range(1, 501)]
    started = time.monotonic()
    index = OrderIndex(txs, BUILDER, ME)
    evaluation = index.evaluate({}, None)
    assert evaluation.resolve(_fill(T0 + 99_000, "0xl12")) is True
    assert evaluation.resolve(_fill(T0 + 200_000, C1)) is True
    assert time.monotonic() - started < 2.0


def test_an_order_without_a_client_order_id_is_matched_at_its_own_millisecond() -> None:
    index = OrderIndex([_order(T0, "0x01"), _order(T0 + 7, "0x02", builder=None)], BUILDER, ME)
    fill = _fill(T0 + 100, oid=777)
    assert _r(index, fill) == frozenset({777})
    assert _r(index, fill, {777: _info(777, T0)}) == frozenset({ASSETS})  # the asset map is needed
    assert _r(index, fill, {777: _info(777, T0)}, COINS) is True
    assert _r(index, fill, {777: _info(777, T0, sz=2.0)}, COINS) is False  # not that order's size
    assert _r(index, fill, {777: _info(777, T0 + 7)}, COINS) is False  # the order at that ms was not Kokoah's
    assert _r(index, fill, {777: _info(777, T0)}, {0: "ETH"}) is False  # another coin
    assert _r(index, fill, {777: None}, COINS) is False


def test_a_gap_hides_nothing_once_the_open_orders_are_read() -> None:
    """A gap from T0 - 1000 to T0 - 500; the open orders read at T0 - 400 held one with C1, placed before the gap's
    end. From then on C1 proves nothing alone; other ids do, and so does each fill's own order."""
    txs = [_order(T0 - 2000, "0x00", C1), _order(T0 - 1500, "0x04", C3), _order(T0, "0x01", C1)]
    txs += [_order(T0 + 5, "0x02", C2), _order(T0 + 9, "0x03")]
    gap = Gap(T0 - 1000, T0 - 500, T0 - 400, frozenset({C1}))
    index = OrderIndex(txs, BUILDER, ME, [gap])
    assert _r(index, _fill(T0 + 10, C2)) is True
    assert _r(index, _fill(T0 + 10, C1)) is False  # no order id to settle it
    assert _r(index, _fill(T0 + 10, C1, oid=5), {5: _info(5, T0, C1)}) is True  # its own order: placed at T0
    assert _r(index, _fill(T0 + 10, C1, oid=5), {5: _info(5, T0 - 700, C1)}) is False  # placed in the gap
    assert _r(index, _fill(T0 - 450, C3)) is False  # before the open orders were read
    assert _r(index, _fill(T0 + 10, C3)) is True  # ... and after: C3 was not among them
    assert _r(index, _fill(T0 + 10, h="0x01", crossed=True)) is True  # a taker's own transaction always counts
    # a gap whose open orders were never read: nothing after it counts by its id alone
    blind = OrderIndex(txs, BUILDER, ME, [Gap(T0 - 1000, T0 - 500, None)])
    assert _r(blind, _fill(T0 + 10, C2)) is False
    assert _r(blind, _fill(T0 + 10, C2, oid=6), {6: _info(6, T0 + 5, C2)}) is True
    assert _r(blind, _fill(T0 + 10, oid=7), {7: _info(7, T0 + 9)}, COINS) is True


def test_an_order_placed_in_a_gap_with_a_reused_id_is_not_counted() -> None:
    """The attack: a Kokoah order with C1 is placed and canceled; in a gap another builder's order takes C1 and rests
    for weeks. The read of open orders after the gap lists it, so its fill is refused however late it comes."""
    txs = [_order(T0, "0x01", C1)]
    gap = Gap(T0 + 1000, T0 + 2000, T0 + 3000, open_order_cloids([{"oid": 9, "timestamp": T0 + 1500, "cloid": C1}]))
    index = OrderIndex(txs, BUILDER, ME, [gap])
    late = T0 + 40 * 86_400_000
    assert _r(index, _fill(late, C1)) is False
    assert _r(index, _fill(late, C1, oid=9), {9: _info(9, T0 + 1500, C1)}) is False
    assert _r(index, _fill(T0 + 500, C1)) is True  # a fill before the gap is not touched by it


def test_a_triggered_order_is_tainted_whatever_its_time() -> None:
    """A stop placed unseen in a gap carries its trigger's time once triggered; its id is tainted all the same, and a
    triggered order without an id is never matched to whatever order was placed at its trigger's millisecond."""
    child = {
        "oid": 9,
        "timestamp": T0 + 90_000,
        "cloid": C1,
        "orderType": "Stop Limit",
        "triggerCondition": "Triggered",
    }
    gap = Gap(T0 + 1000, T0 + 2000, T0 + 100_000, open_order_cloids([child]))
    index = OrderIndex([_order(T0, "0x01", C1), _order(T0 + 90_000, "0x02")], BUILDER, ME, [gap])
    assert _r(index, _fill(T0 + 200_000, C1)) is False
    stop = OrderInfo(8, "BTC", True, 100.0, 1.0, T0 + 90_000, None, trigger=True)
    assert _r(index, _fill(T0 + 200_000, oid=8), {8: stop}, COINS) is False
    assert _r(index, _fill(T0 + 200_000, oid=8), {8: _info(8, T0 + 90_000)}, COINS) is True  # a plain limit order


def test_a_stop_edited_on_the_chart_is_traced_through_the_exchanges_answers() -> None:
    """The shapes the exchange gives (captured, addresses replaced): a stop-loss placed with Kokoah's builder, moved on
    the chart (a modify naming it by order id, giving it a new client order id), then triggered: the fill's order is
    the triggered child, whose time is the trigger's."""
    placed = _order(T0, "0x01", C1, r=True)
    placed["action"]["orders"][0]["t"] = {"trigger": {"isMarket": True, "triggerPx": "59000", "tpsl": "sl"}}
    moved: dict[str, Any] = {
        "oid": 615684760497,
        "order": {"a": 0, "b": True, "p": "62538", "s": "0", "r": True, "c": C2},
    }
    moved["order"]["t"] = {"trigger": {"isMarket": True, "triggerPx": "59560", "tpsl": "sl"}}
    modify = {"hash": "0x02", "time": T0 + 165_000, "user": ME, "error": None, "action": {"type": "modify", **moved}}
    child = {
        "status": "order",
        "order": {
            "status": "filled",
            "order": {
                "coin": "BTC",
                "side": "B",
                "limitPx": "65516.0",
                "origSz": "4.77098",
                "oid": 615686764273,
                "timestamp": T0 + 330_000,
                "cloid": C2,
                "orderType": "Stop Market",
                "isTrigger": False,
                "triggerCondition": "Triggered",
                "isPositionTpsl": True,
                "reduceOnly": True,
            },
        },
    }
    info = parse_order_status(615686764273, child)
    assert info is not None and info.trigger and info.cloid == C2
    original = OrderInfo(615684760497, "BTC", True, 62000.0, 0.0, T0, C1, trigger=True)
    index = OrderIndex([placed, modify], BUILDER, ME)
    fill = _fill(T0 + 330_000, C2, h="0x" + "5e" * 32, crossed=True, oid=615686764273)  # the trigger's own hash
    assert _r(index, fill) == frozenset({615684760497})
    assert _r(index, fill, {615684760497: original}) is True


def test_open_order_client_ids_include_the_attached_take_profits_and_stops() -> None:
    orders = [
        {"oid": 1, "timestamp": T0, "cloid": C1, "children": [{"oid": 2, "timestamp": T0, "cloid": C2}]},
        {"order": {"oid": 3, "timestamp": T0 + 10, "cloid": C3}},
        {"oid": 4, "timestamp": T0},  # no id
        "junk",
    ]
    assert open_order_cloids(orders) == {C1, C2, C3}  # every open order's, whatever its time
    assert open_order_cloids({"not": "a list"}) == frozenset()


def test_order_status_answers() -> None:
    order = {
        "coin": "xyz:XYZ100",
        "side": "A",
        "limitPx": "25000.5",
        "origSz": "0.2",
        "oid": 42,
        "timestamp": T0,
        "cloid": "0x" + "AB" * 16,
    }
    body = {"status": "order", "order": {"order": order, "status": "filled"}}
    assert parse_order_status(42, body) == OrderInfo(42, "xyz:XYZ100", False, 25000.5, 0.2, T0, "0x" + "ab" * 16)
    assert parse_order_status(42, {"status": "unknownOid"}) is None
    assert parse_order_status(42, {"status": "order", "order": {"order": {"coin": "BTC"}}}) is None
    assert parse_order_status(42, {"status": "order", "order": None}) is None
    assert parse_order_status(42, ["not", "a", "map"]) is None


# --- the recorder ---


def _txs(start: int, n: int, kind: str = "order") -> list[dict[str, Any]]:
    """`n` transactions a second apart from `start` (ms), newest first as the explorer lists them."""
    return [
        {"hash": f"0x{start + i * 1000:x}", "time": start + i * 1000, "user": ME, "action": {"type": kind}}
        for i in reversed(range(n))
    ]


def test_a_read_keeps_the_order_transactions_and_finds_a_gap(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    first = _txs(T0, FULL - 1) + _txs(T0 - 5000, 1, kind="usdSend")
    assert save_read(store, ME, first) == FULL
    assert len(store.explorer_txs(ME)) == FULL - 1  # the transfer is not kept
    assert store.recording_gaps(ME) == [Gap(0, T0 - 5000, None)]  # a full first read: what came before is unseen
    # the next read overlaps the last: no gap, only the new ones count
    assert save_read(store, ME, _txs(T0 + 200_000, FULL)) == 201
    assert len(store.recording_gaps(ME)) == 1
    # a full read that starts after the newest one read before: a gap from that newest one (the explorer may lag)
    newest = int(store.get_meta(f"rec_newest:{ME}") or 0)
    assert save_read(store, ME, _txs(newest + 600_000, FULL)) == FULL
    assert store.recording_gaps(ME)[-1] == Gap(newest, newest + 600_000, None)
    assert store.execute_sql("select stage from errors") == [{"stage": "recorder"}]
    assert save_read(store, ME, _txs(newest + 600_000, FULL)) == 0  # the same read again: nothing new
    assert len(store.recording_gaps(ME)) == 2
    # entries without a time are left out (none is kept as time 0), but a list that long is still full
    timeless = [{"hash": "0xno", "action": {"type": "order"}}] * 400
    assert save_read(store, ME, _txs(newest + 900_000, 5) + timeless) == 5
    assert store.recording_gaps(ME)[-1] == Gap(newest + 899_000, newest + 900_000, None)
    assert "0xno" not in {r["hash"] for r in store.explorer_txs(ME)}


def test_a_short_first_read_holds_the_address_from_its_start(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    save_read(store, ME, _txs(T0, 12))
    assert store.recording_gaps(ME) == []


def _explorer(answers: dict[str, Any], asked: list[dict[str, Any]]) -> HyperliquidInfo:
    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked.append(body)
        key = body["type"] if body["type"] != "meta" or "dex" not in body else f"meta:{body['dex']}"
        answer = answers.get(key)
        if callable(answer):
            answer = answer(body)
        if answer is None:
            return httpx.Response(500, json={"error": "down"})
        return httpx.Response(200, json=answer)

    hl = HyperliquidInfo(rate_limit_s=0.0, backoff_s=0.0, budget_per_minute=10**9)
    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    return hl


async def test_an_address_is_read_again_sooner_the_busier_it_is(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    reads = [_txs(T0, 10), _txs(T0, 10), _txs(T0, 130)]
    hl = _explorer({"userDetails": lambda _: {"txs": reads.pop(0)}}, [])
    now = T0 / 1000
    assert await read_address(hl, store, ME, now) == 10
    assert float(store.get_meta(f"rec_next_at:{ME}") or 0) == now + MAX_INTERVAL_S  # no pace yet
    assert await read_address(hl, store, ME, now + 300) == 0
    assert float(store.get_meta(f"rec_next_at:{ME}") or 0) == now + 300 + MAX_INTERVAL_S  # quiet
    assert await read_address(hl, store, ME, now + 360) == 120  # two a second
    assert float(store.get_meta(f"rec_next_at:{ME}") or 0) == now + 360 + MIN_INTERVAL_S
    await hl.close()


async def test_a_gap_is_followed_by_a_read_of_the_open_orders(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    up = {"open orders": False}
    orders = [{"oid": 1, "timestamp": T0 - 10_000, "cloid": C1}]
    asked: list[dict[str, Any]] = []
    answers = {
        "userDetails": {"txs": _txs(T0, FULL)},
        "frontendOpenOrders": lambda _: orders if up["open orders"] else None,
    }
    hl = _explorer(answers, asked)
    now = T0 / 1000 + 400
    await read_address(hl, store, ME, now)  # the open orders are not read: the gap stays uninspected
    assert store.recording_gaps(ME) == [Gap(0, T0, None)]
    assert float(store.get_meta(f"rec_next_at:{ME}") or 0) == now + MIN_INTERVAL_S
    up["open orders"] = True
    await read_address(hl, store, ME, now + 60)
    assert store.recording_gaps(ME) == [Gap(0, T0, int((now + 60) * 1000) + INSPECT_MARGIN_MS, frozenset({C1}))]
    asked.clear()
    await read_address(hl, store, ME, now + 120)
    assert [b["type"] for b in asked] == ["userDetails"]  # inspected once
    await hl.close()


async def test_the_read_of_open_orders_counts_from_when_its_answer_came(tmp_path: Path) -> None:
    """The running validator passes no time: the inspection is stamped with the clock when the answer came, never
    with the time its pass began."""
    store = Store(tmp_path / "v.sqlite")
    hl = _explorer({"userDetails": {"txs": _txs(T0, FULL)}, "frontendOpenOrders": []}, [])
    before = time.time()
    await read_address(hl, store, ME)
    inspected = store.recording_gaps(ME)[0].inspected
    assert inspected is not None and inspected >= before * 1000 + INSPECT_MARGIN_MS
    await hl.close()


async def test_a_pass_reads_the_due_addresses_and_retries_a_failed_one_soon(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    accepted, published, broken = "0x" + "e1" * 20, "0x" + "e2" * 20, "0x" + "e3" * 20
    store.put_bindings({"hk1": AcceptedBinding("hk1", accepted, 1, 1)})
    chain_reads: list[int] = []

    async def bindings() -> list[Any]:
        chain_reads.append(1)
        return [
            SimpleNamespace(binding=SimpleNamespace(address=published), valid=True),
            SimpleNamespace(binding=SimpleNamespace(address=broken), valid=True),
            SimpleNamespace(binding=SimpleNamespace(address="0x" + "e4" * 20), valid=False),  # a forged one
        ]

    def details(body: dict[str, Any]) -> Any:
        return None if body["user"] == broken else {"txs": _txs(T0, 3)}

    asked: list[dict[str, Any]] = []
    hl = _explorer({"userDetails": details}, asked)
    now = T0 / 1000
    report = await record_step(store, hl, bindings, now)
    assert report == {"addresses": 3, "read": 2, "new": 6, "failed": 1, "behind_s": 0}
    assert {b["user"] for b in asked} == {accepted, published, broken}
    assert float(store.get_meta(f"rec_next_at:{broken}") or 0) == now + MIN_INTERVAL_S
    # a minute later only the failed address is due, and the chain's bindings are not read again yet
    asked.clear()
    report = await record_step(store, hl, bindings, now + 60)
    assert report["read"] == 0 and report["failed"] == 1 and {b["user"] for b in asked} == {broken}
    assert report["behind_s"] == 60  # the two read a minute ago
    assert len(asked) == 1  # one attempt a pass
    assert chain_reads == [1]
    # an address that keeps failing waits longer each time
    assert float(store.get_meta(f"rec_next_at:{broken}") or 0) == now + 60 + 2 * MIN_INTERVAL_S
    await hl.close()


async def test_old_recordings_are_forgotten_and_their_unproven_ids_stay_tainted(tmp_path: Path) -> None:
    """Forgetting is a gap from the start: the ids that orders other than Kokoah's placements gave stay tainted (and
    those of the gaps it absorbs), so an old order that rests on cannot borrow a later Kokoah order's id."""
    store = Store(tmp_path / "v.sqlite")
    old = T0 - 50 * 86_400_000
    kept = [_order(old, "0x01", C1), _order(old + 1, "0x02", C2, builder=OTHER), _order(T0, "0x03")]
    store.put_explorer_txs(ME, kept)
    store.put_recording_gap(ME, old - 10, old - 5)
    store.inspect_recording_gaps(ME, old - 1, [C3])
    old_day, day = old // 86_400_000, T0 // 86_400_000
    for key in (f"rec_count:{ME}:{old_day}", f"rec_capped:{ME}:{old_day}", f"rec_count:{ME}:{day}"):
        store.set_meta(key, "1")
    hl = _explorer({}, [])
    await record_step(store, hl, None, T0 / 1000, builder=BUILDER)
    assert [r["hash"] for r in store.explorer_txs(ME)] == ["0x03"]
    # the daily counts of the days forgotten go with them
    assert store.get_meta(f"rec_count:{ME}:{old_day}") is None and store.get_meta(f"rec_capped:{ME}:{old_day}") is None
    assert store.get_meta(f"rec_count:{ME}:{day}") == "1"
    before = T0 - 45 * 86_400_000
    assert store.recording_gaps(ME) == [Gap(0, before, 0, frozenset({C2, C3}))]  # C1 was a Kokoah placement
    index = OrderIndex(store.explorer_txs(ME) + [_order(T0 + 5, "0x04", C2)], BUILDER, ME, store.recording_gaps(ME))
    assert _r(index, _fill(T0 + 10, C2)) is False
    await hl.close()


async def test_the_asset_indexes_name_their_coins() -> None:
    answers = {
        "meta": {"universe": [{"name": "BTC"}, {"name": "ETH"}]},
        "spotMeta": {"universe": [{"name": "PURR/USDC", "index": 0}, {"name": "@107", "index": 107}]},
        "perpDexs": [None, {"name": "xyz"}],
        "meta:xyz": {"universe": [{"name": "xyz:XYZ100"}]},
    }
    hl = _explorer(answers, [])
    coins = await hl.asset_coins()
    assert coins == {0: "BTC", 1: "ETH", 10_000: "PURR/USDC", 10_107: "@107", 110_000: "xyz:XYZ100"}
    await hl.close()


# --- proving a day's history fills ---


async def test_history_fills_are_kept_when_proven_and_refused_otherwise(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    recorded = [
        _order(T0, "0x01", C1),  # a resting order with a client order id
        _order(T0 + 1000, "0x02"),  # a resting order without one (matched at its millisecond)
        _order(T0 + 2000, "0x03", C2, builder=OTHER),  # another builder's
    ]
    looked_up = {
        "0x0a": {**_order(T0 + 3000, "0x0a"), "hash": None},  # a taker the recording missed: Kokoah's
        "0x0b": {**_order(T0 + 4000, "0x0b", builder=OTHER), "hash": None},  # ... and another builder's
    }
    asked: list[dict[str, Any]] = []
    hl = _explorer(
        {
            "userDetails": {"txs": list(reversed(recorded))},
            "orderStatus": lambda b: {
                "status": "order",
                "order": {
                    "order": {
                        "coin": "BTC",
                        "side": "B",
                        "limitPx": "100",
                        "origSz": "1",
                        "oid": b["oid"],
                        "timestamp": T0 + 1000,
                    }
                },
            },
            "meta": {"universe": [{"name": "BTC"}]},
            "spotMeta": {"universe": []},
            "perpDexs": [None],
            "txDetails": lambda b: {"tx": looked_up[b["hash"]]},
        },
        asked,
    )
    file_fill = Fill(T0, ME, "BTC", "B", 100.0, 1.0, True, 0.5, source="both")
    zero = "0x" + "0" * 64
    fills = [
        file_fill,
        _fill(T0 + 100, C1),
        _fill(T0 + 1100, oid=9),
        _fill(T0 + 2100, C2),
        _fill(T0 + 3000, h="0x0a", crossed=True),
        _fill(T0 + 4000, h="0x0b", crossed=True),
        _fill(T0 + 4500, h=zero, crossed=True),  # the exchange's own (a liquidation): never looked up
        _fill(T0 + 3000, h="0x0a", crossed=False),  # a resting order the Kokoah taker crossed: not proven by it
    ]
    lookups = Lookups()
    kept, refused, notes = await prove_history_fills(hl, store, ME, BUILDER, fills, lookups)
    assert kept == [file_fill, fills[1], fills[2], fills[4]]
    assert refused == [fills[3], fills[5], fills[6], fills[7]]
    assert notes == ["4 history fills not proven as Kokoah orders"]
    assert lookups.coin_of == {0: "BTC"}  # read once, for every address of the pass
    assert [b["oid"] for b in asked if b["type"] == "orderStatus"] == [9]
    assert [b["hash"] for b in asked if b["type"] == "txDetails"] == ["0x0a", "0x0b"]
    sources = store.execute_sql("select hash, source from explorer_txs where source = 'lookup'")
    assert sources == [{"hash": "0x0a", "source": "lookup"}]  # the proven lookup is kept with the recording
    await hl.close()


async def test_a_failed_read_of_the_addresss_transactions_raises(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    hl = _explorer({}, [])
    with pytest.raises(Exception):  # noqa: B017 - the caller waits for any failure until the deadline
        await prove_history_fills(hl, store, ME, BUILDER, [_fill(T0, C1)], Lookups())
    await hl.close()


def test_recorded_transactions_round_trip_once_each(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    txs = [_order(T0 + 10, "0xBB", C2), _order(T0, "0xaa", C1), {**_order(T0 + 20, "0xcc"), "error": "rejected"}]
    assert store.put_explorer_txs(ME.upper(), txs + [txs[0]]) == 3
    assert store.put_explorer_txs(ME, txs[:2] + [{"time": T0}]) == 0  # known hashes; one without a hash is not kept
    rows = store.explorer_txs(ME)
    assert [r["hash"] for r in rows] == ["0xaa", "0xbb", "0xcc"]  # oldest first, hashes lowercase
    assert rows[0]["user"] == ME and rows[0]["action"]["orders"][0]["c"] == C1 and rows[2]["error"] == "rejected"
    assert [r["hash"] for r in store.explorer_txs(ME, since_ms=T0 + 10)] == ["0xbb", "0xcc"]
    store.put_recording_gap(ME, 5, 9)
    store.put_recording_gap(ME, 5, 9)
    assert store.recording_gaps(ME) == [Gap(5, 9, None)]
    assert len(store.uninspected_gaps(ME)) == 1
    assert store.inspect_recording_gaps(ME, 20, [C1]) == 1
    assert store.recording_gaps(ME) == [Gap(5, 9, 20, frozenset({C1}))]
    assert store.uninspected_gaps(ME) == []


async def test_past_the_deadline_a_failed_read_costs_only_what_needed_it(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    hl = _explorer({"userDetails": {"txs": [_order(T0, "0x01", C1)]}}, [])  # orderStatus and txDetails are down
    fills = [_fill(T0 + 10, C1), _fill(T0 + 20, oid=9), _fill(T0 + 30, h="0x0c", crossed=True)]
    with pytest.raises(Exception):  # noqa: B017 - before the deadline the day is tried again
        await prove_history_fills(hl, store, ME, BUILDER, fills, Lookups())
    kept, refused, notes = await prove_history_fills(hl, store, ME, BUILDER, fills, Lookups(), strict=False)
    assert kept == [fills[0]] and refused == fills[1:]
    assert notes == [
        "2 reads failed past the deadline: what needed them is not proven",
        "2 history fills not proven as Kokoah orders",
    ]
    await hl.close()


def test_a_triggered_order_is_never_matched_at_its_triggers_millisecond() -> None:
    """Another builder's stop with C1, then a Kokoah order with C1 placed in the very block the stop triggers in:
    the triggered fill is the stop's, whatever was placed at that millisecond."""
    index = OrderIndex([_order(T0, "0x01", C1, builder=OTHER), _order(T0 + 90_000, "0x02", C1)], BUILDER, ME)
    stop = OrderInfo(8, "BTC", True, 100.0, 1.0, T0 + 90_000, C1, trigger=True)
    assert _r(index, _fill(T0 + 90_000, C1, oid=8), {8: stop}) is False
    plain = OrderInfo(8, "BTC", True, 100.0, 1.0, T0 + 90_000, C1)
    assert _r(index, _fill(T0 + 90_000, C1, oid=8), {8: plain}) is True  # a resting order placed then is that one


async def test_a_proof_stamps_the_open_orders_it_reads_with_the_clock(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    hl = _explorer({"userDetails": {"txs": _txs(T0, FULL)}, "frontendOpenOrders": []}, [])
    before = time.time()
    await prove_history_fills(hl, store, ME, BUILDER, [_fill(T0 + 10, C1)], Lookups())
    inspected = store.recording_gaps(ME)[0].inspected
    assert inspected is not None and inspected >= before * 1000 + INSPECT_MARGIN_MS
    await hl.close()


async def test_past_the_deadline_a_failed_last_read_leaves_its_time_unproven(tmp_path: Path) -> None:
    """The final read fails: what came after the newest recorded transaction was never seen, so the fills from then
    on count by their own transaction or order only; the earlier ones as usual."""
    store = Store(tmp_path / "v.sqlite")
    save_read(store, ME, [_order(T0 - 100, "0x00", C2), _order(T0, "0x01", C1)])
    hl = _explorer({}, [])
    fills = [_fill(T0 - 50, C2), _fill(T0 + 10, C1)]
    kept, refused, notes = await prove_history_fills(hl, store, ME, BUILDER, fills, Lookups(), strict=False)
    assert kept == [fills[0]] and refused == [fills[1]]
    assert notes[0].startswith("the latest transactions not read")
    await hl.close()


def test_forgetting_twice_keeps_one_gap_with_every_tainted_id(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    day = 86_400_000
    store.put_explorer_txs(ME, [_order(T0, "0x01", C1, builder=OTHER), _order(T0 + 2 * day, "0x02", C2, builder=None)])
    store.prune_recording(T0 + day, BUILDER)
    store.prune_recording(T0 + 3 * day, BUILDER)
    assert store.recording_gaps(ME) == [Gap(0, T0 + 3 * day, 0, frozenset({C1, C2}))]
    assert store.explorer_txs(ME) == []


def test_an_inspection_marks_only_the_gaps_found_before_it(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    store.put_recording_gap(ME, 5, 9)
    found = store.uninspected_gaps(ME)
    store.put_recording_gap(ME, 20, 30)  # found by another read while the open orders were being read
    assert store.inspect_recording_gaps(ME, 40, [C1], found) == 1
    assert store.recording_gaps(ME) == [Gap(5, 9, 40, frozenset({C1})), Gap(20, 30, None)]


def test_spans_merge_and_hold_their_ends() -> None:
    spans = _Spans([(10, 20), (15, 30), (40, 50), (50, 55), (70, 70)])
    assert spans.starts == [10, 40, 70] and spans.ends == [30, 55, 70]
    assert [t in spans for t in (9, 10, 30, 31, 39, 40, 55, 56, 70, 71)] == [
        False, True, True, False, False, True, True, False, True, False,
    ]  # fmt: skip
    assert 5 not in _Spans([])


def test_a_transaction_is_kept_as_what_a_proof_reads_of_it() -> None:
    raw = _order(T0, "0xAB", C1)
    raw["action"]["orders"][0]["t"] = {"trigger": {"isMarket": True, "triggerPx": "90", "tpsl": "sl"}}
    raw["extra"] = "x" * 1000
    kept = compact_tx(raw)
    assert kept == {
        "hash": "0xab",
        "time": T0,
        "user": ME,
        "action": {
            "type": "order",
            "builder": {"b": BUILDER},
            "orders": [{"a": 0, "b": True, "p": "100", "s": "1", "c": C1}],
        },
    }
    edit = compact_tx({**_modify(T0 + 1, "0x02", 7, C2), "junk": 1})
    assert edit is not None and edit["action"] == {
        "type": "modify",
        "oid": 7,
        "order": {"a": 0, "b": True, "p": "101", "s": "1", "c": C2},
    }
    batch = {
        "hash": "0x03",
        "time": T0 + 2,
        "user": ME,
        "action": {"type": "batchModify", "modifies": [_edit(C2, C3), _edit(8, None)]},
    }
    kept_batch = compact_tx(batch)
    assert kept_batch is not None and [m["oid"] for m in kept_batch["action"]["modifies"]] == [C2, 8]
    assert [origin_count(t) for t in (kept, edit, kept_batch)] == [1, 1, 2]
    # a failed one, or one that places or changes no order, is not kept
    assert compact_tx({**_order(T0, "0x04", C1), "error": "Insufficient margin"}) is None
    assert compact_tx({"hash": "0x05", "time": T0, "user": ME, "action": {"type": "cancel"}}) is None
    assert compact_tx({"hash": "0x06", "time": T0, "user": ME, "action": "order"}) is None
    # and a proof reads the same from it as from the whole transaction
    txs = [_order(T0, "0x10", C1), _modify(T0 + 5, "0x11", C1, C2), batch, _order(T0 + 20, "0x12")]
    small = [c for c in (compact_tx(t) for t in txs) if c is not None]
    orders = {9: _info(9, T0 + 20)}  # the order without a client order id, matched at its millisecond
    for f in (_fill(T0 + 3, C1), _fill(T0 + 6, C2), _fill(T0 + 9, C3), _fill(T0 + 30, oid=9)):
        assert _r(OrderIndex(small, BUILDER, ME), f, orders, COINS) == _r(
            OrderIndex(txs, BUILDER, ME), f, orders, COINS
        )
    assert _r(OrderIndex(small, BUILDER, ME), _fill(T0 + 30, oid=9), orders, COINS) is True


def test_a_read_keeps_no_failed_transaction_and_knows_its_own(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    failed = {**_order(T0, "0x01", C1), "error": "Order has invalid price"}
    save_read(store, ME, [_order(T0 + 1, "0x02", C2), failed])
    assert [r["hash"] for r in store.explorer_txs(ME)] == ["0x02"]
    assert store.known_tx_hashes(ME, ["0x02", "0X01", "0x03"]) == {"0x02"}
    assert store.known_tx_hashes(OTHER, ["0x02"]) == set()


async def test_past_the_daily_cap_the_rest_of_the_day_is_a_gap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An address that places more orders in a day than the recorder keeps makes the rest of that day a gap, whose
    open orders are read once the day is over (orders placed after that read prove themselves)."""
    monkeypatch.setattr(recorder, "MAX_ORDERS_PER_DAY", 3)
    store = Store(tmp_path / "v.sqlite")
    day_end = (T0 // 86_400_000 + 1) * 86_400_000 - 1
    save_read(store, ME, [_order(T0 + i, f"0x{i:02x}", C1) for i in reversed(range(5))])
    assert [r["hash"] for r in store.explorer_txs(ME)] == ["0x00", "0x01", "0x02"]
    assert store.recording_gaps(ME) == [Gap(T0 + 3, day_end, None)]
    assert store.execute_sql("select stage from errors") == [{"stage": "recorder"}]
    # the rest of the day is not kept, even read again later; the next day is
    save_read(store, ME, [_order(day_end + 10, "0xaa", C2), _order(T0 + 9, "0x09", C1)])
    assert [r["hash"] for r in store.explorer_txs(ME)] == ["0x00", "0x01", "0x02", "0xaa"]
    assert len(store.recording_gaps(ME)) == 1
    # one listed late, from before the gap, is not kept either: the gap starts from it
    save_read(store, ME, [_order(T0 + 2, "0x2b", C3)])
    assert "0x2b" not in {r["hash"] for r in store.explorer_txs(ME)}
    assert store.recording_gaps(ME) == [Gap(T0 + 2, day_end, None), Gap(T0 + 3, day_end, None)]
    # its open orders are read only once the day is over, by the margin (the exchange's clock may be behind)
    asked: list[dict[str, Any]] = []
    hl = _explorer({"frontendOpenOrders": [{"cloid": C1, "children": []}]}, asked)
    assert await inspect_gaps(hl, store, ME, now=(T0 + 60_000) / 1000) == 0 and asked == []
    assert await inspect_gaps(hl, store, ME, now=(day_end + 1) / 1000) == 0 and asked == []
    late = day_end + 1 + INSPECT_MARGIN_MS
    assert await inspect_gaps(hl, store, ME, now=late / 1000) == 2
    assert {g.inspected for g in store.recording_gaps(ME)} == {late + INSPECT_MARGIN_MS}
    await hl.close()


def test_every_kept_transaction_counts_toward_the_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One that places no order still takes a place under the cap (it is stored)."""
    monkeypatch.setattr(recorder, "MAX_ORDERS_PER_DAY", 3)
    store = Store(tmp_path / "v.sqlite")
    save_read(store, ME, _txs(T0, 5))  # order actions without orders
    assert len(store.explorer_txs(ME)) == 3 and len(store.recording_gaps(ME)) == 1


def test_a_failed_write_never_leaves_a_capped_day_without_its_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recorder, "MAX_ORDERS_PER_DAY", 3)
    store = Store(tmp_path / "v.sqlite")
    day_end = (T0 // 86_400_000 + 1) * 86_400_000 - 1
    txs = [_order(T0 + i, f"0x{i:02x}", C1) for i in reversed(range(5))]
    put_gap = store.put_recording_gap

    def down(*_: Any) -> None:
        raise RuntimeError("database down")

    monkeypatch.setattr(store, "put_recording_gap", down)
    with pytest.raises(RuntimeError):
        save_read(store, ME, txs)
    monkeypatch.setattr(store, "put_recording_gap", put_gap)
    save_read(store, ME, txs)  # the same read again: counted more than once, so the gap starts earlier, never later
    assert store.recording_gaps(ME) == [Gap(T0, day_end, None)]
    assert store.explorer_txs(ME) == []


def test_an_order_with_a_zero_builder_fee_is_still_a_kokoah_order() -> None:
    """During a zero-fee promotion Kokoah's orders carry the builder with f = 0: the builder address is what counts."""
    free = _order(T0, "0x01", C1)
    free["action"]["builder"]["f"] = 0
    index = OrderIndex([free, _order(T0 + 1, "0x02", builder=None)], BUILDER, ME)
    assert index.builder_hashes == {"0x01"}
    assert _r(index, _fill(T0 + 5, C1)) is True and _r(index, _fill(T0 + 6, h="0x01", crossed=True)) is True

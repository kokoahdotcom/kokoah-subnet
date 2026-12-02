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
    open_order_cloids,
    parse_order_status,
)
from kokoah_subnet.validator.hyperliquid import HyperliquidInfo
from kokoah_subnet.validator.proof import Lookups, prove_history_fills
from kokoah_subnet.validator.recorder import (
    EXPLORER_LAG_MS,
    FULL,
    MAX_INTERVAL_S,
    MIN_INTERVAL_S,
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
    gap = Gap(
        T0 + 1000, T0 + 2000, T0 + 3000, open_order_cloids([{"oid": 9, "timestamp": T0 + 1500, "cloid": C1}], T0 + 2000)
    )
    index = OrderIndex(txs, BUILDER, ME, [gap])
    late = T0 + 40 * 86_400_000
    assert _r(index, _fill(late, C1)) is False
    assert _r(index, _fill(late, C1, oid=9), {9: _info(9, T0 + 1500, C1)}) is False


def test_open_order_client_ids_include_the_attached_take_profits_and_stops() -> None:
    orders = [
        {"oid": 1, "timestamp": T0, "cloid": C1, "children": [{"oid": 2, "timestamp": T0, "cloid": C2}]},
        {"oid": 3, "timestamp": T0 + 10, "cloid": C3},  # placed after the gap's end
        {"oid": 4, "timestamp": T0},  # no id
        "junk",
    ]
    assert open_order_cloids(orders, T0 + 5) == {C1, C2}
    assert open_order_cloids({"not": "a list"}, T0) == frozenset()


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
    now = T0 / 1000
    first = _txs(T0, FULL - 1) + _txs(T0 - 5000, 1, kind="usdSend")
    assert save_read(store, ME, first, now) == FULL
    assert len(store.explorer_txs(ME)) == FULL - 1  # the transfer is not kept
    assert store.recording_gaps(ME) == [Gap(0, T0 - 5000, None)]  # a full first read: what came before is unseen
    # the next read overlaps the last: no gap, only the new ones count
    assert save_read(store, ME, _txs(T0 + 200_000, FULL), now + 400) == 201
    assert len(store.recording_gaps(ME)) == 1
    # a full read that starts after the newest one read before: a gap, from the last read (less the explorer's lag)
    newest = int(store.get_meta(f"rec_newest:{ME}") or 0)
    store.set_meta(f"rec_read_at:{ME}", repr((newest + 300_000) / 1000))
    assert save_read(store, ME, _txs(newest + 600_000, FULL), now + 900) == FULL
    assert store.recording_gaps(ME)[-1] == Gap(newest + 300_000 - EXPLORER_LAG_MS, newest + 600_000, None)
    assert store.execute_sql("select stage from errors") == [{"stage": "recorder"}]
    assert save_read(store, ME, _txs(newest + 600_000, FULL), now + 960) == 0  # the same read again: nothing new
    assert len(store.recording_gaps(ME)) == 2


def test_a_short_first_read_holds_the_address_from_its_start(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    save_read(store, ME, _txs(T0, 12), T0 / 1000)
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
    assert store.recording_gaps(ME) == [Gap(0, T0, int((now + 60) * 1000), frozenset({C1}))]
    asked.clear()
    await read_address(hl, store, ME, now + 120)
    assert [b["type"] for b in asked] == ["userDetails"]  # inspected once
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
    assert report == {"addresses": 3, "read": 2, "new": 6, "failed": 1}
    assert {b["user"] for b in asked} == {accepted, published, broken}
    assert float(store.get_meta(f"rec_next_at:{broken}") or 0) == now + MIN_INTERVAL_S
    # a minute later only the failed address is due, and the chain's bindings are not read again yet
    asked.clear()
    report = await record_step(store, hl, bindings, now + 60)
    assert report["read"] == 0 and report["failed"] == 1 and {b["user"] for b in asked} == {broken}
    assert chain_reads == [1]
    await hl.close()


async def test_old_recordings_are_forgotten_once_a_day(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    store.put_explorer_txs(ME, [_order(T0 - 50 * 86_400_000, "0x01", C1), _order(T0, "0x02", C2)])
    hl = _explorer({}, [])
    await record_step(store, hl, None, T0 / 1000)
    assert [r["hash"] for r in store.explorer_txs(ME)] == ["0x02"]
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
    kept, refused, notes = await prove_history_fills(hl, store, ME, BUILDER, fills, lookups, T0 / 1000 + 86_400)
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
        await prove_history_fills(hl, store, ME, BUILDER, [_fill(T0, C1)], Lookups(), T0 / 1000)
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
    assert store.uninspected_gaps(ME) == 1
    assert store.inspect_recording_gaps(ME, 20, lambda until: [C1] if until == 9 else []) == 1
    assert store.recording_gaps(ME) == [Gap(5, 9, 20, frozenset({C1}))]
    assert store.uninspected_gaps(ME) == 0

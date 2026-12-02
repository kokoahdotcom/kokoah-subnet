"""Spec 7.2: the recorder (every bound address's own order transactions, kept through the day) and the proof that a
history fill came from an order placed with the scored builder."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from kokoah_subnet.binding import AcceptedBinding
from kokoah_subnet.mechanism.fills import Fill
from kokoah_subnet.mechanism.proof import ASSETS, GAP_REACH_MS, OrderIndex, OrderInfo, parse_order_status
from kokoah_subnet.validator import recorder
from kokoah_subnet.validator.hyperliquid import HyperliquidInfo
from kokoah_subnet.validator.proof import Lookups, prove_history_fills
from kokoah_subnet.validator.recorder import FULL, MAX_INTERVAL_S, MIN_INTERVAL_S, read_address, record_step, save_read
from kokoah_subnet.validator.store import Store

ME, BUILDER = "0x" + "a1" * 20, "0x" + "b1" * 20
T0 = 1_796_000_000_000  # a time in the scored day (ms)
C1, C2, C3 = ("0x" + f"{i:032x}" for i in (1, 2, 3))


def _order(t: int, h: str, cloid: str | None = None, builder: str | None = BUILDER, **o: Any) -> dict[str, Any]:
    order = {"a": 0, "b": True, "p": "100", "s": "1", "r": False, "t": {"limit": {"tif": "Alo"}}, **o}
    if cloid:
        order["c"] = cloid
    action: dict[str, Any] = {"type": "order", "orders": [order], "grouping": "na"}
    if builder:
        action["builder"] = {"b": builder, "f": 10}
    return {"hash": h, "time": t, "user": ME, "action": action, "error": None}


def _modify(t: int, h: str, ref: int | str, new_cloid: str | None) -> dict[str, Any]:
    order: dict[str, Any] = {"a": 0, "b": True, "p": "101", "s": "1", "r": False, "t": {"limit": {"tif": "Alo"}}}
    if new_cloid:
        order["c"] = new_cloid
    return {"hash": h, "time": t, "user": ME, "action": {"type": "modify", "oid": ref, "order": order}, "error": None}


def _fill(
    t: int, cloid: str | None = None, h: str | None = None, crossed: bool = False, oid: int | None = None
) -> Fill:
    return Fill(
        time_ms=t,
        user=ME,
        coin="BTC",
        side="B",
        px=100.0,
        sz=1.0,
        crossed=crossed,
        builder_fee=0.0,
        source="history",
        cloid=cloid,
        hash=h,
        oid=oid,
    )


def _info(oid: int, t: int, cloid: str | None = None, sz: float = 1.0) -> OrderInfo:
    return OrderInfo(oid, "BTC", True, 100.0, sz, t, cloid)


# --- the proof (pure) ---


def test_a_taker_fill_is_proven_by_its_own_transaction() -> None:
    index = OrderIndex([_order(T0, "0xaa"), _order(T0 + 5, "0xbb", builder="0x" + "c1" * 20)], BUILDER, ME)
    assert index.resolve(_fill(T0, h="0xaa", crossed=True), {}, None) is True
    assert index.resolve(_fill(T0 + 5, h="0xbb", crossed=True), {}, None) is False  # another builder's
    assert index.resolve(_fill(T0, h="0xaa", crossed=False), {}, None) is False  # a resting fill's hash proves nothing


def test_a_client_order_id_proves_a_fill_when_every_order_that_used_it_was_kokoahs() -> None:
    placed = _order(T0, "0x01", C1)
    assert OrderIndex([placed], BUILDER, ME).resolve(_fill(T0 + 10, C1), {}, None) is True
    assert OrderIndex([placed], BUILDER, ME).resolve(_fill(T0 - 10, C1), {}, None) is False  # placed after the fill
    without = _order(T0, "0x01", C1, builder=None)
    assert OrderIndex([without], BUILDER, ME).resolve(_fill(T0 + 10, C1), {}, None) is False
    # the same id used again by an order without the builder, before the fill: the fill could be that order's
    reused = [placed, _order(T0 + 5, "0x02", C1, builder=None)]
    assert OrderIndex(reused, BUILDER, ME).resolve(_fill(T0 + 10, C1), {}, None) is False
    assert OrderIndex(reused, BUILDER, ME).resolve(_fill(T0 + 3, C1), {}, None) is True  # ... but not before it
    assert OrderIndex(reused, BUILDER, ME).resolve(_fill(T0 + 10), {}, None) is False  # no id and no order id


def test_failed_transactions_and_other_signers_place_nothing() -> None:
    failed = {**_order(T0, "0x01", C1), "error": "Insufficient margin"}
    other = {**_order(T0, "0x02", C2), "user": "0x" + "d1" * 20}
    index = OrderIndex([failed, other], BUILDER, ME)
    assert index.resolve(_fill(T0 + 10, C1), {}, None) is False
    assert index.resolve(_fill(T0 + 10, C2), {}, None) is False
    assert index.builder_hashes == set()


def test_an_edit_is_traced_to_the_order_it_changed() -> None:
    """An edit names no builder: the order it changed (by client order id or by order id) must be Kokoah's."""
    by_cloid = [_order(T0, "0x01", C1), _modify(T0 + 10, "0x02", C1, C2)]
    assert OrderIndex(by_cloid, BUILDER, ME).resolve(_fill(T0 + 20, C2), {}, None) is True
    not_ours = [_order(T0, "0x01", C1, builder=None), _modify(T0 + 10, "0x02", C1, C2)]
    assert OrderIndex(not_ours, BUILDER, ME).resolve(_fill(T0 + 20, C2), {}, None) is False
    # the edit names the order by its order id: the exchange's orderStatus gives that order's own client order id
    by_oid = OrderIndex([_order(T0, "0x01", C1), _modify(T0 + 10, "0x02", 555, C2)], BUILDER, ME)
    assert by_oid.resolve(_fill(T0 + 20, C2), {}, None) == {555}
    assert by_oid.resolve(_fill(T0 + 20, C2), {555: _info(555, T0, C1)}, None) is True
    assert by_oid.resolve(_fill(T0 + 20, C2), {555: None}, None) is False  # unknown to the exchange
    assert by_oid.resolve(_fill(T0 + 20, C2), {555: _info(555, T0, C3)}, None) is False  # an id never recorded
    # a chain of edits: C1 -> C2 -> C3
    chain = [_order(T0, "0x01", C1), _modify(T0 + 10, "0x02", C1, C2), _modify(T0 + 20, "0x03", C2, C3)]
    assert OrderIndex(chain, BUILDER, ME).resolve(_fill(T0 + 30, C3), {}, None) is True


def test_an_order_without_a_client_order_id_is_matched_at_its_own_millisecond() -> None:
    index = OrderIndex([_order(T0, "0x01"), _order(T0 + 7, "0x02", builder=None)], BUILDER, ME)
    fill = _fill(T0 + 100, oid=777)
    assert index.resolve(fill, {}, None) == {777}
    assert index.resolve(fill, {777: _info(777, T0)}, None) == {ASSETS}  # the asset map is needed
    coins = {0: "BTC"}
    assert index.resolve(fill, {777: _info(777, T0)}, coins) is True
    assert index.resolve(fill, {777: _info(777, T0, sz=2.0)}, coins) is False  # not that order's size
    assert index.resolve(fill, {777: _info(777, T0 + 7)}, coins) is False  # the order at that ms was not Kokoah's
    assert index.resolve(fill, {777: _info(777, T0)}, {0: "ETH"}) is False  # another coin
    assert index.resolve(fill, {777: None}, coins) is False


def test_after_a_recording_gap_only_a_fills_own_transaction_proves_it() -> None:
    txs = [_order(T0, "0x01", C1)]
    gapped = OrderIndex(txs, BUILDER, ME, gaps=[(T0 - 1000, T0 - 500)])
    assert gapped.resolve(_fill(T0 + 10, C1), {}, None) is False
    assert gapped.resolve(_fill(T0 + 10, C1, h="0x01", crossed=True), {}, None) is True
    old = OrderIndex(txs, BUILDER, ME, gaps=[(T0 - GAP_REACH_MS - 2000, T0 - GAP_REACH_MS - 1000)])
    assert old.resolve(_fill(T0 + 10, C1), {}, None) is True  # more than a week before
    later = OrderIndex(txs, BUILDER, ME, gaps=[(T0 + 50, T0 + 60)])
    assert later.resolve(_fill(T0 + 10, C1), {}, None) is True  # a gap after the fill does not reach back


def test_after_a_gap_a_fills_own_order_placed_outside_it_proves_it() -> None:
    txs = [_order(T0, "0x01", C1), _order(T0 + 5, "0x02"), _order(T0 + 9, "0x03", C2, builder=None)]
    txs.append(_modify(T0 + 20, "0x04", C1, C3))
    index = OrderIndex(txs, BUILDER, ME, gaps=[(T0 - 1000, T0 - 500)])
    fill = _fill(T0 + 100, C1, oid=5)
    assert index.resolve(fill, {}, None) == {5}
    assert index.resolve(fill, {5: _info(5, T0, C1)}, None) is True  # placed by the recorded Kokoah order at T0
    assert index.resolve(fill, {5: _info(5, T0 - 700, C1)}, None) is False  # placed in the gap
    assert index.resolve(fill, {5: _info(5, T0 + 1, C1)}, None) is False  # no recorded order at its millisecond
    assert index.resolve(fill, {5: None}, None) is False
    assert index.resolve(_fill(T0 + 100, C2, oid=6), {6: _info(6, T0 + 9, C2)}, None) is False  # not Kokoah's
    assert index.resolve(_fill(T0 + 100, C3, oid=7), {7: _info(7, T0 + 20, C3)}, None) is False  # an edit
    bare = _fill(T0 + 100, oid=8)  # no client order id: matched on coin, side, price and size
    assert index.resolve(bare, {8: _info(8, T0 + 5)}, None) == {ASSETS}
    assert index.resolve(bare, {8: _info(8, T0 + 5)}, {0: "BTC"}) is True
    assert index.resolve(bare, {8: _info(8, T0 + 5, sz=3.0)}, {0: "BTC"}) is False


def test_order_status_answers() -> None:
    body = {
        "status": "order",
        "order": {
            "order": {
                "coin": "xyz:XYZ100",
                "side": "A",
                "limitPx": "25000.5",
                "origSz": "0.2",
                "oid": 42,
                "timestamp": T0,
                "cloid": "0x" + "AB" * 16,
            },
            "status": "filled",
        },
    }
    assert parse_order_status(42, body) == OrderInfo(42, "xyz:XYZ100", False, 25000.5, 0.2, T0, "0x" + "ab" * 16)
    assert parse_order_status(42, {"status": "unknownOid"}) is None
    assert parse_order_status(42, {"status": "order", "order": {"order": {"coin": "BTC"}}}) is None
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
    assert store.get_meta(f"rec_start:{ME}") == str(T0 - 5000)  # a full first read: recorded from its oldest
    # the next read overlaps the last: no gap, only the new ones count
    assert save_read(store, ME, _txs(T0 + 200_000, FULL)) == 201  # those after the newest read before
    assert store.recording_gaps(ME) == []
    # a full read that starts after the newest one read before: a gap
    newest = int(store.get_meta(f"rec_newest:{ME}") or 0)
    assert save_read(store, ME, _txs(newest + 60_000, FULL)) == FULL
    assert store.recording_gaps(ME) == [(newest, newest + 60_000)]
    assert store.execute_sql("select stage from errors") == [{"stage": "recorder"}]
    assert save_read(store, ME, _txs(newest + 60_000, FULL)) == 0  # the same read again: nothing new
    assert len(store.recording_gaps(ME)) == 1


def test_a_short_first_read_holds_the_address_from_its_start(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    save_read(store, ME, _txs(T0, 12))
    assert store.get_meta(f"rec_start:{ME}") == "0"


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


async def test_a_pass_reads_the_due_addresses_and_retries_a_failed_one_soon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "v.sqlite")
    accepted, published, broken = "0x" + "e1" * 20, "0x" + "e2" * 20, "0x" + "e3" * 20
    store.put_bindings({"hk1": AcceptedBinding("hk1", accepted, 1, 1)})
    chain_reads: list[int] = []

    async def bindings(client: Any, netuid: int) -> list[Any]:
        chain_reads.append(netuid)
        return [
            SimpleNamespace(binding=SimpleNamespace(address=published), valid=True),
            SimpleNamespace(binding=SimpleNamespace(address=broken), valid=True),
            SimpleNamespace(binding=SimpleNamespace(address="0x" + "e4" * 20), valid=False),  # a forged one
        ]

    monkeypatch.setattr(recorder, "read_bindings", bindings)

    def details(body: dict[str, Any]) -> Any:
        return None if body["user"] == broken else {"txs": _txs(T0, 3)}

    asked: list[dict[str, Any]] = []
    hl = _explorer({"userDetails": details}, asked)
    now = T0 / 1000
    report = await record_step(store, hl, object(), 39, now)
    assert report == {"addresses": 3, "read": 2, "new": 6, "failed": 1}
    assert {b["user"] for b in asked} == {accepted, published, broken}
    assert float(store.get_meta(f"rec_next_at:{broken}") or 0) == now + MIN_INTERVAL_S
    # a minute later only the failed address is due, and the chain's bindings are not read again yet
    asked.clear()
    report = await record_step(store, hl, object(), 39, now + 60)
    assert report["read"] == 0 and report["failed"] == 1 and {b["user"] for b in asked} == {broken}
    assert chain_reads == [39]
    await hl.close()


# --- proving a day's history fills ---


async def test_history_fills_are_kept_when_proven_and_refused_otherwise(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    other = "0x" + "c1" * 20
    recorded = [
        _order(T0, "0x01", C1),  # a resting order with a client order id
        _order(T0 + 1000, "0x02"),  # a resting order without one (matched at its millisecond)
        _order(T0 + 2000, "0x03", C2, builder=other),  # another builder's
    ]
    looked_up = {
        "0x0a": {**_order(T0 + 3000, "0x0a"), "hash": None},  # a taker the recording missed: Kokoah's
        "0x0b": {**_order(T0 + 4000, "0x0b", builder=other), "hash": None},  # ... and another builder's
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
    fills = [
        file_fill,
        _fill(T0 + 100, C1),
        _fill(T0 + 1100, oid=9),
        _fill(T0 + 2100, C2),
        _fill(T0 + 3000, h="0x0a", crossed=True),
        _fill(T0 + 4000, h="0x0b", crossed=True),
    ]
    lookups = Lookups()
    kept, refused, notes = await prove_history_fills(hl, store, ME, BUILDER, fills, lookups, T0 / 1000 + 86_400)
    assert kept == [file_fill, fills[1], fills[2], fills[4]]
    assert refused == [fills[3], fills[5]]
    assert notes == ["2 history fills not proven as Kokoah orders"]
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
    assert store.put_explorer_txs(ME.upper(), txs) == 3
    assert store.put_explorer_txs(ME, txs[:2] + [{"time": T0}]) == 0  # known hashes; one without a hash is not kept
    rows = store.explorer_txs(ME)
    assert [r["hash"] for r in rows] == ["0xaa", "0xbb", "0xcc"]  # oldest first, hashes lowercase
    assert rows[0]["action"]["orders"][0]["c"] == C1 and rows[2]["error"] == "rejected"
    assert [r["hash"] for r in store.explorer_txs(ME, until_ms=T0 + 10)] == ["0xaa", "0xbb"]
    assert store.explorer_tx_hashes(ME, T0, T0 + 30) == ["0xaa", "0xbb"]  # a failed one is not shared
    store.put_recording_gap(ME, 5, 9)
    store.put_recording_gap(ME, 5, 9)
    assert store.recording_gaps(ME) == [(5, 9)]

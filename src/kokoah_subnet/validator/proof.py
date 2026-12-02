"""Spec 7.2: prove a day's history fills Kokoah orders from the address's recorded transactions
(mechanism/proof.py), reading from the exchange what the proof asks for: one more read of the address's latest
transactions, the `orderStatus` of the orders it names, the coin of each asset index, and the own transaction of a
taker fill the recording does not hold. Every lookup is capped per address and day, in a fixed order, so every
validator proves the same fills from the same recording."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from kokoah_subnet.mechanism.fills import Fill
from kokoah_subnet.mechanism.proof import ASSETS, OrderIndex, OrderInfo, parse_order_status

from .hyperliquid import HyperliquidInfo
from .recorder import read_address
from .store import Store

MAX_ORDER_LOOKUPS = 200  # orderStatus reads per address and day
MAX_OWN_TX_LOOKUPS = 100  # taker transactions read one by one per address and day (each a cheap order can force)
MAX_ROUNDS = 40  # evaluations per address and day (each round reads the orders the last one asked for)
REACH_MS = 30 * 86_400_000  # the recorded transactions a proof reads: those of the 30 days before the scored day
ZERO_HASH = "0x" + "0" * 64  # the hash of fills no transaction of the address made (the exchange's own)


@dataclass
class Lookups:
    """What one scoring pass has read once for every address (the coin of each asset index)."""

    coin_of: dict[int, str] | None = None


async def prove_history_fills(
    hl: HyperliquidInfo,
    store: Store,
    address: str,
    builder: str,
    fills: Sequence[Fill],
    lookups: Lookups,
    now: float | None = None,
    day_start_ms: int | None = None,
) -> tuple[list[Fill], list[Fill], list[str]]:
    """(kept, refused, notes): the fills that are not from the history alone are kept as they are; each history fill
    is kept when proven, else refused. A failed read raises (the caller waits for it until the deadline)."""
    a = address.lower()
    await read_address(hl, store, a, now)
    candidates = [f for f in fills if f.source == "history"]
    since = (day_start_ms if day_start_ms is not None else min((f.time_ms for f in candidates), default=0)) - REACH_MS
    recorded = store.explorer_txs(a, since_ms=since)
    index = OrderIndex(recorded, builder, a, store.recording_gaps(a))
    proven: set[int] = set()
    orders: dict[int, OrderInfo | None] = {}
    asked = 0
    capped = 0
    notes: list[str] = []
    open_ = list(range(len(candidates)))
    for _ in range(MAX_ROUNDS):
        evaluation = index.evaluate(orders, lookups.coin_of)
        needs: set[int] = set()
        still: list[int] = []
        for i in open_:
            r = evaluation.resolve(candidates[i])
            if r is True:
                proven.add(i)
            elif r is not False:
                needs |= r
                still.append(i)
        open_ = still
        if not needs:
            break
        if ASSETS in needs and lookups.coin_of is None:
            lookups.coin_of = await hl.asset_coins()
        for oid in sorted(n for n in needs if n != ASSETS and n not in orders):
            if asked >= MAX_ORDER_LOOKUPS:
                orders[oid] = None
                capped += 1
                continue
            orders[oid] = parse_order_status(oid, await hl.post({"type": "orderStatus", "user": a, "oid": oid}))
            asked += 1
    # a taker fill not proven by the recording: its own transaction, read one by one (a recorded one adds nothing)
    known = {str(t.get("hash", "")).lower() for t in recorded}
    takers = sorted(
        {
            f.hash.lower()
            for i, f in enumerate(candidates)
            if i not in proven and f.crossed and f.hash and f.hash.lower() not in known and f.hash.lower() != ZERO_HASH
        }
    )
    found: set[str] = set()
    for h in takers[:MAX_OWN_TX_LOOKUPS]:
        body = await hl.explorer({"type": "txDetails", "hash": h})
        tx = body.get("tx") if isinstance(body, Mapping) else None
        if isinstance(tx, Mapping) and h in OrderIndex([{**tx, "hash": h}], builder, a).builder_hashes:
            found.add(h)
            store.put_explorer_txs(a, [{**tx, "hash": h}], source="lookup")
    proven |= {i for i, f in enumerate(candidates) if f.crossed and f.hash and f.hash.lower() in found}
    if capped:
        notes.append(f"{capped} orders beyond the daily orderStatus cap")
    if len(takers) > MAX_OWN_TX_LOOKUPS:
        notes.append(f"{len(takers) - MAX_OWN_TX_LOOKUPS} taker fills beyond the daily lookup cap")
    ok = {id(f) for i, f in enumerate(candidates) if i in proven}
    kept = [f for f in fills if f.source != "history" or id(f) in ok]
    refused = [f for f in candidates if id(f) not in ok]
    if refused:
        notes.append(f"{len(refused)} history fills not proven as Kokoah orders")
    return kept, refused, notes

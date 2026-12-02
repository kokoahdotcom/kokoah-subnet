"""Spec 7.2: prove a day's history fills Kokoah orders from the address's recorded transactions
(mechanism/proof.py), reading from the exchange what the proof asks for: one more read of the address's latest
transactions, the `orderStatus` of the orders it names, the coin of each asset index, and the own transaction of a
taker fill the recording does not hold. Every lookup is capped per address and day, in a fixed order, so every
validator proves the same fills from the same recording."""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from kokoah_subnet.mechanism.fills import Fill
from kokoah_subnet.mechanism.proof import ASSETS, Gap, OrderIndex, OrderInfo, compact_tx, parse_order_status

from .hyperliquid import HyperliquidInfo
from .recorder import read_address
from .store import Store

MAX_ORDER_LOOKUPS = 200  # orderStatus reads per address and day
MAX_OWN_TX_LOOKUPS = 100  # taker transactions read one by one per address and day (each a cheap order can force)
MAX_ROUNDS = 40  # evaluations per address and day (each round reads the orders the last one asked for)
PROOFS_AT_ONCE = 1  # addresses whose recording is loaded at once (each can be large)
ZERO_HASH = "0x" + "0" * 64  # the hash of fills no transaction of the address made (the exchange's own)

log = logging.getLogger("kokoah_subnet.validator")


@dataclass
class Lookups:
    """What one scoring pass has read once for every address (the coin of each asset index)."""

    coin_of: dict[int, str] | None = None


def _round(
    index: OrderIndex,
    candidates: Sequence[Fill],
    open_: list[int],
    orders: Mapping[int, OrderInfo | None],
    coin_of: Mapping[int, str] | None,
) -> tuple[set[int], list[int], set[int]]:
    """One evaluation: (proven, still open, needed)."""
    evaluation = index.evaluate(orders, coin_of)
    proven: set[int] = set()
    still: list[int] = []
    needs: set[int] = set()
    for i in open_:
        r = evaluation.resolve(candidates[i])
        if r is True:
            proven.add(i)
        elif r is not False:
            needs |= r
            still.append(i)
    return proven, still, needs


async def prove_history_fills(
    hl: HyperliquidInfo,
    store: Store,
    address: str,
    builder: str,
    fills: Sequence[Fill],
    lookups: Lookups,
    strict: bool = True,
) -> tuple[list[Fill], list[Fill], list[str]]:
    """(kept, refused, notes): the fills that are not from the history alone are kept as they are; each history fill
    is kept when proven, else refused. While `strict` (before the deadline) a failed read raises, and the caller tries
    the day again; after it, only what needed the failed read goes unproven. The evaluations run off the event loop,
    so a large recording never holds up the validator's weights."""
    a = address.lower()
    notes: list[str] = []
    gaps = []
    try:
        await read_address(hl, store, a)  # the clock of each answer: never the scoring pass's start
    except Exception as exc:
        if strict:
            raise
        # the time since the newest transaction recorded was never read: a gap whose open orders were never read
        newest = int(store.get_meta(f"rec_newest:{a}", "0") or 0)
        gaps.append(Gap(newest, int(time.time() * 1000), None))
        notes.append(f"the latest transactions not read ({exc}): what came after the recording needs its own proof")
    candidates = [f for f in fills if f.source == "history"]
    async with _slot():  # one recording loaded at a time, off the event loop
        recorded = await asyncio.to_thread(store.explorer_txs, a)
        gaps += store.recording_gaps(a)
        index = await asyncio.to_thread(OrderIndex, recorded, builder, a, gaps)
        known = {str(t.get("hash", "")).lower() for t in recorded}
        del recorded
        return await _prove(hl, store, a, builder, fills, candidates, index, known, lookups, strict, notes)


_SLOTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _slot() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _SLOTS:
        _SLOTS[loop] = asyncio.Semaphore(PROOFS_AT_ONCE)
    return _SLOTS[loop]


async def _prove(
    hl: HyperliquidInfo,
    store: Store,
    a: str,
    builder: str,
    fills: Sequence[Fill],
    candidates: list[Fill],
    index: OrderIndex,
    known: set[str],
    lookups: Lookups,
    strict: bool,
    notes: list[str],
) -> tuple[list[Fill], list[Fill], list[str]]:
    proven: set[int] = set()
    orders: dict[int, OrderInfo | None] = {}
    asked = 0
    capped = 0
    failed = 0
    assets_failed = False
    open_ = list(range(len(candidates)))
    for _ in range(MAX_ROUNDS):
        done, open_, needs = await asyncio.to_thread(_round, index, candidates, open_, orders, lookups.coin_of)
        proven |= done
        loaded = False
        if ASSETS in needs and lookups.coin_of is None and not assets_failed:
            try:
                lookups.coin_of = await hl.asset_coins()
                loaded = True
            except Exception:
                if strict:
                    raise
                assets_failed = True
                failed += 1
        elif ASSETS in needs and lookups.coin_of is not None:
            loaded = True  # read by another address's proof since this one's last round
        needs.discard(ASSETS)
        todo = sorted(n for n in needs if n not in orders)
        if not todo and not loaded:
            break
        for oid in todo:
            if asked >= MAX_ORDER_LOOKUPS:
                orders[oid] = None
                capped += 1
                continue
            asked += 1
            try:
                orders[oid] = parse_order_status(oid, await hl.post({"type": "orderStatus", "user": a, "oid": oid}))
            except Exception:
                if strict:
                    raise
                orders[oid] = None
                failed += 1
    # a taker fill not proven by the recording: its own transaction, read one by one (a recorded one adds nothing)
    takers = sorted(
        {
            f.hash.lower()
            for i, f in enumerate(candidates)
            if i not in proven and f.crossed and f.hash and f.hash.lower() not in known and f.hash.lower() != ZERO_HASH
        }
    )
    found: set[str] = set()
    for h in takers[:MAX_OWN_TX_LOOKUPS]:
        try:
            body = await hl.explorer({"type": "txDetails", "hash": h})
        except Exception:
            if strict:
                raise
            failed += 1
            continue
        tx = body.get("tx") if isinstance(body, Mapping) else None
        if isinstance(tx, Mapping) and h in OrderIndex([{**tx, "hash": h}], builder, a).builder_hashes:
            found.add(h)
            kept_tx = compact_tx({**tx, "hash": h})
            if kept_tx is not None:
                store.put_explorer_txs(a, [kept_tx], source="lookup")
    proven |= {i for i, f in enumerate(candidates) if f.crossed and f.hash and f.hash.lower() in found}
    if capped:
        notes.append(f"{capped} orders beyond the daily orderStatus cap")
    if len(takers) > MAX_OWN_TX_LOOKUPS:
        notes.append(f"{len(takers) - MAX_OWN_TX_LOOKUPS} taker fills beyond the daily lookup cap")
    if failed:
        notes.append(f"{failed} reads failed past the deadline: what needed them is not proven")
    ok = {id(f) for i, f in enumerate(candidates) if i in proven}
    kept = [f for f in fills if f.source != "history" or id(f) in ok]
    refused = [f for f in candidates if id(f) not in ok]
    if refused:
        notes.append(f"{len(refused)} history fills not proven as Kokoah orders")
    if failed:
        log.warning("proof of %s: %d reads failed past the deadline", a, failed)
    return kept, refused, notes

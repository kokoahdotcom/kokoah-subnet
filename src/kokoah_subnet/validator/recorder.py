"""The recorder (spec 7.2): every bound address's own order transactions, read from the explorer through the day and
kept, so a day's fills can be proven Kokoah orders when it is scored (mechanism/proof.py). It runs beside the
validator's loop, never in its way.

The explorer lists an address's latest `FULL` transactions only. Each address is read again before it can have made
`TARGET_NEW` new ones at the pace of its last reads (every `MIN_INTERVAL_S` at most, `MAX_INTERVAL_S` at least), so
the reads overlap. A full list whose oldest transaction is newer than the newest one read before is a gap (from that
newest one: the explorer may lag), and so is the time before an address's first full read, and the time whose
transactions were forgotten: recorded, and the address's open orders are read at once, so that their client order
ids prove nothing on their own from the gap on (mechanism/proof.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from kokoah_subnet.mechanism.proof import compact_tx, open_order_cloids, origin_count

from .hyperliquid import HyperliquidInfo
from .store import Store

log = logging.getLogger("kokoah_subnet.validator")

FULL = 300  # transactions the explorer lists per address (its latest)
TARGET_NEW = 60  # read an address again before it may have made this many new transactions
MIN_INTERVAL_S = 60
MAX_INTERVAL_S = 300
READS_PER_PASS = 64  # per pass (a minute): the rest wait for the next pass, most overdue first
BINDINGS_EVERY_S = 600  # the chain's published bindings, read again this often (new miners are recorded from then)
BINDINGS_TIMEOUT_S = 60
INSPECT_MARGIN_MS = 60_000  # a read of open orders counts from this long after its answer (clocks differ)
KEEP_DAYS = 45  # recorded transactions older than this are forgotten (their unproven client order ids stay tainted)
MAX_ORDERS_PER_DAY = 30_000  # orders placed or changed that are kept per address and UTC day: the rest is a gap
PRUNE_EVERY_S = 86_400

Published = Callable[[], Awaitable[Sequence[Any]]]  # the chain's published bindings (`read_bindings`)


def save_read(store: Store, address: str, txs: Sequence[Mapping[str, Any]]) -> int:
    """Keep one read of an address's transactions: its order transactions not recorded yet, and a gap when the read
    is full and starts after everything read before (or is the address's first). Returns how many were new."""
    a = address.lower()
    times = [t for t in (_time(x) for x in txs) if t > 0]
    keep(store, a, txs)
    before = store.get_meta(f"rec_newest:{a}")
    full = len(txs) >= FULL and bool(times)
    if full and before is None:
        store.put_recording_gap(a, 0, min(times))  # what came before the first read was never seen
    elif full and before is not None and min(times) > int(before):
        store.put_recording_gap(a, int(before), min(times))
        store.put_error(None, None, a, "recorder", f"gap: no transaction recorded between {before} and {min(times)}")
    if times:
        store.set_meta(f"rec_newest:{a}", str(max(times + ([int(before)] if before is not None else []))))
    return sum(1 for t in times if before is None or t > int(before))


def keep(store: Store, address: str, txs: Sequence[Mapping[str, Any]]) -> int:
    """Store the order transactions of a read that are new (what a proof reads of them), oldest first, at most
    `MAX_ORDERS_PER_DAY` orders per UTC day: past that, the rest of the day is a gap (its open orders are read once
    the day is over). Returns how many were stored."""
    a = address.lower()
    fresh = [c for c in (compact_tx(t) for t in txs) if c is not None and _time(c) > 0]
    known = store.known_tx_hashes(a, [c["hash"] for c in fresh])
    stored = []
    days: dict[int, tuple[int, int | None, int | None]] = {}  # day: (count, capped from before, capped from now)
    for c in sorted((c for c in fresh if c["hash"] not in known), key=_time):
        t = _time(c)
        day = t // 86_400_000
        if day not in days:
            capped = store.get_meta(f"rec_capped:{a}:{day}")
            was = int(capped) if capped is not None else None
            days[day] = (int(store.get_meta(f"rec_count:{a}:{day}", "0") or 0), was, was)
        count, was, cap = days[day]
        if cap is not None:  # a capped day keeps nothing more (one listed late, before the gap, moves its start)
            days[day] = (count, was, min(cap, t))
            continue
        count += max(1, origin_count(c))
        if count > MAX_ORDERS_PER_DAY:
            days[day] = (count, was, t)
            continue
        days[day] = (count, was, None)
        stored.append(c)
    # the counts first, then each new gap, then its mark: a write that fails leaves more counted, or a gap found again
    for day, (count, was, cap) in sorted(days.items()):
        store.set_meta(f"rec_count:{a}:{day}", str(count))
        if cap is not None and cap != was:
            store.put_recording_gap(a, cap, (day + 1) * 86_400_000 - 1)
            store.put_error(
                None, None, a, "recorder", f"over {MAX_ORDERS_PER_DAY} orders on day {day}: a gap to its end"
            )
            store.set_meta(f"rec_capped:{a}:{day}", str(cap))
    return store.put_explorer_txs(a, stored)


async def inspect_gaps(
    hl: HyperliquidInfo, store: Store, address: str, now: float | None = None, attempts: int = 4
) -> int:
    """Read the address's open orders once for its gaps not inspected yet; returns how many were inspected. The read
    counts from when its answer came (and a margin), never from when the pass began."""
    a = address.lower()
    clock = time.time() if now is None else now
    # those found before this read, and over by the margin (clocks differ): a gap found meanwhile, or one that runs to
    # the end of the day, waits
    gaps = store.uninspected_gaps(a, ended_by_ms=int(clock * 1000) - INSPECT_MARGIN_MS)
    if not gaps:
        return 0
    orders = await hl.post({"type": "frontendOpenOrders", "user": a}, attempts=attempts)
    if not isinstance(orders, list):
        raise RuntimeError(f"no open orders list for {a}")
    stamp = (time.time() if now is None else now) * 1000 + INSPECT_MARGIN_MS
    return store.inspect_recording_gaps(a, int(stamp), open_order_cloids(orders), gaps)


async def read_address(
    hl: HyperliquidInfo, store: Store, address: str, now: float | None = None, attempts: int = 4
) -> int:
    """Read and keep an address's latest transactions now (and its open orders after a gap); returns how many
    transactions were new. A failed read of the transactions raises; a failed read of the open orders leaves the gap
    to the next read. `now` is for tests: the running validator reads the clock when each answer comes."""
    clock = now if now is not None else time.time()
    a = address.lower()
    details = await hl.explorer({"type": "userDetails", "user": a}, attempts=attempts)
    txs = details.get("txs") if isinstance(details, Mapping) else None
    if not isinstance(txs, list):
        raise RuntimeError(f"no transaction list for {a}")
    new = save_read(store, a, txs)
    last = store.get_meta(f"rec_read_at:{a}")
    elapsed = clock - float(last) if last is not None else 0.0
    rate = new / elapsed if last is not None and elapsed > 0 else 0.0
    interval = MAX_INTERVAL_S if rate <= 0 else min(MAX_INTERVAL_S, max(MIN_INTERVAL_S, TARGET_NEW / rate))
    store.set_meta(f"rec_read_at:{a}", repr(clock))
    store.set_meta(f"rec_next_at:{a}", repr(clock + interval))
    try:
        await inspect_gaps(hl, store, a, now, attempts)
    except Exception as exc:  # noqa: BLE001 - until its open orders are read, the gap keeps every proof strict
        store.set_meta(f"rec_next_at:{a}", repr(clock + MIN_INTERVAL_S))
        log.info("recorder: open orders of %s not read: %s", a, exc)
    return new


async def recorded_addresses(store: Store, published: Published | None, now: float) -> list[str]:
    """The addresses to record: every accepted binding's and every validly signed published one's (read from the chain
    every `BINDINGS_EVERY_S`, so a new miner is recorded before its first day is scored)."""
    addresses = {b.address.lower() for b in store.bindings().values()}
    cached = store.get_meta("rec_published")
    read_at = float(store.get_meta("rec_published_at", "0") or 0)
    if published is not None and (cached is None or now - read_at >= BINDINGS_EVERY_S):
        store.set_meta("rec_published_at", repr(now))  # tried at that pace, whether or not it is read
        try:
            found = await asyncio.wait_for(published(), BINDINGS_TIMEOUT_S)
            cached = json.dumps(sorted({p.binding.address.lower() for p in found if p.valid}))
            store.set_meta("rec_published", cached)
        except Exception as exc:  # noqa: BLE001 - the accepted bindings are still recorded
            log.warning("recorder: published bindings not read: %s", exc)
    addresses |= set(json.loads(cached or "[]"))
    return sorted(addresses)


async def record_step(
    store: Store,
    hl: HyperliquidInfo,
    published: Published | None,
    now: float | None = None,
    builder: str | None = None,
) -> dict[str, Any]:
    """One pass: read the addresses that are due (at most `READS_PER_PASS`, most overdue first; one attempt each, an
    address that keeps failing waiting longer each time), and forget what is older than `KEEP_DAYS` once a day."""
    clock = now if now is not None else time.time()
    addresses = await recorded_addresses(store, published, clock)
    next_at = {a: float(store.get_meta(f"rec_next_at:{a}", "0") or 0) for a in addresses}
    due = sorted((t, a) for a, t in next_at.items() if t <= clock)[:READS_PER_PASS]
    read, new, failed = 0, 0, 0
    for _, a in due:
        try:
            new += await read_address(hl, store, a, now, attempts=1)
            read += 1
            store.set_meta(f"rec_fails:{a}", "0")
        except Exception as exc:  # noqa: BLE001 - tried again later; a gap shows if the list moved on meanwhile
            failed += 1
            fails = int(store.get_meta(f"rec_fails:{a}", "0") or 0) + 1
            store.set_meta(f"rec_fails:{a}", str(fails))
            wait = min(MAX_INTERVAL_S, MIN_INTERVAL_S * 2 ** min(fails - 1, 8))
            store.set_meta(f"rec_next_at:{a}", repr(clock + wait))
            log.info("recorder: %s not read: %s", a, exc)
    if clock - float(store.get_meta("rec_pruned_at", "0") or 0) >= PRUNE_EVERY_S:
        store.set_meta("rec_pruned_at", repr(clock))
        store.prune_recording(int((clock - KEEP_DAYS * 86_400) * 1000), builder)
    # the recorder's lag: the oldest successful read of an address read before
    last = [float(v) for v in (store.get_meta(f"rec_read_at:{a}") for a in addresses) if v is not None]
    behind = round(clock - min(last)) if last else 0
    return {"addresses": len(addresses), "read": read, "new": new, "failed": failed, "behind_s": behind}


def _time(t: Any) -> int:
    try:
        return int(t.get("time", 0)) if isinstance(t, Mapping) else 0
    except (TypeError, ValueError):
        return 0

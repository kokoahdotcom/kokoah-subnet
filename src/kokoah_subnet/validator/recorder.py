"""The recorder (spec 7.2): every bound address's own order transactions, read from the explorer through the day and
kept, so a day's fills can be proven Kokoah orders when it is scored (mechanism/proof.py). It runs beside the
validator's loop, never in its way.

The explorer lists an address's latest `FULL` transactions only. Each address is read again before it can have made
`TARGET_NEW` new ones at the pace of its last reads (every `MIN_INTERVAL_S` at most, `MAX_INTERVAL_S` at least), so
the reads overlap. A full list whose oldest transaction is newer than everything read before is a gap, and so is the
time before an address's first full read: recorded, and the address's open orders are read at once, so that the
client order ids of the orders placed by then prove nothing on their own (mechanism/proof.py).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from kokoah_subnet.mechanism.proof import KINDS, open_order_cloids

from .hyperliquid import HyperliquidInfo
from .store import Store

log = logging.getLogger("kokoah_subnet.validator")

FULL = 300  # transactions the explorer lists per address (its latest)
TARGET_NEW = 60  # read an address again before it may have made this many new transactions
MIN_INTERVAL_S = 60
MAX_INTERVAL_S = 300
READS_PER_PASS = 64  # per pass (a minute): the rest wait for the next pass, most overdue first
BINDINGS_EVERY_S = 600  # the chain's published bindings, read again this often (new miners are recorded from then)
EXPLORER_LAG_MS = 120_000  # a read may miss the transactions of its last two minutes (the explorer's own lag)
KEEP_DAYS = 45  # recorded transactions older than this are forgotten (a proof reads the last 30 days)
PRUNE_EVERY_S = 86_400

Published = Callable[[], Awaitable[Sequence[Any]]]  # the chain's published bindings (`read_bindings`)


def save_read(store: Store, address: str, txs: Sequence[Mapping[str, Any]], now: float) -> int:
    """Keep one read of an address's transactions: its order transactions not recorded yet, and a gap when the read
    is full and starts after everything read before (or is the address's first). Returns how many were new."""
    a = address.lower()
    times = []
    for t in txs:
        try:
            times.append(int(t.get("time", 0)))
        except (TypeError, ValueError, AttributeError):
            continue
    store.put_explorer_txs(a, [t for t in txs if isinstance(t, Mapping) and _kind(t) in KINDS])
    before = store.get_meta(f"rec_newest:{a}")
    read_at = store.get_meta(f"rec_read_at:{a}")
    full = len(times) >= FULL
    if full and before is None:
        store.put_recording_gap(a, 0, min(times))  # what came before the first read was never seen
    elif full and before is not None and min(times) > int(before):
        # nothing was missed up to the last read (less its lag): the gap starts there, or at the newest one seen
        start = max(int(before), int(float(read_at) * 1000) - EXPLORER_LAG_MS if read_at is not None else 0)
        store.put_recording_gap(a, start, min(times))
        store.put_error(None, None, a, "recorder", f"gap: no transaction recorded between {start} and {min(times)}")
    if times:
        store.set_meta(f"rec_newest:{a}", str(max(times + ([int(before)] if before is not None else []))))
    if before is None:
        store.set_meta(f"rec_start:{a}", str(int(now * 1000)))
    return sum(1 for t in times if before is None or t > int(before))


async def inspect_gaps(hl: HyperliquidInfo, store: Store, address: str, now: float) -> int:
    """Read the address's open orders once for its gaps not inspected yet; returns how many were inspected."""
    a = address.lower()
    if not store.uninspected_gaps(a):
        return 0
    orders = await hl.post({"type": "frontendOpenOrders", "user": a})
    if not isinstance(orders, list):
        raise RuntimeError(f"no open orders list for {a}")
    return store.inspect_recording_gaps(a, int(now * 1000), lambda until: open_order_cloids(orders, until))


async def read_address(hl: HyperliquidInfo, store: Store, address: str, now: float | None = None) -> int:
    """Read and keep an address's latest transactions now (and its open orders after a gap); returns how many
    transactions were new. A failed read of the transactions raises; a failed read of the open orders leaves the gap
    to the next read."""
    clock = now if now is not None else time.time()
    a = address.lower()
    details = await hl.explorer({"type": "userDetails", "user": a})
    txs = details.get("txs") if isinstance(details, Mapping) else None
    if not isinstance(txs, list):
        raise RuntimeError(f"no transaction list for {a}")
    new = save_read(store, a, txs, clock)
    last = store.get_meta(f"rec_read_at:{a}")
    elapsed = clock - float(last) if last is not None else 0.0
    rate = new / elapsed if last is not None and elapsed > 0 else 0.0
    interval = MAX_INTERVAL_S if rate <= 0 else min(MAX_INTERVAL_S, max(MIN_INTERVAL_S, TARGET_NEW / rate))
    store.set_meta(f"rec_read_at:{a}", repr(clock))
    store.set_meta(f"rec_next_at:{a}", repr(clock + interval))
    try:
        await inspect_gaps(hl, store, a, clock)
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
            found = await published()
            cached = json.dumps(sorted({p.binding.address.lower() for p in found if p.valid}))
            store.set_meta("rec_published", cached)
        except Exception as exc:  # noqa: BLE001 - the accepted bindings are still recorded
            log.warning("recorder: published bindings not read: %s", exc)
    addresses |= set(json.loads(cached or "[]"))
    return sorted(addresses)


async def record_step(
    store: Store, hl: HyperliquidInfo, published: Published | None, now: float | None = None
) -> dict[str, Any]:
    """One pass: read the addresses that are due (at most `READS_PER_PASS`, most overdue first), and forget what is
    older than `KEEP_DAYS` once a day."""
    clock = now if now is not None else time.time()
    addresses = await recorded_addresses(store, published, clock)
    next_at = {a: float(store.get_meta(f"rec_next_at:{a}", "0") or 0) for a in addresses}
    due = sorted((t, a) for a, t in next_at.items() if t <= clock)[:READS_PER_PASS]
    read, new, failed = 0, 0, 0
    for _, a in due:
        try:
            new += await read_address(hl, store, a, clock)
            read += 1
        except Exception as exc:  # noqa: BLE001 - tried again next pass; a gap shows if the list moved on meanwhile
            failed += 1
            store.set_meta(f"rec_next_at:{a}", repr(clock + MIN_INTERVAL_S))
            log.info("recorder: %s not read: %s", a, exc)
    if clock - float(store.get_meta("rec_pruned_at", "0") or 0) >= PRUNE_EVERY_S:
        store.set_meta("rec_pruned_at", repr(clock))
        store.prune_recording(int((clock - KEEP_DAYS * 86_400) * 1000))
    return {"addresses": len(addresses), "read": read, "new": new, "failed": failed}


def _kind(t: Mapping[str, Any]) -> Any:
    action = t.get("action")
    return action.get("type") if isinstance(action, Mapping) else None

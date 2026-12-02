"""The recorder (spec 7.2): every bound address's own order transactions, read from the explorer through the day and
kept, so a day's fills can be proven Kokoah orders when it is scored (mechanism/proof.py).

The explorer lists an address's latest `FULL` transactions only. Each address is read again before it can have made
`TARGET_NEW` new ones at the pace of its last reads (every `MIN_INTERVAL_S` at most, `MAX_INTERVAL_S` at least), so
the reads overlap. A full list whose oldest transaction is newer than the newest one read before is a gap: recorded,
and in the week after it only a fill's own taker transaction proves it.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping, Sequence
from typing import Any

from kokoah_subnet.binding import read_bindings

from .hyperliquid import HyperliquidInfo
from .store import Store

log = logging.getLogger("kokoah_subnet.validator")

FULL = 300  # transactions the explorer lists per address (its latest)
KINDS = ("order", "modify", "batchModify")  # the ones that place or change orders: all a proof reads
TARGET_NEW = 60  # read an address again before it may have made this many new transactions
MIN_INTERVAL_S = 60
MAX_INTERVAL_S = 300
READS_PER_PASS = 8  # per pass of the loop (a minute): the rest wait for the next pass, most overdue first
BINDINGS_EVERY_S = 600  # the chain's published bindings, read again this often (new miners are recorded from then)


def save_read(store: Store, address: str, txs: Sequence[Mapping[str, Any]]) -> int:
    """Keep one read of an address's transactions: its order transactions not recorded yet, and a gap when the read
    is full and starts after the newest transaction read before. Returns how many transactions were new."""
    a = address.lower()
    times = [int(t.get("time", 0)) for t in txs if isinstance(t, Mapping)]
    key = f"rec_newest:{a}"
    before = store.get_meta(key)
    if before is not None and len(times) >= FULL and min(times) > int(before):
        store.put_recording_gap(a, int(before), min(times))
        store.put_error(None, None, a, "recorder", f"gap: no transaction recorded between {before} and {min(times)}")
    if times:
        store.set_meta(key, str(max(times + ([int(before)] if before is not None else []))))
    if before is None and times:
        store.set_meta(f"rec_start:{a}", str(min(times) if len(times) >= FULL else 0))
    kept = [t for t in txs if isinstance(t, Mapping) and (t.get("action") or {}).get("type") in KINDS]
    store.put_explorer_txs(a, kept)
    return sum(1 for t in times if before is None or t > int(before))


async def read_address(hl: HyperliquidInfo, store: Store, address: str, now: float | None = None) -> int:
    """Read and keep an address's latest transactions now; returns how many were new (the pace of the next read)."""
    clock = now if now is not None else time.time()
    details = await hl.explorer({"type": "userDetails", "user": address})
    txs = details.get("txs") if isinstance(details, Mapping) else None
    if not isinstance(txs, list):
        raise RuntimeError(f"no transaction list for {address}")
    a = address.lower()
    new = save_read(store, a, txs)
    last = store.get_meta(f"rec_read_at:{a}")
    elapsed = clock - float(last) if last is not None else 0.0
    rate = new / elapsed if last is not None and elapsed > 0 else 0.0
    interval = MAX_INTERVAL_S if rate <= 0 else min(MAX_INTERVAL_S, max(MIN_INTERVAL_S, TARGET_NEW / rate))
    store.set_meta(f"rec_read_at:{a}", repr(clock))
    store.set_meta(f"rec_next_at:{a}", repr(clock + interval))
    return new


async def recorded_addresses(store: Store, client: Any, netuid: int, now: float) -> list[str]:
    """The addresses to record: every accepted binding's and every validly signed published one's (read from the chain
    every `BINDINGS_EVERY_S`, so a new miner is recorded before its first day is scored)."""
    addresses = {b.address.lower() for b in store.bindings().values()}
    cached = store.get_meta("rec_published")
    read_at = float(store.get_meta("rec_published_at", "0") or 0)
    if cached is None or now - read_at >= BINDINGS_EVERY_S:
        try:
            published = await read_bindings(client, netuid)
            cached = json.dumps(sorted({p.binding.address.lower() for p in published if p.valid}))
            store.set_meta("rec_published", cached)
            store.set_meta("rec_published_at", repr(now))
        except Exception as exc:  # noqa: BLE001 - the accepted bindings are still recorded
            log.warning("recorder: published bindings not read: %s", exc)
    addresses |= set(json.loads(cached or "[]"))
    return sorted(addresses)


async def record_step(
    store: Store, hl: HyperliquidInfo, client: Any, netuid: int, now: float | None = None
) -> dict[str, Any]:
    """One pass: read the addresses that are due (at most `READS_PER_PASS`, most overdue first)."""
    clock = now if now is not None else time.time()
    addresses = await recorded_addresses(store, client, netuid, clock)
    due = sorted(
        (float(store.get_meta(f"rec_next_at:{a}", "0") or 0), a)
        for a in addresses
        if float(store.get_meta(f"rec_next_at:{a}", "0") or 0) <= clock
    )[:READS_PER_PASS]
    read, new, failed = 0, 0, 0
    for _, a in due:
        try:
            new += await read_address(hl, store, a, clock)
            read += 1
        except Exception as exc:  # noqa: BLE001 - tried again next pass; a gap shows if the list moved on meanwhile
            failed += 1
            store.set_meta(f"rec_next_at:{a}", repr(clock + MIN_INTERVAL_S))
            log.info("recorder: %s not read: %s", a, exc)
    return {"addresses": len(addresses), "read": read, "new": new, "failed": failed}

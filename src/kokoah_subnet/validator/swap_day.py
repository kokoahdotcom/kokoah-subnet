"""The swap track's part of a scored day (specification section 17): a swap day's Kokoah Swap list and the miners'
additions, then every entry checked on chain (`swap.py`).

A swap day is scored with the next day, when that day is scored: by then its list is long published and every leg is
final, so nothing here waits long. A list or additions not published (404) are noted, and the swap day is scored
without them; ones that cannot be fetched (after a few tries), and an entry that cannot be read, are recorded as
errors and the swap day is scored with what could be read. The traders' day never waits for the swap side, and no
failure here fails it (`collect.swap_side`). Who is paid comes from the subnet as it was at the swap day's last
block, read from the validator's own node, so every validator finds the same seats whenever it scores. Nothing here
runs while the track is off.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from kokoah_subnet.mechanism.params import Params
from kokoah_subnet.mechanism.swap import swap_scores, trade_score

from .builder_feed import NotPublished
from .evm import ReadError
from .swap import (
    ChainReader,
    Checker,
    Entry,
    MinerSeat,
    ReadAhead,
    Reader,
    SwapDeployment,
    check_day,
    deployment_for,
    fetch_json,
    hotkey_moves,
    parse_additions,
    parse_list,
)

log = logging.getLogger("kokoah_subnet.validator")


def day_end_s(day: str) -> float:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp() + 86_400


@dataclass
class SwapInputs:
    """What was published for the swap day: the list's entries and the additions as served (checked once the hotkeys
    are known)."""

    dep: SwapDeployment | None
    entries: list[Entry] = field(default_factory=list)
    list_sha256: str = ""
    additions_doc: Any = None
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class SwapResult:
    scores: dict[str, float]  # by miner hotkey, USD
    record: dict[str, Any]  # the swap day's section, for the published artifact
    errors: list[str]


async def fetch_swap_inputs(network: str, deployment_path: str, day: str, http: httpx.AsyncClient) -> SwapInputs:
    """The swap day's list and additions, fetched once (never waited for): what cannot be fetched is recorded."""
    try:
        dep = deployment_for(network, deployment_path or None)
    except Exception as exc:  # noqa: BLE001 - a broken deployment file pays no swaps; it never fails the day
        out = SwapInputs(None)
        out.errors.append(f"swap deployment: unreadable ({type(exc).__name__}: {exc}); no swap scores"[:500])
        return out
    out = SwapInputs(dep)
    if dep is None:
        out.notes.append(f"Kokoah Swap is not deployed on {network}: no swap scores")
        return out
    try:
        doc, out.list_sha256 = await fetch_json(http, dep.list_url.format(day=day))
        out.entries, dropped = parse_list(doc, day)
        out.notes.extend(dropped)
    except NotPublished as exc:  # nothing published (yet): a note, not a fault of this validator
        out.notes.append(f"swap list: {exc}; scored without it")
    except (httpx.HTTPError, ValueError, RecursionError) as exc:
        out.errors.append(
            f"swap list: {type(exc).__name__ if isinstance(exc, RecursionError) else exc}; scored without it"
        )
    if dep.additions_url:
        try:
            out.additions_doc, _ = await fetch_json(http, dep.additions_url.format(day=day))
        except NotPublished as exc:
            out.notes.append(f"swap additions: {exc}; scored without them")
        except (httpx.HTTPError, ValueError) as exc:  # the service answers every day, empty or not
            out.errors.append(f"swap additions: {exc}; scored without them")
    return out


DayEndSeats = Callable[[], Awaitable[Sequence[MinerSeat]]]


async def score_swap_day(
    inputs: SwapInputs,
    day: str,
    seats: Sequence[MinerSeat] | DayEndSeats,
    params: Params,
    reader: Reader | None = None,
    http: httpx.AsyncClient | None = None,
    current: Sequence[MinerSeat] = (),
    deadline: float | None = None,
    ahead: ReadAhead | None = None,
) -> SwapResult:
    """Every entry checked, the scores by hotkey, and the swap day's section. `seats`: the subnet's UIDs at the swap
    day's last block, or how to read them (from the validator's own node, read only when the day has entries).
    `current`: the UIDs now, so a miner whose hotkey was swapped since can still sign additions with its new one.
    `deadline` (`time.monotonic()`): entries left when it passes are recorded as not read. `ahead`: what earlier
    passes over the day already checked, and where this one keeps its own."""
    entries = list(inputs.entries)
    notes, errors = list(inputs.notes), list(inputs.errors)
    if inputs.dep is None:
        return SwapResult({}, {"day": day, "deployed": False, "notes": notes}, errors)
    if callable(seats):
        seats = list(await seats()) if entries or inputs.additions_doc is not None else []
    own = reader is None
    chain_reader: Reader = reader if reader is not None else ChainReader(inputs.dep, http)
    try:
        if inputs.additions_doc is not None:
            cutoff_ms = int((day_end_s(day) + params.swap_scored_after_hours * 3600) * 1000)
            try:
                registered = {s.hotkey: s.coldkey for s in seats}
                moved = hotkey_moves(seats, current)
                registered.update({new: registered[old] for old, new in moved.items()})
                same_seat = {new: old for old, new in moved.items()}
                added, dropped = parse_additions(inputs.additions_doc, day, registered, cutoff_ms, same_seat=same_seat)
                entries.extend(added)
                notes.extend(dropped)
            except Exception as exc:  # noqa: BLE001 - the additions are dropped, the list is still scored
                errors.append(f"swap additions: {type(exc).__name__}: {exc}"[:500])
        checker = Checker(inputs.dep, chain_reader, params, day)
        trades, details, read_errors = await check_day(checker, entries, seats, deadline, ahead)
    finally:
        if own and isinstance(chain_reader, ChainReader):
            await chain_reader.aclose()
    errors.extend(read_errors)
    scores = swap_scores(trades, params)
    for t, d in zip(trades, details, strict=True):
        d["score_usd"] = trade_score(t, params) if d.get("reason") is None else 0.0
    record = {
        "day": day,
        "deployed": True,
        "list_sha256": inputs.list_sha256,
        "list_entries": len(inputs.entries),
        "added_entries": len(entries) - len(inputs.entries),
        "scored_trades": sum(1 for d in details if d["score_usd"] > 0),
        "scored_usd": sum(d.get("size_usd", 0.0) for d in details if d["score_usd"] > 0),
        "scores": scores,
        "trades": details,
        "notes": notes,
        "errors": errors,
    }
    return SwapResult(scores, record, errors)


__all__ = ["ReadError", "SwapInputs", "SwapResult", "fetch_swap_inputs", "score_swap_day"]

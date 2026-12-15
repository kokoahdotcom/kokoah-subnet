"""The swap track's part of a scored day (specification section 17): Kokoah Swap's list and the miners' additions,
fetched once the day closes, then every entry checked on chain (`swap.py`).

The list is waited for until `swap_list_deadline_hours` after the day ends, like the builder file: before then a
missing list, an unreachable service or an unreadable chain leaves the day for a later attempt; after it, the day is
scored with what could be read, and each gap is recorded as an error. Who is paid comes from the subnet as it was
at the day's last block, so every validator finds the same seats whenever it scores. Nothing here runs while the
track is off.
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
    BITTENSOR,
    ChainReader,
    Checker,
    Entry,
    MinerSeat,
    Reader,
    SwapDeployment,
    bittensor_block_at,
    check_day,
    deployment_for,
    fetch_json,
    parse_additions,
    parse_list,
)

log = logging.getLogger("kokoah_subnet.validator")


def day_end_s(day: str) -> float:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp() + 86_400


@dataclass
class SwapInputs:
    """What was published for the day: the list's entries and the additions as served (checked once the hotkeys
    are known)."""

    dep: SwapDeployment | None
    past_deadline: bool
    entries: list[Entry] = field(default_factory=list)
    list_sha256: str = ""
    additions_doc: Any = None
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class SwapResult:
    scores: dict[str, float]  # by miner hotkey, USD
    record: dict[str, Any]  # the day's swap section, for the published artifact
    errors: list[str]


async def fetch_swap_inputs(
    network: str, deployment_path: str, day: str, params: Params, clock: float, http: httpx.AsyncClient
) -> SwapInputs | None:
    """None while the swap track is off for `day`. Raises NotPublished while the list (or the additions) are still
    awaited."""
    if not params.swap_on(day):
        return None
    dep = deployment_for(network, deployment_path or None)
    end = day_end_s(day)
    if clock < end + params.swap_score_after_hours * 3600:
        raise NotPublished(f"{day}'s swaps are scored {params.swap_score_after_hours:g} h after it ends")
    past = clock >= end + params.swap_list_deadline_hours * 3600
    out = SwapInputs(dep, past)
    if dep is None:
        out.notes.append(f"Kokoah Swap is not deployed on {network}: no swap scores")
        return out
    try:
        doc, out.list_sha256 = await fetch_json(http, dep.list_url.format(day=day))
        out.entries, dropped = parse_list(doc, day)
        out.notes.extend(dropped)
    except (NotPublished, httpx.HTTPError, ValueError) as exc:
        if not past:
            raise NotPublished(f"no swap list for {day} yet: {exc}") from exc
        out.errors.append(f"swap list: {exc}; scored without it")
    if dep.additions_url:
        try:
            out.additions_doc, _ = await fetch_json(http, dep.additions_url.format(day=day))
        except (NotPublished, httpx.HTTPError, ValueError) as exc:  # the service answers every day, empty or not
            if not past:
                raise NotPublished(f"swap additions for {day} unavailable: {exc}") from exc
            out.errors.append(f"swap additions: {exc}; scored without them")
    return out


SeatsAt = Callable[[int], Awaitable[Sequence[MinerSeat]]]


async def day_end_block(reader: Reader, day: str) -> int:
    """The day's last Bittensor block (the last stamped before midnight UTC), found from the final head."""
    head = await reader.block(BITTENSOR, "finalized")
    number, ts = int(str(head["number"]), 16), int(str(head["timestamp"]), 16)
    return await bittensor_block_at(reader, int(day_end_s(day)) - 1, number, ts)


async def score_swap_day(
    inputs: SwapInputs,
    day: str,
    seats: Sequence[MinerSeat] | SeatsAt,
    params: Params,
    reader: Reader | None = None,
    http: httpx.AsyncClient | None = None,
) -> SwapResult:
    """Every entry checked, the scores by hotkey, and the day's swap section. `seats`: the subnet's UIDs, or how to
    read them at a block (then read at the day's last block). Raises ReadError (before the deadline) when a chain
    could not be read."""
    entries = list(inputs.entries)
    notes, errors = list(inputs.notes), list(inputs.errors)
    if inputs.dep is None:
        return SwapResult({}, {"deployed": False, "notes": notes}, errors)
    own = reader is None
    chain_reader: Reader = reader if reader is not None else ChainReader(inputs.dep, http)
    try:
        if callable(seats):
            seats = list(await seats(await day_end_block(chain_reader, day)))
        if inputs.additions_doc is not None:
            cutoff_ms = int((day_end_s(day) + params.swap_score_after_hours * 3600) * 1000)
            try:
                registered = {s.hotkey: s.coldkey for s in seats}
                added, dropped = parse_additions(inputs.additions_doc, day, registered, cutoff_ms)
                entries.extend(added)
                notes.extend(dropped)
            except ValueError as exc:
                errors.append(f"swap additions: {exc}")
        trades, details, read_errors = await check_day(
            Checker(inputs.dep, chain_reader, params, day), entries, seats, inputs.past_deadline
        )
    finally:
        if own and isinstance(chain_reader, ChainReader):
            await chain_reader.aclose()
    errors.extend(read_errors)
    scores = swap_scores(trades, params)
    for t, d in zip(trades, details, strict=True):
        d["score_usd"] = trade_score(t, params) if d.get("reason") is None else 0.0
    record = {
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

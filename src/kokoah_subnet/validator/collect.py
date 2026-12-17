"""Collect one day's inputs from the public sources, score it, and record everything (whitepaper appendix B).

Everything fetched is written to the store first, so a day can be re-scored from the store and so the per-address
series (equity, positions, activity) accumulate for the windows the mechanism needs. The record is deliberately
complete: every fill with why it was or was not counted, every per-miner figure with the parts behind it, every
chain sample, every commitment seen, every refused binding and every error.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from kokoah_subnet.agent.images import APPROVED_HARNESS_IMAGES
from kokoah_subnet.binding import read_bindings, read_file_commitment, resolve_bindings
from kokoah_subnet.chain import NETWORKS
from kokoah_subnet.mechanism import (
    SPEC_VERSION,
    Fill,
    Params,
    by_user,
    counts,
    is_perp,
    parse_builder_csv,
    round_trips,
)
from kokoah_subnet.mechanism.day import DayInputs, DayResult, MinerInputs, score_day
from kokoah_subnet.mechanism.eligibility import (
    DayChange,
    EquityAverage,
    daily_average_equity,
    day_change,
    fresh_identity,
)
from kokoah_subnet.mechanism.exclusions import bound_counterparty_notional, linked
from kokoah_subnet.mechanism.fills import (
    BUILDER_CSV_HEADER,
    assign_counterparties,
    builder_orders,
    confirm_builder,
    merge_sources,
)

from .agents import check_agents, fetch_unlinks
from .builder_feed import BASE_URL, NotPublished, decompress, download, file_url, sha256
from .chain import day_sample_blocks, mean_price_tao, price_samples, snapshot, stake_samples
from .clusters import OWNER_LINKS, clusters, coldkey_edges, penalty_reach, transfer_links
from .hyperliquid import (
    FILLS_KEPT,
    MAINNET_INFO,
    HyperliquidInfo,
    daily_equity_from_portfolio,
    day_bounds_ms,
    day_volume_usd,
    end_of_day_positions,
    ledger_amount,
    linked_reads,
    mark_by_minute,
    mean_close,
    minutes_lost,
    off_market_transfer,
    portfolio_empty_until,
    portfolio_held_nothing,
    portfolio_live_holds,
    portfolio_made_up,
    portfolio_origin,
    portfolio_pnl_points,
    portfolio_points,
    sub_accounts,
    transfer_partners,
)
from .proof import Lookups, prove_history_fills
from .run import result_json
from .store import Store, profit_key
from .swap import GENESIS, MinerSeat, ReadAhead, block_at, hotkey_moves
from .swap_day import SwapInputs, SwapResult, day_end_s, fetch_swap_inputs, score_swap_day

log = logging.getLogger("kokoah_subnet.validator")
BLOCK_SECONDS = 12


@dataclass(frozen=True)
class ValidatorConfig:
    network: str
    netuid: int
    builder: str  # the builder address whose daily file is scored
    data_dir: Path
    burn_hotkey: str = ""  # registered hotkey (own coldkey) that takes a day on which no miner has any weight
    wallet_name: str = "validator"
    wallet_hotkey: str = "default"
    wallet_path: str | None = None
    start_day: str = "2026-10-20"  # the first day scored (the CLI: given, else remembered, else yesterday)
    hl_info_url: str = MAINNET_INFO
    hl_budget: int = 1000  # Hyperliquid request weight a minute (the exchange allows 1,200 per IP address)
    builder_base_url: str = BASE_URL
    tao_coin: str = "TAO"  # the perp whose mark price gives TAO/USD
    tao_usd_fallback: float = 0.0  # used when the perp is not listed; 0 means refuse to score
    poll_s: int = 60
    weights_every_blocks: int = 360  # one tempo
    retry_missing_s: int = 3600
    fills_cache: Path | None = None  # where downloaded builder files are kept, per builder (default: data_dir/fills)
    db_url: str = ""  # the record; empty = SQLite file in data_dir
    agent_images: tuple[str, ...] = APPROVED_HARNESS_IMAGES  # approved sealed-machine harness images
    # failed reads are waited for until the file deadline, and never less than this long after this validator's first
    # attempt at the day, so a validator that comes back after an outage still retries before it scores without them
    retry_grace_hours: float = 3.0
    agent_service: str = ""  # the owner's agent service (its released list); empty: no account counts as an agent
    swap_deployment: str = ""  # a Kokoah Swap deployment file to use instead of the repo's (testnets; section 17)
    watch: bool = False  # score and record every day, never submit weights
    extra: dict[str, str] = field(default_factory=dict)

    def store_target(self) -> str | Path:
        return self.db_url or (self.data_dir / "validator.sqlite")


def day_index(cfg: ValidatorConfig, day: str, params: Params | None = None) -> int:
    """Days since day zero. Day zero is the mechanism's (`Params.day_zero`), the same for every validator; a
    validator's `start_day` only says which days it scores."""
    zero = params.day_zero if params is not None else cfg.start_day
    d0 = datetime.strptime(zero, "%Y-%m-%d").replace(tzinfo=UTC)
    d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
    return (d - d0).days


def day_strings(end_day: str, count: int) -> list[str]:
    end = datetime.strptime(end_day, "%Y-%m-%d").replace(tzinfo=UTC)
    return [(end - timedelta(days=count - 1 - i)).strftime("%Y-%m-%d") for i in range(count)]


def block_time(now_block: int, block: int, now: datetime | None = None) -> datetime:
    """Estimated time of a past block at 12 s a block."""
    base = now or datetime.now(tz=UTC)
    return base - timedelta(seconds=(now_block - block) * BLOCK_SECONDS)


async def block_day(client: Any, store: Store, block: int) -> str:
    """The UTC day of a block from the chain's own timestamp (the block's `Timestamp.set`), the same for every
    validator; kept once read, since a block's time never changes."""
    key = f"block_day:{block}"
    known = store.get_meta(key)
    if known:
        return known
    info = await client.block_info(block)
    stamp = getattr(info, "timestamp", None)
    if not isinstance(stamp, datetime):
        raise RuntimeError(f"no timestamp for block {block}")
    found = stamp.astimezone(UTC).strftime("%Y-%m-%d")
    store.set_meta(key, found)
    return found


async def day_end_block(client: Any, store: Store, day: str, head: int) -> int:
    """The day's last block (the last stamped before midnight UTC) from the validator's own node and the blocks' own
    timestamps, the same for every validator; kept once found."""
    key = f"day_end_block:{day}"
    known = store.get_meta(key)
    if known:
        return int(known)

    async def stamp(block: int) -> int:
        info = await client.block_info(block)
        at = getattr(info, "timestamp", None)
        if not isinstance(at, datetime):
            raise RuntimeError(f"no timestamp for block {block}")
        return int(at.timestamp())

    found = await block_at(stamp, int(day_end_s(day)) - 1, head, await stamp(head))
    store.set_meta(key, str(found))
    return found


DAY_CANDLES = ":1h-mean"  # the mark's source when it is the day's own candles
SWAP_BUDGET_S = 3600.0  # the swap side's time for its entries: those left are recorded as not read
SWAP_LIMIT_S = 2 * SWAP_BUDGET_S  # past this the swap side is stopped and pays nothing that day (never expected)
PRICE_ATTEMPTS = 3  # tries at the swap day's price samples: a blip of the validator's node costs no swap pool
PRICE_PAUSE_S = 10.0


class SwapNodeError(RuntimeError):
    """The validator's own node failed a read of the swap side: the day waits, as for the traders' reads."""


async def swap_network(cfg: ValidatorConfig, client: Any) -> tuple[str, str]:
    """The network whose Kokoah Swap deployment applies, and why none could be chosen: the configured network when
    it is named (or a deployment file is given), else the one whose genesis block the validator's node serves."""
    if cfg.swap_deployment or cfg.network in NETWORKS:
        return cfg.network, ""
    read = getattr(client, "_block_hash", None)  # the SDK has no public genesis read
    if not callable(read):
        return "", f"swap deployment: cannot tell the network of {cfg.network} (no block hash read)"
    try:
        genesis = str(await read(0)).lower()
    except Exception as exc:  # the validator's own node: the day waits, as for its other reads
        raise SwapNodeError(f"the genesis block of {cfg.network}: {type(exc).__name__}: {exc}") from exc
    if genesis not in GENESIS:
        return "", f"swap deployment: {cfg.network} serves no known network (genesis {genesis[:18]}…)"
    return GENESIS[genesis], ""


async def tao_usd_mark(
    hl: HyperliquidInfo, coin: str, fallback: float, start_ms: int | None = None, end_ms: int | None = None
) -> tuple[float, str, float]:
    """The day's mean TAO/USD from hourly candles of the exchange's TAO perpetual (one instant could be moved; a
    day's mean cannot be moved cheaply); the current mark, then the configured value, as fallbacks. Also the day's
    highest hourly close (the swap pool's safe side, section 17); the mark itself when there are no candles."""
    if start_ms is not None and end_ms is not None:
        try:
            candles = await hl.candles(coin, "1h", start_ms, end_ms)
            high = max(float(c["c"]) for c in candles if "c" in c) if candles else 0.0
            return mean_close(candles), f"hyperliquid:{coin}{DAY_CANDLES}", high
        except Exception as exc:  # noqa: BLE001 - fall through to the spot mark
            log.warning("no TAO candles for the day: %s", exc)
    marks = await hl.mark_prices()
    if coin in marks and marks[coin] > 0:
        return marks[coin], f"hyperliquid:{coin}:mark", marks[coin]
    if fallback > 0:
        return fallback, "fallback", fallback
    raise RuntimeError(f"no TAO/USD mark: {coin} is not listed and no fallback is configured")


def _readable(data: bytes) -> bool:
    """Whether bytes are a whole builder file: they decompress and start with the published header."""
    try:
        first = decompress(data).split("\n", 1)[0]
    except Exception:  # noqa: BLE001 - a truncated or corrupt frame
        return False
    return ",".join(h.strip() for h in first.split(",")) == BUILDER_CSV_HEADER


def retry_deadline(
    store: Store, day: str, clock: float, end_ms: int, params: Params, grace_hours: float, away_s: float = 7200
) -> float:
    """When this validator stops waiting for failed reads of `day`: the file deadline, and never sooner than
    `grace_hours` after its first attempt at the day. A day that was already over when the day before it was first
    attempted (a backlog after an outage) takes that day's first attempt, so a backlog has one grace window, not one
    per day; and a validator that was away from a day for longer than `away_s` (twice its retry pace) starts the day's
    window again when it comes back, once per day at most, so the window always ends."""
    key, last_key, again_key = f"first_attempt:{day}", f"last_attempt:{day}", f"window_restarted:{day}"
    stored, last = store.get_meta(key), store.get_meta(last_key)
    if stored is None:
        first = clock
        before = store.get_meta(f"first_attempt:{store.day_before(day)}")
        if before is not None and float(before) * 1000 >= end_ms:
            first = min(first, float(before))
        store.set_meta(key, repr(first))
    else:
        first = float(stored)
        if last is not None and clock - float(last) > away_s and store.get_meta(again_key) is None:
            first = clock
            store.set_meta(key, repr(first))
            store.set_meta(again_key, "1")
    store.set_meta(last_key, repr(clock))
    return max(end_ms / 1000 + params.file_deadline_hours * 3600, first + grace_hours * 3600)


async def fetch_builder_file(cfg: ValidatorConfig, day: str) -> tuple[bytes, bool]:
    """The day's builder file, from the local cache or downloaded (and cached); the flag says it was downloaded.
    The cache is kept per builder and written whole (a temporary file renamed into place); a cached file that does
    not read as a builder file is downloaded again."""
    cache = (cfg.fills_cache or (cfg.data_dir / "fills")) / cfg.builder.lower()
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / f"{day.replace('-', '')}.csv.lz4"
    if path.exists():
        data = path.read_bytes()
        if _readable(data):
            return data, False
        log.warning("cached builder file %s is unreadable: downloading it again", path)
        path.unlink(missing_ok=True)  # another validator sharing the cache may have replaced it already
    data = await download(cfg.builder, day, cfg.builder_base_url)
    fd, partial = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=cache)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(partial, 0o644)  # readable by every validator sharing the cache, as a plain write would be
        os.replace(partial, path)
    except BaseException:
        Path(partial).unlink(missing_ok=True)
        raise
    return data, True


def _fill_row(f: Fill, hotkey: str | None, excluded: str | None) -> dict[str, Any]:
    return {
        "address": f.user,
        "hotkey": hotkey,
        "time_ms": f.time_ms,
        "coin": f.coin,
        "side": f.side,
        "px": f.px,
        "sz": f.sz,
        "notional": f.notional,
        "crossed": f.crossed,
        "builder_fee": f.builder_fee,
        "total_fee": f.total_fee,
        "counterparty": f.counterparty or None,
        "closed_pnl": f.closed_pnl,
        "twap_id": f.twap_id,
        "mark_px": f.mark_px,
        "excluded": excluded,
        "source": f.source,
        "tid": f.tid,
        "cloid": f.cloid,
    }


# per address and day: taker fills beyond it are not confirmed one by one. A constant, so every validator confirms
# the same fills whenever it scores; it bounds what one address can cost a validator in lookups
MAX_TX_LOOKUPS = 100


async def confirmed_builder_orders(
    hl: HyperliquidInfo, user: str, builder: str, taker_hashes: set[str], limit: int | None = None
) -> tuple[set[str], set[str], int]:
    """The client order ids and transaction hashes of `user`'s orders that carried `builder`: from the address's
    own transactions, and for taker fills not found there, from the transaction that placed and filled them, at most
    `limit` (default MAX_TX_LOOKUPS) of those a day. Also returns how many were left unlooked-up."""
    details = await hl.explorer({"type": "userDetails", "user": user})
    cloids, hashes = builder_orders(details.get("txs", []) if isinstance(details, dict) else [], builder)
    pending = sorted(taker_hashes - hashes)
    cap = MAX_TX_LOOKUPS if limit is None else limit
    for h in pending[:cap]:
        tx = (await hl.explorer({"type": "txDetails", "hash": h})).get("tx") or {}
        if str(tx.get("user", "")).lower() == user.lower():
            more_cloids, more_hashes = builder_orders([tx], builder)
            cloids |= more_cloids
            hashes |= more_hashes
    return cloids, hashes, max(0, len(pending) - cap)


async def builder_rewards(hl: HyperliquidInfo, builder: str) -> dict[str, float]:
    """What the exchange says the builder has earned (`referral`: builderRewards, claimed, unclaimed), USD."""
    r = await hl.post({"type": "referral", "user": builder})
    return {k: float(r.get(k) or 0.0) for k in ("builderRewards", "claimedRewards", "unclaimedRewards")}


async def bound_builder_activity(
    hl: HyperliquidInfo, addresses: list[str], start_ms: int, end_ms: int, now_ms: int
) -> str | None:
    """Why the day may hold builder fills of a bound address, or None when none shows any: every bound address's own
    history from the day's start until now was read in full (fewer fills than the exchange keeps, no millisecond left
    unread) and shows no fill of the day that paid a builder fee, whichever builder's. The history cannot name the
    builder, nor show a fill that paid no builder fee at all (a zero-fee promotion): those are in the file alone,
    which is why this is asked only once the file is overdue (`file_quiet_hours`)."""
    for address in addresses:
        gaps: list[int] = []
        try:
            fills = await hl.fills_by_time(address, start_ms, now_ms, gaps)
        except Exception as exc:  # noqa: BLE001 - unknown is not quiet: the day waits for the file
            return f"the fill history of {address} is unavailable ({str(exc)[:120]})"
        if gaps or len(fills) >= FILLS_KEPT:
            return f"the fill history of {address} may not hold the whole day"
        if any(f.time_ms < end_ms and f.builder_fee > 0 for f in fills):
            return f"{address} paid builder fees that day"
    return None


def around(points: list[tuple[int, float]], start_ms: int, end_ms: int) -> list[tuple[int, float]]:
    """The points inside [start_ms, end_ms] and the one on each side of it: all a day's return reads."""
    inside = [i for i, (t, _) in enumerate(points) if start_ms <= t <= end_ms]
    lo = (inside[0] if inside else next((i for i, (t, _) in enumerate(points) if t > end_ms), len(points))) - 1
    hi = (inside[-1] if inside else lo) + 1
    return points[max(0, lo) : hi + 1]


async def swap_side(
    cfg: ValidatorConfig,
    swap_day: str,
    store: Store,
    hl: HyperliquidInfo,
    client: Any,
    snap: Any,
    now: datetime,
    params: Params,
    swap_http: Any = None,
    swap_reader: Any = None,
    ahead: ReadAhead | None = None,
) -> tuple[SwapResult, float]:
    """The swap day's scores (section 17), by the hotkeys the weights go to, and the price their earnings convert at.
    Failures are recorded in the result; the validator's own node's raise SwapNodeError (`collect_and_score` stops
    every other one)."""
    deadline = time.monotonic() + SWAP_BUDGET_S
    result, day_end_seats, current = await swap_checks(
        cfg, swap_day, store, client, snap, params, deadline, swap_http, swap_reader, ahead
    )
    # a hotkey swapped since the swap day ended (the same UID, coldkey and registration under a new hotkey) keeps that
    # day's swap pay: it is paid to the hotkey the weights go to
    moves = {old: new for old, new in hotkey_moves(day_end_seats, current).items() if old in result.scores}
    earned = {old: result.scores.pop(old) for old in moves}  # decided from the day's scores, never chained
    for from_hk, to_hk in moves.items():
        result.scores[to_hk] = result.scores.get(to_hk, 0.0) + earned[from_hk]
        result.record.setdefault("notes", []).append(
            f"the day's swap pay of {from_hk} goes to its new hotkey {to_hk} (hotkey swap)"
        )
    if not any(v > 0 for v in result.scores.values()):
        return result, 0.0  # nothing to pay: no prices read
    price, blocks, why = await swap_day_price(cfg, swap_day, hl, client, snap, now, params)
    result.record["price_blocks"] = blocks
    if price <= 0:
        result.errors.append(f"{why}: the swap pool pays nothing for {swap_day}")
    return result, price


async def swap_checks(
    cfg: ValidatorConfig,
    swap_day: str,
    store: Store,
    client: Any,
    snap: Any,
    params: Params,
    deadline: float,
    swap_http: Any = None,
    swap_reader: Any = None,
    ahead: ReadAhead | None = None,
) -> tuple[SwapResult, list[MinerSeat], list[MinerSeat]]:
    """The swap day's list and additions, every entry checked on chain until `deadline`; the seats at the day's last
    block (empty when nothing needed them) and now. Run at the day's scoring, and before it to read ahead (`ahead`)."""
    network, why = await swap_network(cfg, client)
    if not network:
        swap_in = SwapInputs(None, errors=[why])
    elif swap_http is not None:
        swap_in = await fetch_swap_inputs(network, cfg.swap_deployment, swap_day, swap_http)
    else:
        async with httpx.AsyncClient(timeout=30) as swap_client:
            swap_in = await fetch_swap_inputs(network, cfg.swap_deployment, swap_day, swap_client)
    current = [MinerSeat(n.uid, n.hotkey, n.coldkey, n.block_at_registration or 0) for n in snap.neurons]
    day_end_seats: list[MinerSeat] = []

    async def seats_at_day_end() -> list[MinerSeat]:
        try:
            at = await snapshot(client, cfg.netuid, await day_end_block(client, store, swap_day, snap.block))
        except Exception as exc:
            raise SwapNodeError(f"the subnet at the end of {swap_day}: {type(exc).__name__}: {exc}") from exc
        day_end_seats[:] = [MinerSeat(n.uid, n.hotkey, n.coldkey, n.block_at_registration or 0) for n in at.neurons]
        return day_end_seats

    result = await score_swap_day(
        swap_in, swap_day, seats_at_day_end, params, swap_reader, swap_http, current, deadline, ahead
    )
    return result, day_end_seats, current


async def swap_day_price(
    cfg: ValidatorConfig, swap_day: str, hl: HyperliquidInfo, client: Any, snap: Any, now: datetime, params: Params
) -> tuple[float, list[int], str]:
    """The swap day's highest sampled alpha price (its blocks chosen as for `p_d`, from the head now) times its highest
    hourly TAO/USD close (section 17); 0 and why when either is missing."""
    start_ms, end_ms = day_bounds_ms(swap_day)
    blocks = day_sample_blocks(snap.block, now.timestamp(), start_ms / 1000, snap.tempo, params.price_samples)
    for attempt in range(PRICE_ATTEMPTS):
        if attempt:
            await asyncio.sleep(PRICE_PAUSE_S)
        try:
            samples = await price_samples(client, cfg.netuid, blocks)
            break
        except Exception as exc:  # noqa: BLE001 - up to 49 h back, older than the traders' reads: a node that keeps
            # less state pays no swap pool that day (recorded) rather than holding the traders' day for good
            why = f"no price samples of {swap_day} ({type(exc).__name__}: {exc})"[:300]
    else:
        return 0.0, blocks, why
    if not samples:
        return 0.0, blocks, f"no price samples of {swap_day}"
    try:
        candles = await hl.candles(cfg.tao_coin, "1h", start_ms, end_ms)
        closes = [float(c["c"]) for c in candles if "c" in c and start_ms <= int(c.get("t", start_ms)) < end_ms]
        high = max(closes, default=0.0)
    except Exception as exc:  # noqa: BLE001 - recorded: the swap pool then pays nothing
        return 0.0, blocks, f"no TAO candles of {swap_day} ({exc})"
    if high <= 0:
        return 0.0, blocks, f"no TAO candles of {swap_day}"
    return max(p for _, p in samples) * high, blocks, ""


async def collect_and_score(
    cfg: ValidatorConfig,
    day: str,
    store: Store,
    hl: HyperliquidInfo,
    client: Any,
    params: Params,
    now_ts: float | None = None,
    agent_status: dict[str, bool] | None = None,
    agent_keys: Any = None,
    agent_http: Any = None,
    swap_http: Any = None,
    swap_reader: Any = None,
    swaps_ahead: Mapping[str, ReadAhead] | None = None,
) -> DayResult:
    """Fetch everything for `day` (a completed UTC day), store it, score it, store the result. `swaps_ahead`: the
    swap checks already made before the scoring hour, by swap day."""
    start_ms, end_ms = day_bounds_ms(day)
    spot = params.spot_counts(day)  # whether the day's spot fills count for the volume pool (spec 6.9)
    # from spec 7.2: scored from the histories and the recorded orders alone, the builder file never waited for
    proof_day = params.recorded_proof(day)
    clock = now_ts if now_ts is not None else datetime.now(tz=UTC).timestamp()
    if proof_day and clock * 1000 < end_ms + params.score_after_hours * 3_600_000:
        raise NotPublished(f"{day} is scored {params.score_after_hours:g} h after it ends")
    # the swap track (section 17): the day before's swaps are paid with this day, read after the traders' part and never
    # waited for; never before that swap day's additions close (on mainnet days the hour above already ensures it)
    swap_day = params.swap_day(day)
    if swap_day is not None and clock < day_end_s(swap_day) + params.swap_scored_after_hours * 3600:
        raise NotPublished(f"{swap_day}'s swaps are scored {params.swap_scored_after_hours:g} h after it ends")
    away_s = 2 * max(cfg.retry_missing_s, cfg.poll_s)
    past_deadline = clock >= retry_deadline(store, day, clock, end_ms, params, cfg.retry_grace_hours, away_s)
    lookups = Lookups()
    try:
        if proof_day:
            data, downloaded, file_missing = b"", False, False
        else:
            data, downloaded = await fetch_builder_file(cfg, day)
            file_missing = False
    except NotPublished:
        # the exchange writes a day's file usually two to three hours after the day ends (at times six or seven), and
        # none when its part of the day had no fills: until `file_quiet_hours` the file is simply waited for; after it,
        # once the bindings are known, a day on which no bound address's own history shows a builder fee is scored at
        # once, and any other waits for the file until the deadline and is then scored from the bound addresses' own
        # histories
        if clock * 1000 < end_ms + params.file_quiet_hours * 3_600_000:
            raise
        data, downloaded = b"", False
        file_missing = True
    fills = parse_builder_csv(decompress(data)) if data else []
    digest = sha256(data) if data else ""

    snap = await snapshot(client, cfg.netuid)
    now = datetime.now(tz=UTC)
    uid_of = snap.uid_of()
    # the whole pool goes to miners; only a day with no weight at all goes to the burn hotkey, or to the owner
    # hotkey when no burn hotkey is registered
    fallback_hotkey = cfg.burn_hotkey if cfg.burn_hotkey and cfg.burn_hotkey in uid_of else snap.owner_hotkey
    if fallback_hotkey != cfg.burn_hotkey:
        log.warning("no burn hotkey registered: a day with no miner weight goes to the owner hotkey")
    previous = {n["uid"]: n for n in store.latest_neurons(before_day=day)}
    store.put_neurons(day, snap.block, [n.as_row() for n in snap.neurons])
    committed = await read_file_commitment(client, cfg.netuid, snap.owner_hotkey)
    unmatched = committed is None or committed[0] != day or proof_day  # from spec 7.2 no file is read
    hash_matches: bool | None = None if unmatched or committed is None else committed[1] == digest
    if hash_matches is False:
        log.warning("builder file hash for %s differs from the operator's commitment", day)

    # bindings: every commitment seen, what was accepted, what was refused and why
    published = await read_bindings(client, cfg.netuid)
    all_commitments = await client.subnets.commitments(cfg.netuid)
    binding_by_hotkey = {p.hotkey: p for p in published}
    store.put_commitments(
        day,
        [
            {
                "hotkey": hk,
                "block": int(getattr(c, "block", 0) or 0),
                "data": str(getattr(c, "data", ""))[:4000],
                "is_binding": hk in binding_by_hotkey,
                "valid": binding_by_hotkey[hk].valid if hk in binding_by_hotkey else None,
                "address": binding_by_hotkey[hk].binding.address if hk in binding_by_hotkey else None,
                "previous_address": binding_by_hotkey[hk].binding.previous_address if hk in binding_by_hotkey else None,
                "encrypted": bool(getattr(c, "encrypted", False)),
            }
            for hk, c in all_commitments.items()
        ],
    )
    # hotkey swaps: the same UID on the same coldkey and the same registration with a new hotkey keeps its pay
    # history, skill and penalties, never its fee credit or qualification (re-binding required; the swap is recorded
    # and applied when scoring). Compared with the metagraph of the previous scored day; a UID registered again
    # (a new registration block) is a new registration, not a swap
    swaps: list[tuple[str, str]] = []
    store.clear_swaps(day)  # a retried day records only the swaps it sees now
    for n in snap.neurons:
        prev_n = previous.get(n.uid)
        same_registration = (
            not prev_n
            or not prev_n["block_at_registration"]
            or not n.block_at_registration
            or prev_n["block_at_registration"] == n.block_at_registration
        )
        if prev_n and prev_n["hotkey"] != n.hotkey and prev_n["coldkey"] == n.coldkey and same_registration:
            store.put_swap(day, n.uid, prev_n["hotkey"], n.hotkey, n.coldkey)
            swaps.append((prev_n["hotkey"], n.hotkey))
            log.info("hotkey swap on uid %d: %s -> %s", n.uid, prev_n["hotkey"], n.hotkey)
    # unlinks: signed by the linked addresses themselves and published by the subnet's service; each signature is
    # checked here, and every one seen is kept, so a later outage of the service changes nothing already applied
    if cfg.agent_service:
        own_unlink_http = agent_http is None
        unlink_http = agent_http or httpx.AsyncClient(timeout=20)
        try:
            kept = {(u.hotkey, u.address) for u in store.unlinks()}
            store.put_unlinks(day, await fetch_unlinks(unlink_http, cfg.agent_service, cfg.netuid, kept))
        except Exception as exc:
            store.put_error(day, None, None, "unlinks", str(exc))
            if not past_deadline:
                raise RuntimeError(f"unlinks unavailable: {exc}") from exc
        finally:
            if own_unlink_http:
                await unlink_http.aclose()
    # the accepted bindings and their events are written once the day is scored, so a retried day resolves them
    # from the same bindings again
    before = store.bindings()
    registered_block = {n.hotkey: n.block_at_registration or None for n in snap.neurons}
    resolution = resolve_bindings(
        before,
        published,
        snap.block,
        registered=uid_of.keys(),
        unlinks=store.unlinks(),
        day=day,
        registered_at=registered_block,
    )
    events: list[dict[str, Any]] = []
    for hk, acc in resolution.accepted.items():
        old = before.get(hk)
        if old is not None and old.accepted_block < (registered_block.get(hk) or 0):
            # registered again and published again: a new first binding, not a migration
            events.append(
                {
                    "hotkey": hk,
                    "event": "reregistered",
                    "address": old.address,
                    "reason": "registered again: its earlier binding no longer counts",
                }
            )
            events.append({"hotkey": hk, "event": "accepted", "address": acc.address, "reason": None})
        elif old is None:
            events.append({"hotkey": hk, "event": "accepted", "address": acc.address, "reason": None})
        elif old.address != acc.address:
            events.append({"hotkey": hk, "event": "migrated", "address": acc.address, "reason": f"from {old.address}"})
    for hk in before:
        if hk not in uid_of:
            events.append(
                {"hotkey": hk, "event": "left", "address": before[hk].address, "reason": "hotkey no longer registered"}
            )
        elif hk not in resolution.accepted and hk not in resolution.unlinked:
            events.append(
                {
                    "hotkey": hk,
                    "event": "reregistered",
                    "address": before[hk].address,
                    "reason": "registered again: its earlier binding no longer counts",
                }
            )
    for hk, address in resolution.unlinked.items():
        events.append({"hotkey": hk, "event": "unlinked", "address": address, "reason": "the address ended the link"})
    for old_hk, new_hk in swaps:
        events.append(
            {"hotkey": new_hk, "event": "swapped", "address": None, "reason": f"history (not credit) from {old_hk}"}
        )
    for hk, reason in resolution.refused.items():
        events.append(
            {
                "hotkey": hk,
                "event": "refused",
                "address": binding_by_hotkey[hk].binding.address if hk in binding_by_hotkey else None,
                "reason": reason,
            }
        )

    if file_missing:
        bound_addresses = sorted({a.address for hk, a in resolution.accepted.items() if hk in uid_of})
        busy = await bound_builder_activity(hl, bound_addresses, start_ms, end_ms, int(clock * 1000))
        if busy is not None and clock * 1000 < end_ms + params.file_deadline_hours * 3_600_000:
            raise NotPublished(f"no builder fills file for {day} yet, and {busy}")
        if busy is None:
            log.info("no builder file for %s and no builder fee in the bound addresses' histories: scoring now", day)
            quiet = "not published, and no bound address's history shows a builder fee that day; scored from histories"
            store.put_note(day, None, None, "builder file", quiet)
        else:
            log.info("no builder file for %s past the deadline: scoring from the addresses' histories", day)
            late = f"not published by the deadline ({busy}); scored from histories"
            store.put_error(day, None, None, "builder file", late)
    if proof_day:
        store.put_note(
            day, None, None, "builder file",
            "spec 7.2: scored from the histories and the recorded orders; the builder file is compared once it comes",
        )  # fmt: skip
    store.put_file(
        day,
        digest,
        len(fills),
        bytes=len(data),
        users=len({f.user for f in fills}),
        url=file_url(cfg.builder, day, cfg.builder_base_url) if downloaded else None,
    )

    coldkey_of = {n.hotkey: n.coldkey for n in snap.neurons}
    collateral_min = {n.hotkey: n.collateral_min_alpha for n in snap.neurons}
    collateral_locked = {n.hotkey: n.collateral_locked_alpha for n in snap.neurons}
    blocks = day_sample_blocks(snap.block, now.timestamp(), start_ms / 1000, snap.tempo, params.price_samples)
    samples = await price_samples(client, cfg.netuid, blocks)
    store.put_price_samples(day, samples)
    price_tao = (
        sum(p for _, p in samples) / len(samples) if samples else await mean_price_tao(client, cfg.netuid, blocks)
    )
    tao_usd, mark_source, _ = await tao_usd_mark(hl, cfg.tao_coin, cfg.tao_usd_fallback, start_ms, end_ms)
    store.put_tao_mark(day, mark_source, tao_usd)
    price_usd = price_tao * tao_usd

    fills_by_address = by_user(fills)
    address_of_hotkey = {hk: a.address for hk, a in resolution.accepted.items() if hk in uid_of}
    # the skill record counts the days after the address joined: the UTC day (the chain's own block time) of the later
    # of the block that accepted its binding and the hotkey's registration block. A new link (a migration, an unlink
    # and a new link, a hotkey swap's re-binding) or a new registration starts a new record, and no history from
    # before it counts
    joined_day: dict[str, str] = {}
    for hk, acc in resolution.accepted.items():
        if hk not in uid_of:
            continue
        join_block = max(acc.accepted_block, registered_block.get(hk) or 0)
        if join_block <= 0:
            joined_day[hk] = day  # unknown: nothing before today counts
            continue
        try:
            joined_day[hk] = await block_day(client, store, join_block)
        except Exception as exc:  # noqa: BLE001
            store.put_error(day, hk, acc.address, "join day", f"time of block {join_block}: {exc}")
            if not past_deadline:
                raise RuntimeError(f"time of block {join_block} unavailable: {exc}") from exc
            # after the deadline: the estimate, which is never earlier than the block's real time (missed slots only
            # make the chain slower than 12 s a block), so no day before the link can count
            joined_day[hk] = block_time(snap.block, join_block, now).strftime("%Y-%m-%d")
    # agent accounts: challenge every sealed machine and verify its attestation (the skill bonus)
    if agent_status is None:
        agent_bindings = {
            hk: binding_by_hotkey[hk].binding
            for hk, a in address_of_hotkey.items()
            if hk in binding_by_hotkey and binding_by_hotkey[hk].binding.address == a
        }

        async def extra_agents(address: str) -> Any:
            return await hl.post({"type": "extraAgents", "user": address})

        own_http = agent_http is None
        http_client = agent_http or httpx.AsyncClient(timeout=20)
        try:
            checks = await check_agents(
                agent_bindings,
                cfg.netuid,
                agent_keys,
                cfg.agent_images,
                http_client,
                extra_agents,
                service=cfg.agent_service,
            )
        except Exception as exc:  # noqa: BLE001 - no bonus today rather than no scoring
            log.warning("agent checks failed: %s", exc)
            store.put_error(day, None, None, "agent checks", str(exc))
            checks = []
        finally:
            if own_http:
                await http_client.aclose()
        store.put_agent_checks(day, [c.as_row() for c in checks])
        agent_status = {c.hotkey: c.ok for c in checks}
    hotkey_of_address = {a: hk for hk, a in address_of_hotkey.items()}
    edges = [(a, b, "coldkey") for a, b in coldkey_edges(address_of_hotkey, coldkey_of)]
    miners: list[MinerInputs] = []
    errors: dict[str, str] = {}
    rates_of: dict[str, tuple[float, float]] = {}
    edge_lists: dict[str, list[tuple[str, str, str]]] = {}
    avg_equity: dict[str, tuple[float | None, int]] = {}
    tid_owners: dict[int, set[str]] = {}  # trade id -> addresses with a fill in that trade (bound and linked)
    # addresses whose linked-account reads failed after the deadline: "clusters" (its sub-accounts or transfer
    # partners are unknown) or "linked fills" (a linked account's trades are unknown)
    unchecked: dict[str, str] = {}
    uncounted: list[tuple[Fill, str]] = []  # builder fills that needed a failed read, with the reason recorded
    builder = cfg.builder.lower()

    def record_activity(address: str, fills: list[Fill]) -> tuple[int, int]:
        """Store the day's round trips, fills and notional of the address's perpetual fills; the gate window's
        round trips and active days through the day."""
        perps = [f for f in fills if is_perp(f.coin)]
        store.put_activity(address, day, round_trips(perps), len(perps), sum(f.notional for f in perps))
        rt_window, active_window, _ = store.activity_window(address, params.gate_days, day)
        return rt_window, active_window

    marks_cache: dict[str, dict[int, float] | None] = {}
    volume_of: dict[str, float | None] = {}  # a coin's traded notional over the day, from the same candles
    day_end_cache: dict[str, float | None] = {}
    day_end_locks: dict[str, asyncio.Lock] = {}
    marks_locks: dict[str, asyncio.Lock] = {}
    listings: dict[str, set[str] | None] = {}
    listing_locks: dict[str, asyncio.Lock] = {}

    async def listed(coin: str) -> bool | None:
        """Whether the exchange lists the coin (None when its list cannot be read): the same answer for every
        validator. One read per exchange (and one for its spot pairs), shared by its coins."""
        perp = is_perp(coin)
        dex = (coin.split(":", 1)[0] if ":" in coin else "") if perp else "@spot"
        async with listing_locks.setdefault(dex, asyncio.Lock()):
            if dex not in listings:
                try:
                    listings[dex] = await hl.perp_names(dex) if perp else await hl.spot_names()
                except Exception:  # noqa: BLE001 - unknown, so the read is waited for as usual
                    listings[dex] = None
        names = listings[dex]
        return None if names is None else coin in names

    async def marks_for(coin: str) -> dict[int, float] | None:
        """Minute marks for a coin (a perpetual, or a spot pair once spot counts) over the day: one candle request per
        coin, shared by every address (the first address to ask reads them, the others wait for that answer), so every
        address is clipped against the same marks. The clip is an anti-wash rule, so a failed read is recorded and
        fails the day until the deadline; after it, or at once for a coin the exchange does not list (it answers such a
        coin with an error, so it would otherwise hold everyone's day), None: the coin's builder fills go uncounted and
        the day's return of an address that traded the coin is unknown. A day older than the minute candles the
        exchange keeps is settled at once the same way: its start is gone for good, and clipping only part of the day
        would let the rest through."""
        async with marks_locks.setdefault(coin, asyncio.Lock()):
            if coin not in marks_cache:
                try:
                    candles = await hl.candles(coin, "1m", start_ms, end_ms)
                    marks = mark_by_minute(candles)
                    volume_of[coin] = day_volume_usd(candles)
                except Exception as exc:  # noqa: BLE001
                    store.put_error(day, None, None, "marks", f"minute candles of {coin}: {exc}")
                    if not past_deadline and await listed(coin) is not False:
                        raise RuntimeError(f"minute candles of {coin} unavailable: {exc}") from exc
                    marks_cache[coin] = None
                else:
                    if minutes_lost(marks, start_ms, int(clock * 1000)):
                        store.put_error(
                            day, None, None, "marks", f"minute candles of {coin}: older than the exchange keeps"
                        )
                        marks_cache[coin] = None
                    else:
                        marks_cache[coin] = marks
        return marks_cache[coin]

    async def day_end_price(coin: str) -> float | None:
        """The coin's last price of the day: the close of its last hourly candle of the day, one source for every
        validator however late it scores (the exchange keeps hourly candles for months). None when the coin did not
        trade all day (its position is left out). A failed read fails the day until the deadline, like the other
        reads; after it, the coin's position is left out."""
        lock = day_end_locks.setdefault(coin, asyncio.Lock())
        async with lock:
            if coin not in day_end_cache:
                try:
                    hourly = mark_by_minute(await hl.candles(coin, "1h", start_ms, end_ms))
                    hours = {t: px for t, px in hourly.items() if t < end_ms}  # never the next day's first hour
                except Exception as exc:  # noqa: BLE001
                    store.put_error(day, None, None, "positions", f"hourly candles of {coin}: {exc}")
                    if not past_deadline:
                        raise RuntimeError(f"hourly candles of {coin} unavailable: {exc}") from exc
                    hours = {}
                day_end_cache[coin] = hours[max(hours)] if hours else None
        return day_end_cache[coin]

    def read_time_ms(state: dict[str, Any]) -> int:
        """When the exchange answered with this state (its own `time`); this validator's clock when it gave none or
        something that is not a time."""
        try:
            return int(state.get("time") or clock * 1000)
        except (TypeError, ValueError):
            return int(clock * 1000)

    async def fills_since_end(hk: str, address: str, state: dict[str, Any]) -> list[Fill] | None:
        """The address's fills since the day ended, up to the state's time (for its day-end positions, and to tell
        whether the exchange still holds all of the day's own fills). A failed read fails the day until the
        deadline, like the other reads; after it, None."""
        try:
            return await hl.fills_by_time(address, end_ms, read_time_ms(state) + 1)
        except Exception as exc:  # noqa: BLE001
            store.put_error(day, hk, address, "positions", f"fills since the day's end: {exc}")
            if not past_deadline:
                raise RuntimeError(f"fills of {address} since the day's end unavailable: {exc}") from exc
            return None

    async def record_positions(hk: str, address: str, state: dict[str, Any], later: list[Fill]) -> None:
        """The address's positions at the day's end, the same whenever a validator reads them (a state that cannot
        be read as positions is recorded and leaves them out)."""
        try:
            held = {str(ap.get("position", {}).get("coin")) for ap in state.get("assetPositions") or []}
            held |= {f.coin for f in later}
            prices = {coin: await day_end_price(coin) for coin in sorted(held) if is_perp(coin) and ":" not in coin}
            store.put_positions(address, day, end_of_day_positions(state, later, prices))
        except (AttributeError, TypeError, ValueError, KeyError) as exc:
            store.put_error(day, hk, address, "positions", f"the account state: {exc}")

    async def one(hk: str, address: str) -> None:
        """Everything for one bound address. A failed read of the account's recorded history, the fill history, the
        explorer, the minute candles or a linked account fails the day (retried within the hour) until the deadline;
        after it, only what needed the failed read is lost. The other reads (account state, ledger, fee rates, stake)
        fall back. Every failure is recorded."""
        own = fills_by_address.get(address, [])
        public: list[Fill] = []
        # the account's recorded history: the day's average and return need it every day. A failed read fails the
        # day (retried hourly) until the deadline, and the average is never estimated from a snapshot; after it, the
        # day is measured from points an earlier read stored only when they reach past the day's end (recorded points
        # are the same for every validator); otherwise this address's average and return are unknown for the day
        # (before spec 7.0 it was then not eligible), no equity row is written (so a first-time address is still
        # backfilled once a read succeeds), and every other address is scored as usual
        recorded = True
        try:
            windows = await hl.portfolio(address)
        except Exception as exc:
            store.put_error(day, hk, address, "portfolio", str(exc))
            if not past_deadline:
                raise RuntimeError(f"portfolio history for {address} unavailable: {exc}") from exc
            windows = []
            recorded = False
        # an account that has held nothing has a made-up history (zero points that end at the request), and so does
        # one just funded until the exchange records it (only the live point shows the money). Those points are timed
        # by the request, so they differ from one validator to the next: none of them is stored, and once the account
        # is recorded its days read only the exchange's recorded points. Held nothing all week: its average is zero
        # and its day has no change, known at once. Just funded: the record is waited for until the deadline
        # the windows read for this day: the account's value (from spec 6.7 its whole value, spot included) and the
        # perps account's profit
        value_window, origin_window, profit_window = params.windows_for(day)
        made_up = recorded and portfolio_made_up(windows, value_window)
        held_nothing = made_up and portfolio_held_nothing(windows, value_window, start_ms, end_ms)
        if made_up and portfolio_live_holds(windows, value_window) and not past_deadline:
            raise RuntimeError(f"the recorded history of {address} does not show its money yet")
        # the profit's own window (spec 6.7: the perps account's, apart from the value's) is made up the same way for
        # a perps account that held nothing: none of its points is stored. Held nothing all week: no profit, known at
        # once (a zero at the day's edges, the same for every validator). Just funded: waited for until the deadline
        separate = profit_window != value_window
        profit_made_up = separate and recorded and portfolio_made_up(windows, profit_window)
        no_profit = profit_made_up and portfolio_held_nothing(windows, profit_window, start_ms, end_ms)
        if profit_made_up and not no_profit and portfolio_live_holds(windows, profit_window) and not past_deadline:
            raise RuntimeError(f"the recorded profit of {address} does not show its perps account yet")
        # the profit points: this request's, kept for this day (`profit_key`): the exchange's profit history starts
        # from zero at each window's first point, so a day's profit is read from one request only
        if recorded and not made_up:
            store.put_equity_points(address, value_window, portfolio_points(windows, value_window), day)
            # every attempt that read the history replaces the day's points (one request's, never two)
            if no_profit:
                store.replace_equity_points(address, profit_key(day), [(start_ms, 0.0), (end_ms, 0.0)], day)
            elif not profit_made_up:
                pts = portfolio_pnl_points(windows, profit_window)
                # a perps account funded after an empty spell made no profit before its first recorded point: a zero
                # at the day's edges before it (the window's profit is zero at its far edge)
                empty = portfolio_empty_until(windows, profit_window) if separate else None
                if empty is not None:  # a recorded point at the same moment wins
                    pts = sorted(dict([(t, 0.0) for t in (start_ms, end_ms) if t <= empty] + pts).items())
                store.replace_equity_points(address, profit_key(day), around(pts, start_ms, end_ms), day)
                # the days before kept without their own request's points (scored before they were kept so, or
                # missed): this request's week, where its points reach past both of the day's edges. Days further
                # back keep the points they were scored with (the month's are about a day apart: too coarse), and so
                # does a day scored with its profit not counted (thin or cut), whose profit no other request may count
                for k in range(1, 6):
                    d0 = start_ms - k * 86_400_000
                    key = profit_key(datetime.fromtimestamp(d0 / 1000, tz=UTC).strftime("%Y-%m-%d"))
                    kept = around(pts, d0, d0 + 86_400_000)
                    if len(kept) < 2 or not kept[0][0] < d0 or not kept[-1][0] > d0 + 86_400_000:
                        continue
                    repaired_day = datetime.fromtimestamp(d0 / 1000, tz=UTC).strftime("%Y-%m-%d")
                    if not store.has_equity_points(address, key) and not store.profit_held_back(address, repaired_day):
                        store.replace_equity_points(address, key, kept, day)
        # when the recorded history begins: the all-time window's first point, or later, the first recorded point of
        # the week when the week shows nothing held before it (an account funded after an empty spell)
        if not recorded:
            origin = store.last_origin(address)
        elif made_up:
            origin = None
        else:
            starts = (
                portfolio_origin(windows, origin_window),
                portfolio_empty_until(windows, value_window),
            )
            origin = max((t for t in starts if t is not None), default=None)
        stored = store.equity_points(address, value_window, start_ms - 2 * 86_400_000, end_ms + 86_400_000)
        history_known = recorded or any(t >= end_ms for t, _ in stored)
        if held_nothing:
            avg = EquityAverage(0.0, 0, "the perps account held nothing all week")
        elif history_known:
            avg = daily_average_equity(stored, start_ms, end_ms, origin, params.equity_min_points)
        else:
            avg = EquityAverage(None, 0, "recorded history unavailable")
        store.put_equity_daily(address, day, avg.value, avg.points, origin, value_window, avg.note)
        avg_equity[hk] = (avg.value, avg.points)
        if avg.value is None:
            store.put_error(day, hk, address, "average equity", avg.note)
        if recorded and not store.equity_series(address, 1):
            # first time this address is scored: the exchange's own history gives the returns from day one
            # each day from the windows it is measured by (spec 6.7: the whole value from `whole_value_from`), so a
            # validator that starts later keeps the same values as one that scored those days
            by_windows = {
                w: {h: (v, f) for h, v, f in daily_equity_from_portfolio(windows, *w)}
                for w in {params.month_windows_for(day), params.month_windows_for("0000-00-00")}
            }
            history = [
                (h_day, *row)
                for h_day in sorted(set().union(*by_windows.values()))
                if (row := by_windows.get(params.month_windows_for(h_day), {}).get(h_day)) is not None
            ]
            earlier = [(h_day, value, flows) for h_day, value, flows in history if h_day < day]
            for h_day, value, flows in earlier:
                # a day whose money moved is unknown (no perps profit recorded for it) has no return
                store.put_equity(
                    address,
                    h_day,
                    value,
                    flows or 0.0,
                    raw={"source": "portfolio"},
                    offmarket_moves=(),
                    known=flows is not None,
                )
            log.info("backfilled %d days of account value for %s", len(earlier), address)
        # the address's own fill history is the primary source of its builder fills (the daily file holds only part
        # of the day). A failed read fails the day (retried hourly) until the deadline; after it, only this address's
        # fills beyond the file go unconfirmed, and every other address is scored as usual
        gaps: list[int] = []
        history_read = True
        try:
            public = await hl.fills_by_time(address, start_ms, end_ms, gaps)
        except Exception as exc:
            store.put_error(day, hk, address, "fill history", str(exc))
            if not past_deadline:
                raise RuntimeError(f"fill history for {address} unavailable: {exc}") from exc
            public = []
            history_read = False  # off-market fills cannot be checked, so the day's return is unknown
        if gaps:
            store.put_note(
                day,
                hk,
                address,
                "fill history",
                f"{len(gaps)} milliseconds with more fills than a page: the rest unread",
            )
        merged = merge_sources(own, public, params.builder_fee_rate, strict=spot)
        candidates = [f for f in merged if f.source == "history"]
        if candidates and proof_day:
            # spec 7.2: each candidate's order traced back to one the address signed with Kokoah's builder, from its
            # transactions recorded through the day (validator/recorder.py)
            try:
                merged, _refused, notes = await prove_history_fills(
                    hl, store, address, builder, merged, lookups, strict=not past_deadline
                )
            except Exception as exc:
                store.put_error(day, hk, address, "builder", f"orders unavailable: {exc}")
                if not past_deadline:
                    raise RuntimeError(f"orders of {address} unavailable: {exc}") from exc
                merged = [f for f in merged if f.source != "history"]
                notes = [f"{len(candidates)} history fills not proven: the address's transactions could not be read"]
            for note in notes:
                store.put_note(day, hk, address, "builder", note)
        elif candidates:
            # the history does not name the builder: each candidate's order must be one the address signed with
            # Kokoah's builder (its own transactions on the explorer)
            takers = {f.hash for f in candidates if f.crossed and f.hash}
            try:
                cloids, hashes, skipped = await confirmed_builder_orders(hl, address, builder, takers)
            except Exception as exc:
                store.put_error(day, hk, address, "builder", f"orders unavailable: {exc}")
                if not past_deadline:
                    raise RuntimeError(f"orders of {address} unavailable: {exc}") from exc
                cloids, hashes, skipped = set(), set(), 0
            merged, refused = confirm_builder(merged, cloids, hashes)
            if refused:
                store.put_note(
                    day, hk, address, "builder", f"{len(refused)} history fills not confirmed as Kokoah orders"
                )
            if skipped:
                store.put_note(day, hk, address, "builder", f"{skipped} taker fills beyond the daily lookup cap")
        history_only = [f for f in merged if f.source == "history"]
        file_only = [f for f in merged if f.source == "file"]
        if file_only:
            store.put_note(
                day, hk, address, "fill history", f"{len(file_only)} file fills not in the history (beyond its reach)"
            )
        log.info(
            "%s: %d builder fills (%d from the history only, %d from the file only)",
            address,
            len(merged),
            len(history_only),
            len(file_only),
        )
        own = merged
        for f in public:
            if f.tid is not None:
                tid_owners.setdefault(f.tid, set()).add(address)
        # marks: the 0.5% clip for credit, and money moved in through off-market fills (removed from the return)
        offmarket = 0.0
        moves: dict[int, float] = {}  # when it came: the day's return takes it off the step it fell in
        marked: list[Fill] = []
        coins = {f.coin for f in own if counts(f.coin, spot)} | {f.coin for f in public if is_perp(f.coin)}
        marks_by_coin = {coin: await marks_for(coin) for coin in coins}
        unmarked = {coin for coin, marks in marks_by_coin.items() if marks is None}
        for f in own:
            if f.coin in unmarked:
                uncounted.append((f, "no_mark"))
                continue
            mark = (marks_by_coin.get(f.coin) or {}).get(f.time_ms // 60_000 * 60_000)
            marked.append(replace(f, mark_px=mark) if mark else f)
        for f in public:
            if not is_perp(f.coin) or f.coin in unmarked:
                continue
            mark = (marks_by_coin.get(f.coin) or {}).get(f.time_ms // 60_000 * 60_000)
            if mark and (moved := off_market_transfer(f.px, mark, f.sz, f.side, params.mark_clip)):
                offmarket += moved
                moves[f.time_ms] = moves.get(f.time_ms, 0.0) + moved
        # a coin in which this address made more than `thin_market_share` of the day's volume was priced by its own
        # trades (and whoever it traded with): its marks tell nothing about what the account made there. The day
        # stays known (a day left out would hide a loss): its loss counts, its profit does not
        thin = sorted(
            coin
            for coin in {f.coin for f in public if is_perp(f.coin)} - unmarked
            if (volume := volume_of.get(coin)) is not None
            and sum(f.notional for f in public if f.coin == coin) > params.thin_market_share * volume
        )
        if thin:
            store.put_note(
                day, hk, address, "marks",
                f"the day's profit not counted (a loss is): its own trades made over {params.thin_market_share:.0%} "
                f"of the day's volume in {', '.join(thin)}",
            )  # fmt: skip
        # without a perpetual's marks the money moved in through its off-market fills is unknown, so is the day's
        # return (a spot pair's never reaches the return: the profit is the perps account's)
        return_known = history_read and not any(f.coin in unmarked and is_perp(f.coin) for f in public)
        if unmarked:
            store.put_note(
                day,
                hk,
                address,
                "marks",
                f"{len(own) - len(marked)} fills uncounted"
                + ("" if return_known else " and the day's return unknown")
                + f": no minute candles for {', '.join(sorted(unmarked))}",
            )
        fills_by_address[address] = marked
        rates: tuple[float, float] | None = None
        # the day's return from the exchange's own record, the same for every validator whenever it scores; the end
        # of the day is recorded within hours, so until the file deadline a missing end point is waited for (an
        # account that held nothing all week: nothing at either end and no profit)
        change = (
            DayChange(0.0, 0.0, 0.0)
            if held_nothing
            else day_change(
                store.equity_points(address, value_window, start_ms - 2 * 86_400_000, end_ms + 86_400_000),
                store.equity_points(address, profit_key(day), start_ms - 2 * 86_400_000, end_ms + 86_400_000)
                or store.equity_points(address, profit_window + ":pnl", start_ms - 2 * 86_400_000, end_ms + 86_400_000),
                start_ms,
                end_ms,
                origin,
            )
        )
        if change.value_start is not None and change.value_end is None:
            if not past_deadline:
                raise RuntimeError(f"the recorded history of {address} does not reach the end of {day} yet")
        read_state: dict[str, Any] | None = None
        try:
            read_state = await hl.account_state(address)
        except Exception as exc:  # noqa: BLE001 - no account value today: the return series has a gap, nothing else
            errors[hk] = f"account state: {str(exc)[:160]}"
            store.put_error(day, hk, address, "account state", str(exc))
        later = await fills_since_end(hk, address, read_state) if read_state is not None else None
        # the exchange keeps an address's latest FILLS_KEPT fills: when the day's fills and those since it ended reach
        # that many, part of the day's own history may be gone from what this validator read, and with it what the
        # thin-coin and off-market checks look at. Such a day is treated like a thin one: its loss counts, its profit
        # does not. This depends on when a validator reads: validators score a day within the hour after its builder
        # file comes out (a day without a file, once it is overdue), so they read alike, but one that reads later sees
        # more fills since the day ended and, for an address near the limit, may find the day cut where an earlier one
        # did not. It cannot see what was dropped, so it never counts a profit it could not check. Nor does one that
        # could not read the fills since (past the deadline): it cannot tell
        seen = len(public) + len(later or [])
        unread = read_state is not None and later is None
        cut = seen >= FILLS_KEPT or unread
        if cut:
            store.put_note(
                day, hk, address, "fill history",
                ("the fills since the day ended could not be read" if unread and seen < FILLS_KEPT
                 else f"{seen} fills read for the day and since it ended")
                + ": the exchange may no longer hold all of the day's, so its profit is not counted (a loss is)",
            )  # fmt: skip
        try:
            if read_state is None:
                raise RuntimeError("no account state")
            state = read_state
            live = float(state["marginSummary"]["accountValue"])
            try:
                updates = await hl.ledger_updates(address, start_ms, end_ms)
            except Exception as exc:  # noqa: BLE001 - the ledger is kept for the record; the return does not use it
                updates = []
                errors[hk] = f"ledger: {str(exc)[:160]}"
                store.put_error(day, hk, address, "ledger", str(exc))
            if not history_known:
                store.put_error(day, hk, address, "daily return", "recorded history unavailable")
            elif change.known and change.value_end is not None and change.profit is not None:
                # the return is the exchange's recorded profit; any other change in value is money moved
                previous = store.equity_value(address, store.day_before(day))
                # the first day measured by the whole value: the day before was measured by the perps value, so the
                # day starts from the new record's own value there
                if store.day_before(day) < params.whole_value_from <= day and change.value_start is not None:
                    previous = change.value_start
                base = previous if previous is not None else change.value_start or 0.0
                flows = (change.value_end - base) - change.profit
                held_back = offmarket  # removed from the return like money moved in
                if thin or cut:
                    held_back += max(0.0, change.profit - offmarket)
                store.put_equity(
                    address,
                    day,
                    change.value_end,
                    flows,
                    raw=state.get("marginSummary"),
                    offmarket_pnl=held_back,
                    known=return_known,
                    offmarket_moves=moves.items(),
                )
            else:
                store.put_equity(
                    address,
                    day,
                    live,
                    0.0,
                    raw=state.get("marginSummary"),
                    offmarket_pnl=offmarket,
                    known=False,
                    offmarket_moves=moves.items(),
                )
                store.put_error(day, hk, address, "daily return", change.note)
            store.put_ledger_updates(
                address,
                [
                    {
                        "time_ms": int(u.get("time", 0)),
                        "hash": u.get("hash"),
                        "type": (u.get("delta") or {}).get("type"),
                        "usdc": ledger_amount(address, u.get("delta") or {}),
                        "raw": u,
                    }
                    for u in updates
                ],
            )
        except Exception as exc:  # noqa: BLE001 - no account value today: the return series has a gap, nothing else
            if read_state is not None:
                errors[hk] = f"account state: {str(exc)[:160]}"
                store.put_error(day, hk, address, "account state", str(exc))
        if read_state is not None and later is not None:
            if len(later) >= FILLS_KEPT:  # the first fills since the day ended may be gone: no positions today
                store.put_note(day, hk, address, "positions", f"{len(later)} fills since the day's end: left out")
            else:
                await record_positions(hk, address, read_state, later)
        try:
            fee_raw = await hl.fee_rates_raw(address)
            rates = (float(fee_raw["userCrossRate"]) * 1e4, float(fee_raw["userAddRate"]) * 1e4)
            rates_of[address] = rates
            store.put_fee_rates(address, day, rates[0], rates[1], raw=fee_raw)
        except Exception as exc:  # noqa: BLE001
            store.put_error(day, hk, address, "fee rates", str(exc))
        rt_window, active_window = record_activity(address, marked)
        # linked accounts (clusters, and the counterparties of history fills): like the history itself, a failed read
        # fails the day until the deadline; after it, the failure is recorded, the other reads go on and the fills
        # that needed the failed read go uncounted (below, once every address is read)
        subs: set[str] = set()
        partners: dict[str, float] = {}
        try:
            subs = set(await sub_accounts(hl, address))
        except Exception as exc:  # noqa: BLE001
            store.put_error(day, hk, address, "clusters", f"sub-accounts: {exc}")
            if not past_deadline:
                raise RuntimeError(f"sub-accounts of {address} unavailable: {exc}") from exc
            unchecked[address] = "clusters"
        try:
            partners = await transfer_partners(hl, address, start_ms - params.gate_days * 86_400_000, end_ms, spot=spot)
        except Exception as exc:  # noqa: BLE001
            store.put_error(day, hk, address, "clusters", f"transfer partners: {exc}")
            if not past_deadline:
                raise RuntimeError(f"transfer partners of {address} unavailable: {exc}") from exc
            unchecked[address] = "clusters"
        edge_lists[address] = [(address, o, "subaccount") for o in sorted(subs)] + [
            (address, o, "transfer") for o in sorted(set(partners) - subs)
        ]
        # the linked accounts' trades of the day name the counterparty of history fills by trade id
        linked, left_out = linked_reads(subs, partners, params.max_linked_accounts)
        if left_out:
            store.put_note(day, hk, address, "clusters", f"{left_out} linked accounts beyond the cap not read")
        for other in linked:
            try:
                other_fills = await hl.fills_by_time(other, start_ms, end_ms)
            except Exception as exc:  # noqa: BLE001
                store.put_error(day, hk, address, "clusters", f"fills of {other}: {exc}")
                if not past_deadline:
                    raise RuntimeError(f"fills of {other}, linked to {address}, unavailable: {exc}") from exc
                unchecked.setdefault(address, "linked fills")
                continue
            for f in other_fills:
                if f.tid is not None:
                    tid_owners.setdefault(f.tid, set()).add(other)
        staked = 0.0
        try:
            stakes = await stake_samples(client, cfg.netuid, coldkey_of[hk], hk, blocks)
            store.put_stake_samples(day, hk, stakes)
            staked = min((v for _, v in stakes), default=0.0)
        except Exception as exc:  # noqa: BLE001 - no stake read: recorded as 0 (stake does not affect pay)
            errors[hk] = f"stake: {str(exc)[:160]}"
            store.put_error(day, hk, address, "stake", str(exc))
        miners.append(
            MinerInputs(
                hotkey=hk,
                address=address,
                returns=store.returns(
                    address, max(params.confidence_days, params.entry_days), day, after=joined_day[hk]
                ),
                mean_equity_usd=store.mean_equity(address, params.gate_days, day),
                staked_min_alpha=staked,
                collateral_min_alpha=collateral_min.get(hk, 0.0),
                collateral_locked_alpha=collateral_locked.get(hk, 0.0),
                exchange_rates_bps=rates,
                round_trips_window=rt_window,
                active_days_window=active_window,
                avg_equity_usd=avg.value,
                registered_block=registered_block.get(hk),
                credited_notional_prior_usd=store.credited_notional(hk, day, params.skill_volume_days - 1),
                agent_verified=bool(agent_status.get(hk, False)),
            )
        )

    # one address that cannot be read fails the day: the other reads are cancelled with it, so nothing more is
    # fetched or written for a day that is retried anyway
    try:
        async with asyncio.TaskGroup() as group:
            for hk, a in address_of_hotkey.items():
                group.create_task(one(hk, a))
    except ExceptionGroup as failed:
        raise failed.exceptions[0] from None
    miners.sort(key=lambda m: m.hotkey)
    for a in address_of_hotkey.values():
        fills_by_address[a] = assign_counterparties(fills_by_address.get(a, []), tid_owners)
    addresses = list(address_of_hotkey.values())
    bound = set(addresses)
    # a linked read that failed after the deadline: the fills that needed it go uncounted (recorded as such). Without
    # the sub-accounts or transfer partners, no counterparty outside the bound addresses can be told apart from the
    # address's own cluster or a transfer partner; without a linked account's trades, a history fill whose counterparty
    # is still unnamed
    # may have traded with that account
    for i, m in enumerate(miners):
        unread = unchecked.get(m.address)
        if unread is None:
            continue
        keep: list[Fill] = []
        for f in fills_by_address.get(m.address, []):
            needs = (
                f.counterparty not in bound if unread == "clusters" else f.source == "history" and not f.counterparty
            )
            if needs and counts(f.coin, spot):
                uncounted.append((f, "unchecked_counterparty"))
            else:
                keep.append(f)
        dropped = len(fills_by_address.get(m.address, [])) - len(keep)
        if dropped:
            fills_by_address[m.address] = keep
            store.put_note(
                day,
                m.hotkey,
                m.address,
                "clusters",
                f"{dropped} fills uncounted: their counterparty could not be checked",
            )
            rt_window, active_window = record_activity(m.address, keep)
            miners[i] = replace(m, round_trips_window=rt_window, active_days_window=active_window)
    # what the day's builder fills actually charged (recorded)
    taker_notional = sum(f.notional for lst in fills_by_address.values() for f in lst if f.crossed and is_perp(f.coin))
    taker_fees = sum(f.builder_fee for lst in fills_by_address.values() for f in lst if f.crossed and is_perp(f.coin))
    effective_bps = taker_fees / taker_notional * 1e4 if taker_notional > 0 else None

    # what the exchange says the builder has earned: the fees credited to traders can never exceed it
    try:
        rewards = await builder_rewards(hl, builder)
        store.put_builder_rewards(builder, rewards)
    except Exception as exc:  # noqa: BLE001 - a record and a check, not an input
        store.put_error(day, None, None, "builder rewards", str(exc))
    for lst in edge_lists.values():
        edges.extend(lst)
    # clusters from the links only an owner can create; a transfer links just the two clusters that made it
    cluster_of = clusters(addresses, [(a, b) for a, b, kind in edges if kind in OWNER_LINKS])
    transfer_pairs = transfer_links(cluster_of, edges)
    store.put_clusters(day, cluster_of, edges)
    owner_group_of = cluster_of
    all_fills = [f for lst in fills_by_address.values() for f in lst]
    states = store.states_before(day)
    for _, old_hk, new_hk in store.swaps_through(day):
        if old_hk in states and new_hk not in states:
            states[new_hk] = fresh_identity(states.pop(old_hk))
    # the swap side, last: it can only add recorded errors, never hold or fail the traders' day (section 17); only
    # the validator's own node failing it makes the day wait, as the traders' reads of that node do
    swap_result: SwapResult | None = None
    swap_price_usd = 0.0
    if swap_day is not None:
        try:
            swap_result, swap_price_usd = await asyncio.wait_for(
                swap_side(
                    cfg, swap_day, store, hl, client, snap, now, params, swap_http, swap_reader,
                    (swaps_ahead or {}).get(swap_day),
                ),
                SWAP_LIMIT_S,
            )  # fmt: skip
        except SwapNodeError:
            raise
        except Exception as exc:  # noqa: BLE001 - recorded; the swap pool pays nothing that day
            message = f"the swap side of {swap_day} failed: {type(exc).__name__}: {exc}"[:500]
            swap_result, swap_price_usd = SwapResult({}, {"day": swap_day, "failed": message}, [message]), 0.0
        assert swap_result is not None
        for message in swap_result.errors:
            store.put_error(day, None, None, "swap", message[:500])

    inputs = DayInputs(
        day_index=day_index(cfg, day, params),
        price_usd=price_usd,
        fills=all_fills,
        miners=miners,
        states=states,
        cluster_of=cluster_of,
        transfer_pairs=transfer_pairs,
        positions=store.position_series(addresses, day_strings(day, params.quality_days)),
        owner_group_of=owner_group_of,
        penalized_until=store.penalties(day_index(cfg, day, params), before_day=day),
        swap_scores=swap_result.scores if swap_result is not None else {},
        swap_price_usd=swap_price_usd,
    )
    result = score_day(inputs, params)
    reports: list[tuple[str, int, str, str]] = []
    for r in result.records:
        if r.reported:
            until = inputs.day_index + params.mirror_zero_days
            reports.append((r.address, until, r.hotkey, f"mirrored {r.mirrored_share:.0%}"))
            for other in sorted(penalty_reach(r.address, edges) - {r.address.lower()}):
                reports.append((other, until, r.hotkey, f"tied to {r.address}"))
    store.put_penalties(day, reports)

    # every fill, with why it did or did not count
    against = bound_counterparty_notional({a: f for a, f in fills_by_address.items() if a in bound})
    rows = []
    tagged = [(f, "") for f in all_fills] + uncounted  # "" = scored, else the reason it went uncounted
    for f, why in sorted(tagged, key=lambda x: (x[0].time_ms, x[0].user, x[0].coin, x[0].side, x[0].px, x[0].sz)):
        fill_hk = hotkey_of_address.get(f.user)
        excluded: str | None
        if why:
            excluded = why
        elif not counts(f.coin, spot):
            excluded = "spot"
        elif fill_hk is None:
            excluded = "unbound"
        elif f.counterparty and linked(f.user, f.counterparty, cluster_of, transfer_pairs):
            excluded = "cluster"
        elif f.counterparty in bound and f.counterparty != f.user:
            excluded = "bound_counterparty"
        elif f.mark_px is not None and f.mark_px > 0 and abs(f.px / f.mark_px - 1) > params.mark_clip:
            excluded = "mark_clip"
        else:
            excluded = None
        rows.append(_fill_row(f, fill_hk, excluded))
    store.put_fills(day, rows)
    del against

    # every per-miner figure with its parts
    store.put_miner_days(
        day,
        [
            {
                "hotkey": r.hotkey,
                "address": r.address,
                "uid": uid_of.get(r.hotkey),
                "credit": r.fees.credit,
                "builder_fee": r.fees.builder_fee,
                "total_fee": r.fees.total_fee,
                "notional": r.fees.notional,
                "taker_notional": r.fees.taker_notional,
                "fills": r.fees.fills,
                "closed_pnl": r.fees.closed_pnl,
                "phi_hat": r.phi_hat,
                "legacy_credit": r.legacy_credit,
                "fee_hat": r.fee_hat,
                "confidence": r.confidence,
                "quality": r.quality,
                "skill_raw": r.skill_raw,
                "g": r.g,
                "skill": r.skill,
                "staked_min_alpha": next((m.staked_min_alpha for m in miners if m.hotkey == r.hotkey), 0.0),
                "collateral_min_alpha": collateral_min.get(r.hotkey, 0.0),
                "gates_pass": r.gates_pass,
                "round_trips_window": r.round_trips_window,
                "active_days_window": r.active_days_window,
                "mean_equity_usd": next((m.mean_equity_usd for m in miners if m.hotkey == r.hotkey), 0.0),
                "returns_days": r.returns_days,
                "mirrored_share": r.mirrored_share,
                "counterparty_share": r.counterparty_share,
                "position_share": r.position_share,
                "credit_factor": r.credit_factor,
                "reported": r.reported,
                "zeroed": r.zeroed,
                "pay_alpha": r.pay_alpha,
                "volume_pay_alpha": r.volume_pay_alpha,
                "skill_pay_alpha": r.skill_pay_alpha,
                "skill_weight": r.skill_weight,
                "skill_adjusted": r.skill_adjusted,
                "volume_window_usd": r.volume_window_usd,
                "volume_factor": r.volume_factor,
                "entry_psr": r.entry_psr,
                "entry_pass": r.entry_pass,
                "agent_verified": r.agent_verified,
                "skill_pool_reason": r.skill_pool_reason,
                "pay_usd": r.pay_alpha * price_usd,
                "exchange_taker_bps": rates_of.get(r.address, (None, None))[0],
                "exchange_maker_bps": rates_of.get(r.address, (None, None))[1],
                "eligible": r.eligible,
                "ineligible_reason": r.ineligible_reason,
                "avg_equity_usd": r.avg_equity_usd,
                "equity_points": avg_equity.get(r.hotkey, (None, 0))[1],
                "qualified": r.qualified,
                "qual_trades": r.qual_trades,
                "qual_notional": r.qual_notional,
                "qualified_at_ms": r.qualified_at_ms,
                "credited_credit": r.credited.credit,
                "credited_notional": r.credited_perp_notional,  # the skill pool's volume (perpetual)
                "credited_fills": r.credited.fills,
                "identity_reset": r.identity_reset,
                "registered_block": registered_block.get(r.hotkey),
                "joined_day": joined_day.get(r.hotkey),
            }
            for r in result.records
        ],
    )
    store.put_states(result.states, day=day)
    store.put_bindings(resolution.accepted, day=day)
    store.put_binding_events(day, events)

    # the miners dimension: who is who, when registered, bound, paid
    emission = store.emission_totals()
    miner_rows = []
    for n in snap.neurons:
        role = (
            "owner"
            if n.hotkey == snap.owner_hotkey
            else "burn"
            if n.hotkey == cfg.burn_hotkey
            else ("trader" if n.hotkey in address_of_hotkey else "validator" if n.validator_permit else "unknown")
        )
        bound_to = resolution.accepted.get(n.hotkey)
        pay_total = sum(r.pay_alpha for r in result.records if r.hotkey == n.hotkey)
        total, first_paid, last_paid = emission.get(n.hotkey, (0.0, None, None))
        miner_rows.append(
            {
                "hotkey": n.hotkey,
                "coldkey": n.coldkey,
                "uid": n.uid,
                "block_at_registration": n.block_at_registration or None,
                "registered_at": block_time(snap.block, n.block_at_registration, now)
                if n.block_at_registration
                else None,
                "first_seen_at": now,
                "last_seen_at": now,
                "address": bound_to.address if bound_to else None,
                "bound_block": bound_to.first_block if bound_to else None,
                "bound_at": block_time(snap.block, bound_to.first_block, now) if bound_to else None,
                "first_paid_at": first_paid,
                "last_paid_at": last_paid,
                "total_emission_alpha": total,
                "total_pay_alpha": pay_total if pay_total else None,
                "role": role,
            }
        )
    store.upsert_miners(miner_rows)

    published_json = json.loads(result_json(result, fallback_hotkey))
    if swap_result is not None:  # only on a day that pays swaps: other days' artifacts are unchanged
        published_json["swap"] = {
            **swap_result.record,
            "price_usd": swap_price_usd,
            "earned_alpha": result.allocation.swap_earned,
            "pool_alpha": result.allocation.swap_pool,
            "pays_alpha": result.allocation.swap_pays,
        }
    published_json.update(
        {
            "day": day,
            "spec_version": SPEC_VERSION,
            "min_equity_usd": params.min_equity_for(day),
            "builder_file_sha256": digest,
            "builder_file_hash_matches_operator": hash_matches,
            "builder_fills": len(fills),
            "effective_builder_fee_bps": effective_bps,
            "price_tao": price_tao,
            "tao_usd": tao_usd,
            "tao_usd_source": mark_source,
            "block": snap.block,
            "bindings_refused": resolution.refused,
            "errors": errors,
            "miners_detail": [asdict(r) for r in result.records],
        }
    )
    store.put_day(
        day,
        inputs.day_index,
        json.dumps(published_json, indent=1, sort_keys=True, default=str),
        block=snap.block,
        tempo=snap.tempo,
        price_tao=price_tao,
        tao_usd=tao_usd,
        price_usd=price_usd,
        pool_alpha=result.allocation.pool_alpha,
        paid_alpha=result.allocation.paid_alpha,
        burn_alpha=result.allocation.burn_alpha,
        burn_hotkey=fallback_hotkey,
        miners=len(result.records),
        miners_with_fills=sum(1 for r in result.records if r.fees.fills > 0),
        volume_usd=sum(r.fees.notional for r in result.records),
        builder_fee_usd=sum(r.fees.builder_fee for r in result.records),
        builder_file_sha256=digest,
        builder_fills=len(fills),
        hash_matches_operator=hash_matches,
        spec_version=SPEC_VERSION,
    )
    log.info(
        "scored %s: %d miners, paid %.2f alpha, burned %.2f",
        day,
        len(miners),
        result.allocation.paid_alpha,
        result.allocation.burn_alpha,
    )
    return result

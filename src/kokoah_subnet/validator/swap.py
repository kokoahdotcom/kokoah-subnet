"""The swap track's data plane (specification section 17): which Kokoah Swap trades a day has, each checked on chain.

Validators do not scan whole chains. Kokoah Swap publishes each UTC day's settled trades at a fixed URL (the trade
id, the filler's address and the transactions of both legs), and a miner can add trades the list misses through the
subnet's service, signed by its hotkey. Every entry, wherever it came from, is checked here against the chains:

- the receipts of the four transactions succeeded, are in final blocks (checked against the block itself), and carry
  the events of the configured contracts:
  `Locked` and `Claimed` of `HashEscrow` on the outside chain, `Locked` and `Delivered` of `HashPayIn` on Bittensor;
- both locks are under the trade's hash, the claim and the delivery are of those very locks;
- the filler is the one paid (pay-in: the payee of the customer's lock, and the locker on Bittensor; cash-out: the
  payer of its own lock, whose coldkey receives the customer's TAO or alpha), and the customer locked first;
- the outside lock (the one that paid the fee) is in the day, so a trade and its fee count on one day only, and
  both legs completed within `swap_settle_hours` after the day;
- the full fee was paid, the coin is one validators price, and the fill is within `swap_max_spread_bps` of the pool.
  On a chain whose trades also pay their filler a network fee (Tron's energy), the customer paid it on purpose: it is
  added back when the fill is judged, as the trade recorded it and never above the deployment's most for that kind of
  trade, and a trade there without a recorded fee scores nothing.

An entry that fails any check scores nothing, and each trade (its hash, and each of its two locks) counts once, so
a wrong list or a miner's addition can never pay a fake trade or one trade twice. A fill pays the miner whose
coldkey is the filler's mapped account (`blake2_256("evm:" ‖ address)`), on its UID registered at or before the
fill's Bittensor lock. No past-block state is read on the outside chains: a coin's price at its lock comes from the
feed's recorded rounds, read at the latest block. Past-block reads are Bittensor's only: the pool and the chain's
TAO/USD price at the customer's lock.

The work is bounded: every read has a deadline and a size limit (`evm.py`), a miner's additions stop being read
after `MAX_FAILED_ADDED` of them fail, and entries past the swap side's time budget are recorded as not read, so a
slow endpoint or a flood of junk entries can cost the swap pool, never the traders' day.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import struct
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
from bittensor.evm.addresses import h160_to_ss58
from eth_abi.abi import decode, encode
from eth_utils.crypto import keccak

from kokoah_subnet.mechanism.params import Params
from kokoah_subnet.mechanism.swap import SwapTrade

from .builder_feed import NotPublished
from .evm import ReadError, Reverted, Rpc, Unreachable

log = logging.getLogger("kokoah_subnet.validator")

NATIVE = "0x0000000000000000000000000000000000000000"
STABLE = frozenset({"USDC", "USDT", "DAI"})  # without a feed: 1 USD (the depeg risk is in section 17)
BITTENSOR = "bittensor"
ALPHA_PRECOMPILE = "0x0000000000000000000000000000000000000808"
GAMMA_PRECOMPILE = "0x0000000000000000000000000000000000000814"
# twox128("SubtensorModule") ++ twox128("TaoUsdPrice"): three little-endian u64s (accepted price in USD x 1e9 per
# TAO, the latest feed, the block it was fed at)
TAO_USD_KEY = "0x658faa385070e074c85bf6b568cf0555bea0656f32d46efc56c6d58db0c9a610"
LIST_VERSION = 1
MAX_LIST_TRADES = 20_000
MAX_DOC_BYTES = 16_000_000  # a list or additions document larger than this is not read
FETCH_ATTEMPTS = 3  # a list or additions fetch that fails (not a 404) is tried again, this many times in all
FETCH_PAUSE_S = 10.0
FETCH_TIMEOUT_S = 60.0  # the whole fetch of one document, each attempt
MAX_FAILED_ADDED = 3  # a miner's additions stop being read after this many of its entries fail their checks
MAX_ADDITION_TRADES = 20  # per signed addition
MAX_ADDITIONS = 5  # per hotkey and day: the earliest signed count
ENTRY_KEYS = ("id", "filler", "chain", "lock_tx", "claim_tx", "bittensor_lock_tx", "bittensor_deliver_tx")
NETWORK_FEE = "network_fee"  # optional, after the seven: a trade's network fee on a chain with one (Tron)
LATE_CLAIM = "late_claim"  # optional, last, only ever true and only in the list: the filler claimed late
LATE_CLAIM_REASON = "late claim: the filler claimed after its time once the customer's secret was out"
NETWORK_FEE_RE = re.compile(r"[0-9]{1,30}")  # whole base units of the trade's coin (matched whole)
CHAIN_RE = re.compile(r"[a-z0-9_-]{1,32}")  # each pattern is matched whole (fullmatch)
MAX_FEED_PHASES = 4  # a feed's current phase and up to three before it
HASH_RE = re.compile(r"0x[0-9a-f]{64}")
ADDRESS_RE = re.compile(r"0x[0-9a-f]{40}")
# the chain a validator's node serves, by its genesis block, for a validator that runs on an endpoint URL
GENESIS = {
    "0x2f0555cc76fc2840a25a6ea3b9637146806f1f44b090c175ffde2a7e5ab36c03": "finney",
    "0x8f9cf856bf558a14440e75569c9e58594757048d7b3a84b5d25f6bd978263105": "test",
}


def _topic(signature: str) -> str:
    return "0x" + keccak(text=signature).hex()


ESCROW_LOCKED = _topic("Locked(bytes32,address,address,address,uint128,uint64,bytes32)")
ESCROW_CLAIMED = _topic("Claimed(bytes32,address,uint128,uint128,bytes32,bytes32)")
PAYIN_LOCKED = _topic("Locked(bytes32,address,uint8,uint16,bytes32,uint64,uint64)")
PAYIN_DELIVERED = _topic("Delivered(bytes32,uint64,bool)")
PAYIN_PAID_IN_TAO = _topic("PaidInTao(bytes32)")  # an alpha lock paid in TAO: its subnet is gone
PAYIN_KINDS = {1: "tao_to_gamma", 2: "alpha_to_gamma", 3: "alpha", 4: "tao"}
LOCK_STRUCT = (
    "uint8", "uint8", "uint16", "address", "uint64", "uint64", "uint64", "uint64", "uint64",
    "bytes32", "bytes32", "bytes32", "bytes32", "uint64",
)  # fmt: skip


def selector(signature: str) -> str:
    return keccak(text=signature)[:4].hex()


def calldata(signature: str, types: Sequence[str], args: Sequence[Any]) -> str:
    return "0x" + selector(signature) + encode(list(types), list(args)).hex()


# --- the deployment (agreed by all validators: in the repo) -----------------------------------------------------


@dataclass(frozen=True)
class Token:
    symbol: str
    decimals: int


@dataclass(frozen=True)
class OutsideChain:
    name: str
    chain_id: int
    rpc: tuple[str, ...]
    escrow: str  # HashEscrow, lowercase
    deployed_block: int
    tokens: Mapping[str, Token]  # token address (lowercase; NATIVE for the chain's coin) -> the scored coin
    feeds: Mapping[str, str] = field(default_factory=dict)  # coin symbol -> Chainlink-style USD feed
    price_max_age_s: int = 3600  # a feed round older than this at the lock: no price, the trade is not scored
    feed_max_age_s: Mapping[str, int] = field(default_factory=dict)  # coin symbol -> its own feed's limit
    # a chain whose trades also pay their filler a network fee (Tron's energy): the most added back, in USD, per kind
    # of trade ("pay_in", "cash_out"); empty: none
    network_fee_max_usd: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class SwapDeployment:
    list_url: str  # Kokoah Swap's daily list, with `{day}`
    additions_url: str  # the subnet service's signed additions, with `{day}`
    bittensor_rpc: tuple[str, ...]  # Bittensor's EVM and state, an archive node: past blocks are read
    pay_in: str  # HashPayIn on Bittensor's EVM, lowercase
    pay_in_block: int
    chains: Mapping[str, OutsideChain]
    tao_price_max_age_blocks: int = 300  # the chain's TAO/USD fed longer ago than this: no price
    bittensor_chain_id: int | None = None  # checked against each Bittensor endpoint when given


def _addr(value: Any, what: str) -> str:
    text = str(value).lower()
    if not ADDRESS_RE.fullmatch(text):
        raise ValueError(f"{what}: not an address: {value!r}")
    return text


def _urls(value: Any, what: str) -> tuple[str, ...]:
    urls = (value,) if isinstance(value, str) else tuple(str(u) for u in value)
    if not urls or not all(u.startswith(("https://", "http://")) for u in urls):
        raise ValueError(f"{what}: give one or more http(s) endpoints")
    return urls


def _template(value: Any, what: str, required: bool = True) -> str:
    """A URL with `{day}`, which every validator fills the same way."""
    text = str(value or "")
    if not text and not required:
        return ""
    try:
        filled = text.format(day="2000-01-01")
    except (KeyError, IndexError, ValueError) as exc:
        raise ValueError(f"{what}: not a URL template with {{day}}: {exc}") from None
    if "{day}" not in text or not filled.startswith(("https://", "http://")):
        raise ValueError(f"{what}: give an http(s) URL with {{day}}")
    return text


def parse_deployment(raw: Mapping[str, Any]) -> SwapDeployment:
    chains: dict[str, OutsideChain] = {}
    for name, c in raw["chains"].items():
        if not CHAIN_RE.fullmatch(name):
            raise ValueError(f"{name!r}: a chain name is lowercase letters, digits, - and _")
        feeds: dict[str, str] = {}
        feed_age: dict[str, int] = {}
        for sym, f in c.get("feeds", {}).items():
            if isinstance(f, Mapping):  # {"address": ..., "max_age_s": ...}: a feed with its own heartbeat
                feeds[str(sym)] = _addr(f["address"], f"{name} feed")
                if "max_age_s" in f:
                    feed_age[str(sym)] = int(f["max_age_s"])
            else:
                feeds[str(sym)] = _addr(f, f"{name} feed")
        tokens = {
            _addr(a, f"{name} token"): Token(str(t["symbol"]), int(t["decimals"])) for a, t in c["tokens"].items()
        }
        raw_max = c.get("network_fee_max_usd") or {}
        amounts = raw_max.values() if isinstance(raw_max, Mapping) else ()
        if raw_max and (
            not isinstance(raw_max, Mapping)
            or set(raw_max) != {"pay_in", "cash_out"}
            or not all(isinstance(v, int | float) and not isinstance(v, bool) and 0 <= v < 1e6 for v in amounts)
        ):
            raise ValueError(f"{name} network_fee_max_usd: give pay_in and cash_out, each a USD amount")
        fee_max = {str(k): float(v) for k, v in raw_max.items()}
        chains[name] = OutsideChain(
            name=name,
            chain_id=int(c["chain_id"]),
            rpc=_urls(c["rpc"], f"{name} rpc"),
            escrow=_addr(c["escrow"], f"{name} escrow"),
            deployed_block=int(c.get("deployed_block", 0)),
            tokens=tokens,
            feeds=feeds,
            price_max_age_s=int(c.get("price_max_age_s", 3600)),
            feed_max_age_s=feed_age,
            network_fee_max_usd=fee_max,
        )
    bt = raw["bittensor"]
    return SwapDeployment(
        list_url=_template(raw["list_url"], "list_url"),
        additions_url=_template(raw.get("additions_url"), "additions_url", required=False),
        bittensor_rpc=_urls(bt["rpc"], "bittensor rpc"),
        pay_in=_addr(bt["pay_in"], "bittensor pay_in"),
        pay_in_block=int(bt.get("deployed_block", 0)),
        chains=chains,
        tao_price_max_age_blocks=int(bt.get("price_max_age_blocks", 300)),
        bittensor_chain_id=int(bt["chain_id"]) if bt.get("chain_id") is not None else None,
    )


DEPLOYMENTS_FILE = Path(__file__).with_name("swap_deployments.json")


def deployment_for(network: str, path: str | Path | None = None) -> SwapDeployment | None:
    """The network's deployment: from `path` when given (a test deployment), else the repo's file. None: Kokoah Swap
    is not deployed there, and no trade can score."""
    raw = json.loads(Path(path or DEPLOYMENTS_FILE).read_text())
    entry = raw.get(network) if path is None or network in raw else raw
    return parse_deployment(entry) if entry else None


# --- the entries ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    """A trade as a list or a miner names it: nothing here is trusted until the chains confirm it."""

    trade_id: str  # the hash both locks share
    filler: str
    chain: str
    lock_tx: str  # the customer's or the filler's lock on the outside chain
    claim_tx: str
    bittensor_lock_tx: str
    bittensor_deliver_tx: str
    source: str = "list"  # "list", or "miner <hotkey>"
    network_fee: int | None = None  # on a chain with one (Tron): what the trade paid its filler, in the coin's units
    late_claim: bool = False  # the list says the filler claimed late: the trade scores nothing, whoever names it

    def as_dict(self) -> dict[str, str]:
        out = {
            "id": self.trade_id,
            "filler": self.filler,
            "chain": self.chain,
            "lock_tx": self.lock_tx,
            "claim_tx": self.claim_tx,
            "bittensor_lock_tx": self.bittensor_lock_tx,
            "bittensor_deliver_tx": self.bittensor_deliver_tx,
        }
        if self.network_fee is not None:
            out[NETWORK_FEE] = str(self.network_fee)
        if self.late_claim:
            out[LATE_CLAIM] = "true"  # as text, as every value here (the list's own JSON has true)
        return out


def parse_entry(raw: Any, source: str) -> Entry:
    if not isinstance(raw, dict):
        raise ValueError("an entry is an object")
    fields = {k: str(raw.get(k, "")).lower() for k in ("id", "filler", "lock_tx", "claim_tx")}
    fields |= {k: str(raw.get(k, "")).lower() for k in ("bittensor_lock_tx", "bittensor_deliver_tx")}
    for k in ("id", "lock_tx", "claim_tx", "bittensor_lock_tx", "bittensor_deliver_tx"):
        if not HASH_RE.fullmatch(fields[k]):
            raise ValueError(f"{k} is not a 32-byte hex value")
    if not ADDRESS_RE.fullmatch(fields["filler"]):
        raise ValueError("filler is not an address")
    if not CHAIN_RE.fullmatch(str(raw.get("chain", ""))):
        raise ValueError("chain is not a chain name")
    fee = raw.get(NETWORK_FEE)
    if fee is not None and (isinstance(fee, bool) or not NETWORK_FEE_RE.fullmatch(str(fee))):
        raise ValueError("network_fee is not a whole number of the coin's base units")
    if LATE_CLAIM in raw and (source != "list" or raw[LATE_CLAIM] is not True):
        raise ValueError("late_claim is only in the list, and only ever true")
    return Entry(
        trade_id=fields["id"],
        filler=fields["filler"],
        chain=str(raw.get("chain", "")),
        lock_tx=fields["lock_tx"],
        claim_tx=fields["claim_tx"],
        bittensor_lock_tx=fields["bittensor_lock_tx"],
        bittensor_deliver_tx=fields["bittensor_deliver_tx"],
        source=source,
        network_fee=int(str(fee)) if fee is not None else None,
        late_claim=raw.get(LATE_CLAIM) is True,
    )


def parse_list(doc: Any, day: str) -> tuple[list[Entry], list[str]]:
    """The day's list (format `LIST_VERSION`): its entries, and why any were dropped."""
    if not isinstance(doc, dict) or doc.get("version") != LIST_VERSION or doc.get("day") != day:
        raise ValueError(f"not a version {LIST_VERSION} list of {day}")
    trades = doc.get("trades")
    if not isinstance(trades, list) or len(trades) > MAX_LIST_TRADES:
        raise ValueError("the list's trades are missing or too many")
    entries, dropped = [], []
    for i, raw in enumerate(trades):
        try:
            entries.append(parse_entry(raw, "list"))
        except ValueError as exc:
            dropped.append(f"list entry {i}: {exc}")
    return entries, dropped


def addition_message(day: str, hotkey: str, trades: Sequence[Mapping[str, Any]], time_ms: int) -> str:
    """The text a miner's hotkey signs to add trades to a day (section 17)."""
    digest = hashlib.sha256(json.dumps(list(trades), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return f"kokoah-swap-add-1 day={day} trades={digest} hotkey={hotkey} time={time_ms}"


def default_verifier(message: str, signature: str, hotkey: str) -> bool:
    from bittensor.wallets import verify_message

    try:
        return bool(verify_message(message, signature, hotkey))
    except Exception:  # noqa: BLE001 - a malformed key or signature is simply not signed
        return False


def parse_additions(
    doc: Any,
    day: str,
    registered: Mapping[str, str],
    cutoff_ms: int,
    verify: Any = default_verifier,
    same_seat: Mapping[str, str] | None = None,
) -> tuple[list[Entry], list[str]]:
    """The miners' additions to `day` the subnet's service published, keeping only those the hotkey itself signed,
    while registered (`registered`: hotkey -> its coldkey at the day's end), by the cutoff; the earliest
    `MAX_ADDITIONS` per hotkey, and of each only the signer's own fills (the filler's mapped account is the hotkey's
    coldkey). The service cannot make one up. `same_seat`: a hotkey a seat moved to since -> the day's hotkey, which
    share one cap."""
    if not isinstance(doc, dict) or not isinstance(doc.get("additions"), list):
        raise ValueError("not a list of additions")
    known = dict(registered)
    signed: list[tuple[int, str, list[Any]]] = []
    dropped: list[str] = []
    messages: set[str] = set()
    for i, a in enumerate(doc["additions"]):
        try:
            hotkey, time_ms, trades = str(a["hotkey"]), int(a["time_ms"]), a["trades"]
            if a.get("day") != day or not isinstance(trades, list) or not 0 < len(trades) <= MAX_ADDITION_TRADES:
                raise ValueError("wrong day or trades")
            if hotkey not in known:
                raise ValueError("hotkey not registered")
            if time_ms > cutoff_ms:
                raise ValueError("signed after the day closed")
            message = addition_message(day, hotkey, trades, time_ms)
            if message in messages:  # the same signed addition again (a signature has several spellings)
                raise ValueError("a repeat of an earlier addition")
            if not verify(message, str(a["signature"]), hotkey):
                raise ValueError("not signed by the hotkey")
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
            dropped.append(f"addition {i}: {type(exc).__name__ if isinstance(exc, RecursionError) else exc}")
            continue
        messages.add(message)
        signed.append((time_ms, hotkey, trades))
    entries: list[Entry] = []
    count: dict[str, int] = {}
    for _, hotkey, trades in sorted(signed, key=lambda s: (s[0], s[1])):
        seat = (same_seat or {}).get(hotkey, hotkey)
        count[seat] = count.get(seat, 0) + 1
        if count[seat] > MAX_ADDITIONS:
            dropped.append(f"addition by {hotkey}: more than {MAX_ADDITIONS} in a day")
            continue
        for j, raw in enumerate(trades):
            try:
                entry = parse_entry(raw, f"miner {hotkey}")
                if h160_to_ss58(entry.filler) != known[hotkey]:
                    raise ValueError("not a fill of the signer's own coldkey")
                entries.append(entry)
            except ValueError as exc:
                dropped.append(f"addition by {hotkey}, trade {j}: {exc}")
    return entries, dropped


# --- the chains ---------------------------------------------------------------------------------------------------


class Reader(Protocol):
    """What the checks read (`ChainReader`, or recorded fixtures in tests)."""

    async def receipt(self, chain: str, tx: str) -> dict[str, Any] | None: ...
    async def block(self, chain: str, number: int | str) -> dict[str, Any]: ...
    async def call(self, chain: str, to: str, data: str, block: int | str = "latest") -> str: ...
    async def tao_usd(self, block: int) -> tuple[int, int] | None: ...


DOWN_AFTER = 3  # reads in a row without any answer from a chain before it is not asked again for a while
DOWN_FOR_S = 1800.0  # how long a chain that stopped answering is not asked (asking it costs minutes of retries)
CACHE_ITEMS = 5_000  # answers kept for the run (the oldest dropped first: a dropped one is only read again)


class ChainReader:
    """Reads over each chain's endpoints (`evm.Rpc`), each answer kept for the run."""

    def __init__(self, dep: SwapDeployment, http: httpx.AsyncClient | None = None, min_interval_s: float = 0.25):
        self.rpcs = {
            name: Rpc(name, c.rpc, http, min_interval_s, chain_id=c.chain_id) for name, c in dep.chains.items()
        }
        self.rpcs[BITTENSOR] = Rpc(BITTENSOR, dep.bittensor_rpc, http, min_interval_s, chain_id=dep.bittensor_chain_id)
        # the contract whose events a receipt is read for, by chain: a kept receipt keeps only those logs
        self._contracts = {name: c.escrow for name, c in dep.chains.items()} | {BITTENSOR: dep.pay_in}
        self._cache: dict[tuple[Any, ...], Any] = {}
        self.down: dict[str, str] = {}  # a chain whose endpoints stopped answering: not asked for `DOWN_FOR_S`
        self._down_at: dict[str, float] = {}
        self._silent: dict[str, int] = {}  # reads in a row that no endpoint of the chain answered

    def _keep(self, key: tuple[Any, ...], value: Any) -> None:
        self._cache[key] = value
        while len(self._cache) > CACHE_ITEMS:
            del self._cache[next(iter(self._cache))]

    def forget_down(self) -> None:
        """Ask every chain again (the end of a run re-reads what could not be read)."""
        self.down.clear()
        self._silent.clear()

    async def aclose(self) -> None:
        for r in self.rpcs.values():
            await r.aclose()

    def _rpc(self, chain: str) -> Rpc:
        if chain not in self.rpcs:
            raise ValueError(f"unknown chain {chain}")
        return self.rpcs[chain]

    async def _call(self, chain: str, method: str, params: list[Any], **kw: Any) -> Any:
        """One read of `chain`, or ReadError at once when the chain stopped answering earlier in this run: after
        `DOWN_AFTER` reads in a row that no endpoint answered at all (a limit or an error answer never counts), so an
        outage costs a few reads' retries, not every entry's."""
        rpc = self._rpc(chain)
        if chain in self.down and time.monotonic() - self._down_at.get(chain, 0.0) < DOWN_FOR_S:
            raise ReadError(f"{chain} unreachable in this run: {self.down[chain][:200]}")
        self.down.pop(chain, None)
        try:
            out = await rpc.call(method, params, **kw)
        except Unreachable as exc:
            self._silent[chain] = self._silent.get(chain, 0) + 1
            if self._silent[chain] >= DOWN_AFTER:
                self.down[chain] = str(exc)
                self._down_at[chain] = time.monotonic()
            raise
        except Exception:  # an answer, even a refusal (Reverted) or a limit: the chain is there
            self._silent[chain] = 0
            raise
        self._silent[chain] = 0
        return out

    async def receipt(self, chain: str, tx: str) -> dict[str, Any] | None:
        key = ("receipt", chain, tx)
        if key not in self._cache:
            r = await self._call(chain, "eth_getTransactionReceipt", [tx], confirm_null=True, valid=_receipt_ok)
            if r is None:
                return None  # not kept: it may still come
            contract = self._contracts.get(chain, "")
            r = {k: r[k] for k in ("status", "blockNumber", "blockHash", "transactionHash") if k in r} | {
                "logs": [lg for lg in r["logs"] if str(lg.get("address", "")).lower() == contract]
            }  # only what the checks read
            self._keep(key, r)
        return self._cache[key]  # type: ignore[no-any-return]

    async def block(self, chain: str, number: int | str) -> dict[str, Any]:
        tag = hex(number) if isinstance(number, int) else number
        key = ("block", chain, tag)
        if isinstance(number, int) and key in self._cache:
            return self._cache[key]  # type: ignore[no-any-return]
        b = await self._call(chain, "eth_getBlockByNumber", [tag, False], valid=_block_ok)
        if not isinstance(b, dict):
            raise ReadError(f"{chain}: no block {number}")
        if isinstance(number, int):
            self._keep(key, b)
        return b

    async def call(self, chain: str, to: str, data: str, block: int | str = "latest") -> str:
        tag = hex(block) if isinstance(block, int) else block
        key = ("call", chain, to, data, tag)
        if isinstance(block, int) and key in self._cache:
            return self._cache[key]  # type: ignore[no-any-return]
        out = await self._call(chain, "eth_call", [{"to": to, "data": data}, tag])
        if not isinstance(out, str):
            raise ReadError(f"{chain}: eth_call to {to} gave no data")
        if isinstance(block, int):
            self._keep(key, out)
        return out

    async def tao_usd(self, block: int) -> tuple[int, int] | None:
        """The chain's accepted TAO/USD at `block` (USD x 1e9 per TAO) and the block it was fed at; None: never."""
        key = ("tao_usd", block)
        if key not in self._cache:
            block_hash = await self._call(BITTENSOR, "chain_getBlockHash", [block])
            if not block_hash:
                raise ReadError(f"bittensor: no hash for block {block}")
            raw = await self._call(BITTENSOR, "state_getStorage", [TAO_USD_KEY, block_hash])
            try:
                value = bytes.fromhex(str(raw)[2:]) if raw else b""
            except ValueError as exc:
                raise ReadError(f"bittensor: a malformed TAO/USD value at block {block}") from exc
            if len(value) < 24:
                self._keep(key, None)  # never fed (or another layout): no price
            else:
                accepted, _feed, fed_at = struct.unpack("<QQQ", value[:24])
                self._keep(key, (accepted, fed_at) if accepted else None)
        return self._cache[key]  # type: ignore[no-any-return]


def _receipt_ok(r: Any) -> bool:
    logs = r.get("logs") if isinstance(r, dict) else None
    return (
        isinstance(logs, list)
        and all(k in r for k in ("status", "blockNumber", "blockHash"))
        and all(isinstance(lg, dict) and isinstance(lg.get("topics"), list) and "data" in lg for lg in logs)
    )


def _block_ok(b: Any) -> bool:
    return isinstance(b, dict) and all(k in b for k in ("number", "timestamp", "hash", "transactions"))


def _int(value: Any) -> int:
    return int(value, 16) if isinstance(value, str) else int(value)


def _events(receipt: Mapping[str, Any], address: str, topic: str) -> list[dict[str, Any]]:
    return [
        lg
        for lg in receipt.get("logs", [])
        if str(lg.get("address", "")).lower() == address and lg.get("topics") and str(lg["topics"][0]).lower() == topic
    ]


def _data(lg: Mapping[str, Any]) -> bytes:
    return bytes.fromhex(str(lg["data"])[2:])


def _topic_addr(t: str) -> str:
    return "0x" + str(t)[-40:].lower()


class Unscored(ValueError):
    """A check failed: the entry scores nothing, for this reason."""


@dataclass
class Leg:
    chain: str
    block: int
    ts: int


async def _final_leg(
    reader: Reader, chain: str, tx: str, what: str, finalized: dict[str, tuple[int, int]], settle_s: int
) -> tuple[Any, Leg]:
    """A leg's receipt and its final block. `finalized`: each chain's final block and its time, read once; `settle_s`:
    the last second a leg may complete in."""
    r = await reader.receipt(chain, tx)
    if chain not in finalized:
        head = await reader.block(chain, "finalized")
        finalized[chain] = _int(head["number"]), _int(head["timestamp"])
    final, final_ts = finalized[chain]
    if r is None:
        if final_ts <= settle_s:  # endpoints that stand still: the transaction may be in blocks they do not have
            raise ReadError(f"{what}: not found, and {chain}'s final block {final} is not past the settlement window")
        raise Unscored(f"{what}: no such transaction on {chain}")
    if _int(r.get("status", "0x0")) != 1:
        raise Unscored(f"{what}: the transaction failed")
    block = _int(r["blockNumber"])
    if block > final:
        raise ReadError(f"{what}: block {block} on {chain} is not final yet")
    b = await reader.block(chain, block)
    in_block = {str(t).lower() for t in b.get("transactions", []) if isinstance(t, str)}
    if str(b.get("hash", "")).lower() != str(r.get("blockHash", "")).lower() or tx.lower() not in in_block:
        raise Unscored(f"{what}: not in the final block {block} on {chain}")
    return r, Leg(chain, block, _int(b["timestamp"]))


async def bittensor_block_at(reader: Reader, ts: int, near: int, near_ts: int) -> int:
    """The last Bittensor block stamped at or before `ts`, read over the deployment's Bittensor EVM endpoints."""

    async def stamp(n: int) -> int:
        return _int((await reader.block(BITTENSOR, n))["timestamp"])

    return await block_at(stamp, ts, near, near_ts)


async def block_at(stamp: Callable[[int], Awaitable[int]], ts: int, near: int, near_ts: int) -> int:
    """The last block stamped at or before `ts` (`stamp`: a block's time in seconds), from a known block `near`:
    bracketed with a first guess at 12 s a block, widened by doubling, then halved (block times only grow, so every
    validator finds the same)."""
    if near_ts <= ts:
        lo, step = near, 1
        hi = near + step
        while await stamp(hi) <= ts:
            lo, step = hi, step * 2
            hi = near + step
            if step > 1 << 24:
                raise ReadError(f"no block found for time {ts}")
    else:
        hi, step = near, max(1, (near_ts - ts) // 12)
        lo = max(1, near - step)
        while lo > 1 and await stamp(lo) > ts:
            hi, step = lo, step * 2
            lo = max(1, near - step)
        if await stamp(lo) > ts:
            raise ReadError(f"no block at or before time {ts}")
    while hi - lo > 1:  # stamp(lo) <= ts < stamp(hi)
        mid = (lo + hi) // 2
        if await stamp(mid) <= ts:
            lo = mid
        else:
            hi = mid
    return lo


class FeedPrices:
    """A coin's USD price at a time from a Chainlink-style feed's recorded rounds, read at the latest block (no
    past-block state): the round in force at that time, found by its round ids within the feed's current phase."""

    def __init__(self, reader: Reader) -> None:
        self.reader = reader
        self._rounds: dict[tuple[str, str, int], tuple[int, int] | None] = {}
        self._latest: dict[tuple[str, str], tuple[int, int]] = {}

    async def _round(self, chain: str, feed: str, round_id: int) -> tuple[int, int] | None:
        """(answer, updatedAt) of a round, None when it does not exist."""
        key = (chain, feed, round_id)
        if key not in self._rounds:
            try:
                out = await self.reader.call(
                    chain, feed, calldata("getRoundData(uint80)", ["uint80"], [round_id]), "latest"
                )
                _, answer, _, updated, _ = decode(["uint80", "int256", "uint256", "uint256", "uint80"], _hex(out))
                self._rounds[key] = (int(answer), int(updated)) if updated else None
            except (Reverted, ValueError):
                self._rounds[key] = None
        return self._rounds[key]

    async def _head(self, chain: str, feed: str) -> tuple[int, int]:
        """(the latest round id, the feed's decimals)."""
        key = (chain, feed)
        if key not in self._latest:
            out = await self.reader.call(chain, feed, calldata("latestRoundData()", [], []), "latest")
            round_id = int(decode(["uint80", "int256", "uint256", "uint256", "uint80"], _hex(out))[0])
            dec = int(decode(["uint8"], _hex(await self.reader.call(chain, feed, calldata("decimals()", [], []))))[0])
            self._latest[key] = (round_id, dec)
        return self._latest[key]

    async def phase(self, chain: str, feed: str) -> int:
        """The feed's current phase (its aggregator): the one a past price is looked for in first."""
        return (await self._head(chain, feed))[0] >> 64

    async def _last_round(self, chain: str, feed: str, phase: int) -> int:
        """The last round of an earlier phase (its rounds run from 1 without gaps); 0: none."""
        hi = 1
        while await self._round(chain, feed, (phase << 64) | hi) is not None:
            hi *= 2
            if hi > 1 << 40:
                raise Unscored("a price feed phase without an end")
        lo = hi // 2  # exists (0: not even round 1)
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if await self._round(chain, feed, (phase << 64) | mid) is not None:
                lo = mid
            else:
                hi = mid
        return lo

    async def usd_at(self, chain: str, feed: str, ts: int, max_age_s: int) -> float | None:
        latest, dec = await self._head(chain, feed)
        phase, top = latest >> 64, latest & ((1 << 64) - 1)
        for _ in range(MAX_FEED_PHASES):  # the phase in force at `ts`: the current one, or one before it
            first = await self._round(chain, feed, (phase << 64) | 1) if top >= 1 else None
            if first is not None and first[1] <= ts:
                break
            phase -= 1
            if phase < 1:
                return None
            top = await self._last_round(chain, feed, phase)
        else:
            return None  # older than the phases looked at: unknown
        lo, hi = 1, top
        while lo < hi:  # the last round updated at or before `ts`
            mid = (lo + hi + 1) // 2
            r = await self._round(chain, feed, (phase << 64) | mid)
            if r is not None and r[1] <= ts:
                lo = mid
            else:
                hi = mid - 1
        found = await self._round(chain, feed, (phase << 64) | lo)
        if found is None or found[0] <= 0 or ts - found[1] > max_age_s:
            return None
        return found[0] / 10.0**dec


def _hex(value: str) -> bytes:
    return bytes.fromhex(value[2:] if value.startswith("0x") else value)


@dataclass
class Checked:
    entry: Entry
    trade: SwapTrade
    detail: dict[str, Any]
    ids: tuple[str, str, str] = ("", "", "")  # (hash, outside lock id, Bittensor lock id) once verified


@dataclass(frozen=True)
class MinerSeat:
    uid: int
    hotkey: str
    coldkey: str
    registered_block: int


def hotkey_moves(day_end: Sequence[MinerSeat], current: Sequence[MinerSeat]) -> dict[str, str]:
    """Hotkeys swapped since a day ended: the same UID, coldkey and registration under a new hotkey (old -> new)."""
    now_at = {x.uid: x for x in current}
    out: dict[str, str] = {}
    for seat in day_end:
        cur = now_at.get(seat.uid)
        if (
            cur is not None
            and cur.hotkey != seat.hotkey
            and cur.coldkey == seat.coldkey
            and seat.registered_block
            and cur.registered_block == seat.registered_block
        ):
            out[seat.hotkey] = cur.hotkey
    return out


def seat_for(filler: str, at_block: int, seats: Iterable[MinerSeat]) -> MinerSeat | None:
    """The UID a fill pays: the filler's coldkey's, registered at or before the fill (the earliest such, then the
    lowest UID). A seat registered after the fill, or owned by another coldkey, is never paid for it."""
    coldkey = h160_to_ss58(filler)
    mine = [s for s in seats if s.coldkey == coldkey and 0 < s.registered_block <= at_block]
    return min(mine, key=lambda s: (s.registered_block, s.uid)) if mine else None


class Checker:
    """Checks a day's entries (section 17)."""

    def __init__(self, dep: SwapDeployment, reader: Reader, params: Params, day: str) -> None:
        self.dep, self.reader, self.params, self.day = dep, reader, params, day
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()
        self.start_s, self.end_s = int(start), int(start) + 86_400
        self.settle_s = self.end_s + int(params.swap_settle_hours * 3600)
        self.finalized: dict[str, tuple[int, int]] = {}
        self.feeds = FeedPrices(reader)

    async def coin_usd(self, chain: OutsideChain, token: Token, ts: int) -> float | None:
        feed = chain.feeds.get(token.symbol)
        if feed is None:
            return 1.0 if token.symbol in STABLE else None
        return await self.feeds.usd_at(
            chain.name, feed, ts, chain.feed_max_age_s.get(token.symbol, chain.price_max_age_s)
        )

    async def tao_usd(self, block: int) -> float | None:
        got = await self.reader.tao_usd(block)
        if got is None or block - got[1] > self.dep.tao_price_max_age_blocks:
            return None
        return got[0] / 1e9

    async def sim(self, signature: str, to: str, out: Sequence[str], args: Sequence[int], block: int) -> Any:
        data = calldata(signature, ["uint16", "uint64"], args)
        return decode(list(out), _hex(await self.reader.call(BITTENSOR, to, data, block)))

    async def check(self, e: Entry, seats: Sequence[MinerSeat]) -> Checked:
        detail: dict[str, Any] = {"source": e.source, **e.as_dict()}
        try:
            return await self._check(e, seats, detail)
        except ReadError:
            raise
        except Exception as exc:  # noqa: BLE001 - the chains' answers fail a check (or cannot be decoded): no score
            reason = str(exc) if isinstance(exc, Unscored) else f"{type(exc).__name__}: {exc}"[:300]
            detail["reason"] = reason
            return Checked(e, _zero(e, reason), detail)

    async def _check(self, e: Entry, seats: Sequence[MinerSeat], detail: dict[str, Any]) -> Checked:
        p = self.params
        chain = self.dep.chains.get(e.chain)
        if chain is None:
            raise Unscored(f"{e.chain!r} is not a swap chain")

        async def leg(on: str, tx: str, what: str) -> tuple[Any, Leg]:
            return await _final_leg(self.reader, on, tx, what, self.finalized, self.settle_s)

        lock_r, lock = await leg(e.chain, e.lock_tx, "outside lock")
        claim_r, claim = await leg(e.chain, e.claim_tx, "outside claim")
        bt_r, bt = await leg(BITTENSOR, e.bittensor_lock_tx, "Bittensor lock")
        dl_r, dl = await leg(BITTENSOR, e.bittensor_deliver_tx, "Bittensor delivery")
        # the outside lock under the trade's hash, and its claim
        locks = [
            lg
            for lg in _events(lock_r, chain.escrow, ESCROW_LOCKED)
            if "0x" + decode(["address", "uint128", "uint64", "bytes32"], _data(lg))[3].hex() == e.trade_id
        ]
        if len(locks) != 1:
            raise Unscored("the outside lock is not one HashEscrow lock under the trade's hash")
        lg = locks[0]
        out_id = str(lg["topics"][1]).lower()
        payer, payee = _topic_addr(lg["topics"][2]), _topic_addr(lg["topics"][3])
        token_addr, amount, out_deadline, _ = decode(["address", "uint128", "uint64", "bytes32"], _data(lg))
        claims = [c for c in _events(claim_r, chain.escrow, ESCROW_CLAIMED) if str(c["topics"][1]).lower() == out_id]
        if len(claims) != 1:
            raise Unscored("the claim is not of the outside lock (refunded or open)")
        to_payee, fee = decode(["uint128", "uint128", "bytes32", "bytes32"], _data(claims[0]))[:2]
        # the Bittensor lock under the same hash, and its delivery
        bt_locks = [
            x
            for x in _events(bt_r, self.dep.pay_in, PAYIN_LOCKED)
            if "0x" + decode(["uint8", "uint16", "bytes32", "uint64", "uint64"], _data(x))[2].hex() == e.trade_id
        ]
        if len(bt_locks) != 1:
            raise Unscored("the Bittensor lock is not one HashPayIn lock under the trade's hash")
        bt_id = str(bt_locks[0]["topics"][1]).lower()
        locker = _topic_addr(bt_locks[0]["topics"][2])
        kind_n, netuid, _, bt_amount, bt_deadline = decode(
            ["uint8", "uint16", "bytes32", "uint64", "uint64"], _data(bt_locks[0])
        )
        kind = PAYIN_KINDS.get(int(kind_n))
        delivered = [d for d in _events(dl_r, self.dep.pay_in, PAYIN_DELIVERED) if str(d["topics"][1]).lower() == bt_id]
        if kind is None or len(delivered) != 1:
            raise Unscored("the delivery is not of the Bittensor lock (refunded or open)")
        got_amount, plain = decode(["uint64", "bool"], _data(delivered[0]))
        paid_in_tao = any(
            str(x["topics"][1]).lower() == bt_id for x in _events(dl_r, self.dep.pay_in, PAYIN_PAID_IN_TAO)
        )
        detail.update(
            outside_lock_id=out_id, bittensor_lock_id=bt_id, kind_on_bittensor=kind, netuid=int(netuid),
            outside_block=lock.block, bittensor_block=bt.block, amount=str(amount), delivered=str(got_amount),
        )  # fmt: skip
        # the day and the settlement window: a trade belongs to the UTC day of its outside lock, the lock that pays the
        # fee, so one fee counts on one day only (each lock counts once in a day); its Bittensor lock may fall on
        # either side of midnight
        if not self.start_s <= lock.ts < self.end_s:
            raise Unscored("the outside lock is not in this day")
        if max(claim.ts, dl.ts) > self.settle_s:
            raise Unscored(f"a leg completed more than {p.swap_settle_hours:g} h after the day")
        # who filled, from the chains alone: in a pay-in the customer's outside lock pays the filler, who locks on
        # Bittensor; in a cash-out the customer's Bittensor lock pays the filler's coldkey, whose outside lock pays
        # the customer. When the addresses fit both (one address on both sides), the customer is whoever locked first
        recipient = (await self.bt_lock_keys(bt_id))[0]  # the coldkey the Bittensor lock delivers to
        pay_in = payee == locker
        cash_out = kind in ("alpha", "tao") and recipient == h160_to_ss58(payer)
        if pay_in and cash_out:
            if lock.ts != bt.ts:
                pay_in = lock.ts < bt.ts
            elif out_deadline != bt_deadline:
                # in the same second, the filler's lock is the one that runs longer: a filler always locks until
                # after the customer's deadline (the customer checks it), and sets that after seeing the customer's
                pay_in = bt_deadline > out_deadline
            else:
                raise Unscored("the two locks fit both roles in the same second: who filled is unknown")
            cash_out = not pay_in
        if not pay_in and not cash_out:
            raise Unscored("the two locks do not pay each other")
        filler = payee if pay_in else payer
        if e.filler != filler:
            raise Unscored("the filler is not the one paid in this trade")
        # the cheapest trade with oneself: the customer is the filler's own address or coldkey (a pay-in's payer and
        # the coldkey it receives at; a cash-out's Bittensor locker and the address it is paid at). One with a second
        # key still scores: the fee is the guard there, as every trade earns less than it pays
        if (payer == filler or recipient == h160_to_ss58(filler)) if pay_in else (filler in (payee, locker)):
            raise Unscored("the customer is the filler")
        trade_kind = "pay_in" if pay_in else "cash_out"
        seconds = bt.ts - lock.ts if pay_in else lock.ts - bt.ts
        if seconds < 0:
            raise Unscored("the filler locked before the customer")
        # the coin and its price at the lock; the fee
        token = chain.tokens.get(str(token_addr).lower())
        if token is None:
            raise Unscored("a coin that is not scored")
        if token.symbol in chain.feeds:
            feed = chain.feeds[token.symbol]
            detail.update(feed=feed, feed_phase=await self.feeds.phase(chain.name, feed))
        price = await self.coin_usd(chain, token, lock.ts)
        if price is None:
            raise Unscored(f"no fresh {token.symbol} price at the lock")
        if to_payee + fee != amount or fee < amount * p.swap_fee_bps // 10_000:
            raise Unscored("the full fee was not paid")
        size = amount / 10**token.decimals * price
        net = 1 - p.swap_fee_bps / 1e4
        # a chain whose trades also pay their filler a network fee (Tron's energy): the customer paid it on purpose,
        # so it is added back when the fill is judged (a pay-in's money less it, a sale's payout with it), as the trade
        # recorded it and never above the deployment's most for that kind of trade
        network_fee_usd = 0.0
        if chain.network_fee_max_usd:
            if e.network_fee is None:
                raise Unscored(f"no network fee recorded for this {chain.name} trade")
            network_fee_usd = min(
                e.network_fee / 10**token.decimals * price, chain.network_fee_max_usd.get(trade_kind, 0.0)
            )
            detail["network_fee_usd"] = round(network_fee_usd, 6)
        # what the customer got against the pool after the fee
        if trade_kind == "pay_in":
            if paid_in_tao:  # the delivered amount is TAO, not the alpha the customer bought
                raise Unscored("the customer was paid TAO for alpha: its subnet is gone")
            ref_block = await bittensor_block_at(self.reader, lock.ts, bt.block, bt.ts)
            tao_usd = await self.tao_usd(ref_block)
            if tao_usd is None:
                raise Unscored("no fresh TAO/USD on Bittensor at the customer's lock")
            paid_usd = size * net - network_fee_usd
            if paid_usd <= 0:
                raise Unscored("the network fee is the whole trade")
            net_rao = int(paid_usd / tao_usd * 1e9)
            if kind == "tao" or (plain and kind == "tao_to_gamma"):
                ref = net_rao
            elif kind == "alpha" or (plain and kind == "alpha_to_gamma"):
                ref = int((await self.sim(*SIM_TAO_FOR_ALPHA, (int(netuid), net_rao), ref_block))[0])
            else:
                ref = int((await self.sim(*SIM_MINT_GAMMA, (int(netuid), net_rao), ref_block))[2])
            improvement = int(got_amount) / ref - 1 if ref > 0 else -1.0
        else:
            ref_block = bt.block
            tao_usd = await self.tao_usd(ref_block)
            if tao_usd is None:
                raise Unscored("no fresh TAO/USD on Bittensor at the customer's lock")
            rao = (
                int(bt_amount)
                if kind == "tao"
                else int((await self.sim(*SIM_ALPHA_FOR_TAO, (int(netuid), int(bt_amount)), ref_block))[0])
            )
            pool_usd = rao / 1e9 * tao_usd * net
            got_usd = to_payee / 10**token.decimals * price + network_fee_usd
            improvement = got_usd / pool_usd - 1 if pool_usd > 0 else -1.0
        seat = seat_for(e.filler, bt.block, seats)
        trade = SwapTrade(
            trade_id=e.trade_id,
            kind=trade_kind,
            filler=e.filler,
            hotkey=seat.hotkey if seat else None,
            size_usd=size,
            improvement=improvement,
            seconds=float(seconds),
            fee_paid=True,
        )
        detail.update(
            kind=trade_kind, coin=token.symbol, size_usd=round(size, 6), coin_usd=price, tao_usd=tao_usd,
            ref_block=ref_block, improvement=round(improvement, 6), seconds=seconds,
            uid=seat.uid if seat else None, hotkey=seat.hotkey if seat else None,
            reason=None if seat else "the filler is not a miner",
        )  # fmt: skip
        return Checked(e, trade, detail, (e.trade_id, out_id, bt_id))

    async def bt_lock_keys(self, bt_id: str) -> tuple[str, str]:
        """The Bittensor lock's recipient coldkey and Gamma hotkey (ss58), read at the latest block: a lock's keys
        never change."""
        from bittensor.evm.addresses import pubkey_to_ss58

        out = await self.reader.call(
            BITTENSOR, self.dep.pay_in, calldata("locks(bytes32)", ["bytes32"], [_hex(bt_id)]), "latest"
        )
        fields = decode(list(LOCK_STRUCT), _hex(out))
        return pubkey_to_ss58("0x" + fields[10].hex()), pubkey_to_ss58("0x" + fields[11].hex())


SIM_TAO_FOR_ALPHA = ("simSwapTaoForAlpha(uint16,uint64)", ALPHA_PRECOMPILE, ("uint256",))
SIM_ALPHA_FOR_TAO = ("simSwapAlphaForTao(uint16,uint64)", ALPHA_PRECOMPILE, ("uint256",))
SIM_MINT_GAMMA = ("simMintGamma(uint16,uint64)", GAMMA_PRECOMPILE, ("uint64", "uint64", "uint64"))


def _zero(e: Entry, reason: str) -> SwapTrade:
    return SwapTrade(e.trade_id, "", e.filler, None, 0.0, 0.0, 0.0, False, reason)


@dataclass
class SwapDay:
    """A day's swap side: every entry as checked, and what was dropped or could not be read."""

    trades: list[SwapTrade]
    details: list[dict[str, Any]]
    notes: list[str]
    errors: list[str]
    list_sha256: str = ""
    list_entries: int = 0
    additions: int = 0


EntryKey = tuple[tuple[str, str], ...]  # an entry's fields, whoever names it
CONFIRM_AFTER_S = 1_200.0  # a failed check read ahead is final once a read at least this much later fails alike


def _unreadable(c: Checked) -> bool:
    return c.trade.reason is not None and c.trade.reason.startswith("unreadable")


class ReadAhead:
    """A swap day's entries checked before its scoring hour, while its list is already out. Kept: a trade that passes
    (its blocks are final), and a failed check once a second read, `CONFIRM_AFTER_S` later or more, fails alike; never
    an entry that could not be read. Scoring takes what is kept as if read then and reads the rest: the result is the
    same with or without it, only sooner."""

    def __init__(self) -> None:
        self._made_with: Any = None
        self._final: dict[EntryKey, Checked] = {}
        self._failed: dict[EntryKey, tuple[str, float]] = {}  # why, and when first (`time.monotonic()`)

    def __len__(self) -> int:
        return len(self._final)

    async def use(self, checker: Checker, seats: Sequence[MinerSeat]) -> None:
        """Start over when anything the checks depend on is not what the kept ones were made with, and drop those
        priced under an earlier phase of their feed (a past price is looked for in the current phase first)."""
        made_with = (checker.day, checker.dep, checker.params, tuple(seats))
        if made_with != self._made_with:
            self._made_with = made_with
            self._final.clear()
            self._failed.clear()
        now: dict[tuple[str, str], int | None] = {}
        for key, c in list(self._final.items()):
            feed = (c.entry.chain, str(c.detail.get("feed", "")))
            if not feed[1]:
                continue
            if feed not in now:
                try:
                    now[feed] = await checker.feeds.phase(*feed)
                except Exception:  # noqa: BLE001 - no answer, or one that cannot be decoded: what is kept stands
                    now[feed] = None
            if now[feed] not in (None, c.detail["feed_phase"]):
                self._final.pop(key, None)

    def get(self, key: EntryKey, e: Entry) -> Checked | None:
        c = self._final.get(key)
        return Checked(e, c.trade, {**c.detail, "source": e.source}, c.ids) if c is not None else None

    def put(self, key: EntryKey, c: Checked) -> None:
        if _unreadable(c):
            return
        if c.trade.reason is not None:
            why, at = self._failed.get(key, ("", 0.0))
            if why != c.trade.reason:
                self._failed[key] = (c.trade.reason, time.monotonic())
                return
            if time.monotonic() - at < CONFIRM_AFTER_S:
                return
        self._failed.pop(key, None)
        self._final[key] = Checked(c.entry, c.trade, dict(c.detail), c.ids)


async def check_day(
    checker: Checker,
    entries: Sequence[Entry],
    seats: Sequence[MinerSeat],
    deadline: float | None = None,
    ahead: ReadAhead | None = None,
) -> tuple[list[SwapTrade], list[dict[str, Any]], list[str]]:
    """Every entry checked, then settled in order (the list's first, then the miners' additions): the first entry of
    a trade that passes the checks counts; a later one of the same trade, or of either of its locks, is recorded as
    already counted, and an exact repeat of an entry is not read again. An entry that cannot be read (after the
    endpoints' retries) is read once more at the end, then scores nothing and is recorded: the swap side never holds
    the day. The work is bounded: a miner's additions stop being read once `MAX_FAILED_ADDED` of them failed their
    checks, and entries left when `deadline` (`time.monotonic()`) passes are recorded as not read. A trade the list
    marks as a late claim scores nothing and is not read, wherever it is named: its list row, a copy or an addition.
    What `ahead` already holds is not read again, and is used even after `deadline`.

    The result is settled from the final answers, in entry order, after every read: a read that failed once and
    succeeded when read again gives exactly what it would have given at once, so every validator whose reads all
    succeed (in time) gets the same result."""
    keys = [tuple(sorted(e.as_dict().items())) for e in entries]
    if ahead is not None and entries:  # (without entries the seats are not read)
        await ahead.use(checker, seats)
    first: dict[EntryKey, int] = {}  # an entry's fields -> its first copy's index
    results: dict[int, Checked] = {}  # each first copy read, by index
    failed_by: dict[str, int] = {}  # a miner's added entries that failed their checks
    cap_reason = f"not read: {MAX_FAILED_ADDED} of this miner's added entries failed their checks"
    late_ids = {e.trade_id for e in entries if e.late_claim and e.source == "list"}  # closed, whoever names them

    def out_of_time() -> bool:
        return deadline is not None and time.monotonic() > deadline

    def failed(c: Checked) -> bool:  # an answer from the chains that fails a check, never a read that failed
        return c.trade.reason is not None and not _unreadable(c)

    def capped(e: Entry) -> bool:
        return e.source != "list" and failed_by.get(e.source, 0) >= MAX_FAILED_ADDED

    async def read(i: int) -> Checked:
        e = entries[i]
        try:
            c = await checker.check(e, seats)
        except ReadError as exc:
            c = Checked(e, _zero(e, f"unreadable: {exc}"), {"source": e.source, **e.as_dict()})
            c.detail["reason"] = c.trade.reason
        if ahead is not None:
            ahead.put(keys[i], c)
        return c

    # reading: a failed check is final, so the count of a miner's failures here never exceeds the settled one (an
    # entry not read here for the cap is capped when settled too)
    for i, e in enumerate(entries):
        if keys[i] in first:
            continue
        first[keys[i]] = i
        if e.trade_id in late_ids or capped(e):
            continue
        got = ahead.get(keys[i], e) if ahead is not None else None
        if got is None:
            if out_of_time():
                continue
            got = await read(i)
        results[i] = got
        if failed(got) and e.source != "list":
            failed_by[e.source] = failed_by.get(e.source, 0) + 1
    again = sorted(i for i, c in results.items() if _unreadable(c))
    if again:  # once more, every chain asked again: a short outage during the run costs nothing
        forget = getattr(checker.reader, "forget_down", None)
        if callable(forget):
            forget()
        checker.finalized.clear()  # a chain that came back has newer final blocks
        for i in again:
            if out_of_time():
                break
            results[i] = await read(i)

    # settling, in entry order, from the final answers
    trades: list[SwapTrade] = []
    details: list[dict[str, Any]] = []
    settled: list[str | None] = []
    seen: set[str] = set()
    failed_by.clear()
    errors: list[str] = []
    failures: set[str] = set()  # each distinct read failure is recorded once (a down chain fails every entry alike)
    unread = 0
    for i, e in enumerate(entries):
        j = first[keys[i]]
        c = results.get(i)
        if j != i:  # the same chain answers as its first copy: counted already, or failed alike
            reason = settled[j] or "already counted"
        elif e.trade_id in late_ids:
            reason = LATE_CLAIM_REASON
        elif capped(e):
            reason = cap_reason
        elif c is None:
            unread += 1
            reason = "not read: the swap side's time ran out"
        else:
            reason = None
        if reason is not None:
            t, d = _zero(e, reason), {"source": e.source, **e.as_dict(), "reason": reason}
        else:
            assert c is not None
            if failed(c) and e.source != "list":
                failed_by[e.source] = failed_by.get(e.source, 0) + 1
            if c.trade.reason is None and any(x in seen for x in c.ids):
                c.trade = _zero(e, "already counted")
                c.detail["reason"] = "already counted"
            elif c.trade.reason is None:
                seen.update(c.ids)
            elif _unreadable(c) and c.trade.reason not in failures:
                failures.add(c.trade.reason)
                errors.append(f"{e.trade_id}: {c.trade.reason}")
            t, d = c.trade, c.detail
        settled.append(t.reason)
        trades.append(t)
        details.append(d)
    if unread:
        errors.append(f"the swap side's time ran out: {unread} entries not read")
    return trades, details, errors


async def _get_capped(http: httpx.AsyncClient, url: str) -> tuple[int, bytes]:
    async with http.stream("GET", url, timeout=30) as r:
        size, chunks = 0, []
        async for chunk in r.aiter_bytes():
            size += len(chunk)
            if size > MAX_DOC_BYTES:
                raise ValueError(f"over {MAX_DOC_BYTES} bytes: {url}")
            chunks.append(chunk)
        return r.status_code, b"".join(chunks)


async def fetch_json(http: httpx.AsyncClient, url: str) -> tuple[Any, str]:
    """A published document and its sha256; NotPublished when it is not there (404). A fetch that gets no answer, a
    limit or a server error, or passes its deadline, is tried `FETCH_ATTEMPTS` times in all, `FETCH_PAUSE_S` apart,
    then is a ValueError; so is a document over `MAX_DOC_BYTES`, or one that is not JSON."""
    last = ""
    for attempt in range(FETCH_ATTEMPTS):
        if attempt:
            await asyncio.sleep(FETCH_PAUSE_S)
        try:
            status, content = await asyncio.wait_for(_get_capped(http, url), FETCH_TIMEOUT_S)
        except (httpx.HTTPError, TimeoutError) as exc:
            last = f"{type(exc).__name__}: {exc}"[:200]
            continue
        if status == 404:
            raise NotPublished(f"not published: {url}")
        if status == 429 or status >= 500:
            last = f"HTTP {status}"
            continue
        if status != 200:
            raise ValueError(f"HTTP {status}: {url}")
        try:
            return json.loads(content), hashlib.sha256(content).hexdigest()
        except (ValueError, RecursionError):
            raise ValueError(f"not JSON: {url}") from None
    raise ValueError(f"{url}: {last}")

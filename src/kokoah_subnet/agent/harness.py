"""The trusted harness inside the sealed machine (specification section 16).

It holds the account's only key, which it creates inside the machine and never exports; nobody else can sign for
the account, so every action on it comes from here. It offers the miner's agent a narrow trading interface over a
Unix socket (the agent has no other way out, see `sandbox.py`) and the outside world a small public interface.

To the agent (Unix socket, `agent_app`):
  POST /call {method, params}: `order` (one or more limit or trigger orders), `modify` (change resting orders in
      place, by client order id or order id), `cancel`, `cancel_by_cloid`, `update_leverage`,
      `update_isolated_margin`, `schedule_cancel`. Kokoah's builder code is attached to every order, and a modified
      order keeps it (a modify names no builder; on the exchange's record, fills of orders changed that way pay
      Kokoah's fee); every order and modify gets a client order id with Kokoah's agent marker. An order that
      executes now (a limit order, or a trigger already past its trigger price) is refused when priced more than
      `price_band` from the mid; a trigger that has not fired yet rests wherever it is placed, and its limit price
      must be within `price_band` of its trigger. Modifies are checked the same way. Not offered: TWAP and
      trailing stops (no builder field; an agent trails a stop by modifying it), withdrawals, transfers and
      approvals.
  POST /info {request}: read-only exchange data. Account queries are answered for this account only.
  GET /address.

To the world (TCP, `public_app`):
  GET /status, GET /binding (the subnet binding line signed by the account), GET /attestation?challenge=<64 hex>
  (a fresh token with the challenge and the binding digest as nonces, the validators' 32 random bytes), POST
  /withdraw and POST /stop (both signed by the miner's own address; withdrawals go only to that address).
  Attestations and signed requests are rate limited per caller (never overall: nobody's requests use up anyone
  else's), and run on threads of their own, so a flood of them never holds up the agent's calls.
"""

from __future__ import annotations

import ipaddress
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import anyio
import httpx
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from .attest import Attestor, binding_digest
from .hlsign import (
    APPROVE_BUILDER_FEE_TYPES,
    USD_CLASS_TRANSFER_TYPES,
    WITHDRAW_TYPES,
    approve_builder_fee_action,
    float_to_wire,
    sign_l1_action,
    sign_user_action,
    usd_class_transfer_action,
    withdraw_action,
)

HARNESS_VERSION = "1.3.0"
MAINNET_API = "https://api.hyperliquid.xyz"
TESTNET_API = "https://api.hyperliquid-testnet.xyz"
AGENT_CLOID_PREFIX = "6b6f0603"  # "ko", origin 0x06 (agent), layout 0x03 (kokoah-shared actions/cloid.ts)
PUBLIC_INFO = frozenset(
    {"meta", "metaAndAssetCtxs", "allMids", "l2Book", "candleSnapshot", "fundingHistory", "predictedFundings"}
)
ACCOUNT_INFO = frozenset(
    {
        "clearinghouseState",
        "openOrders",
        "frontendOpenOrders",
        "userFills",
        "userFillsByTime",
        "userFunding",
        "orderStatus",
        "historicalOrders",
        "userFees",
        "userRateLimit",
        "portfolio",
    }
)
AGENT_METHODS = frozenset(
    {"order", "modify", "cancel", "cancel_by_cloid", "update_leverage", "update_isolated_margin", "schedule_cancel"}
)
SIGNED_REQUEST_WINDOW_MS = 300_000
STOP_WAIT_S = 90.0  # how long a stop waits for the agent's calls under way (each exchange request times out at 20 s)
# the public interface: requests a minute from one caller, and the threads its slow work may hold
ATTESTATIONS_PER_MINUTE = 6  # validators ask once per check; each answer is a call to the launcher
SIGNED_PER_MINUTE = 10  # /withdraw and /stop: the miner's own requests
ATTESTATION_WORKERS = 4
SIGNED_WORKERS = 2


def binding_message(netuid: int, hotkey: str, address: str) -> str:
    """The subnet binding line (identical to `kokoah_subnet.binding.binding_message`, kept here so the sealed
    machine's image does not need the chain SDK; a test keeps the two the same)."""
    return f"kokoah-bind-1 netuid={netuid} hotkey={hotkey} address={address.lower()}"


@dataclass(frozen=True)
class HarnessConfig:
    netuid: int
    hotkey: str  # the subnet hotkey this account is bound to
    master: str  # the miner's own address: the only withdrawal destination, and the signer of /withdraw and /stop
    code_sha256: str  # the fingerprint of the agent code this machine runs
    builder: str  # Kokoah's builder address
    builder_fee_tenths_bps: int = 45  # 0.045%
    mainnet: bool = True
    price_band: float = 0.05  # how far an order may execute from the market (see `order`)

    @property
    def api(self) -> str:
        return MAINNET_API if self.mainnet else TESTNET_API


class Harness:
    def __init__(
        self,
        config: HarnessConfig,
        key: bytes,
        attestor: Attestor,
        http: httpx.Client | None = None,
        on_stop: Callable[[], None] | None = None,
        allow_writes: bool = True,
    ) -> None:
        self.config = config
        self._account = Account.from_key(key)  # the key lives only in this object's memory
        self.address = self._account.address.lower()
        self.attestor = attestor
        self.http = http or httpx.Client(timeout=20, trust_env=False)
        self.on_stop = on_stop
        self.stopped = False  # once a signed stop is accepted, the agent places nothing more
        self._calls = threading.Condition()  # the agent's calls under way, which a stop waits for
        self._in_flight = 0
        self.started_at = int(time.time())
        self._nonce_lock = threading.Lock()
        self._last_nonce = 0
        self._signed_lock = threading.Lock()
        self._signed: dict[str, int] = {}  # every master-signed message accepted within the window, with its time
        self._assets: dict[str, tuple[int, int]] = {}  # coin -> (asset id, size decimals)
        self._binding: dict[str, str] | None = None
        self.builder_approved = False
        self.allow_writes = allow_writes  # False only in development runs: nothing is sent to the exchange

    # ----- exchange plumbing -------------------------------------------------------------------------------

    def _nonce(self) -> int:
        with self._nonce_lock:
            n = max(int(time.time() * 1000), self._last_nonce + 1)
            self._last_nonce = n
            return n

    def info(self, request: dict[str, Any]) -> Any:
        r = self.http.post(f"{self.config.api}/info", json=request)
        r.raise_for_status()
        return r.json()

    def _post_exchange(self, action: dict[str, Any], signature: dict[str, Any], nonce: int) -> Any:
        if not self.allow_writes:
            raise ValueError("exchange writes are off in this development run")
        body = {"action": action, "nonce": nonce, "signature": signature, "vaultAddress": None}
        r = self.http.post(f"{self.config.api}/exchange", json=body)
        r.raise_for_status()
        return r.json()

    def _l1(self, action: dict[str, Any]) -> Any:
        nonce = self._nonce()
        sig = sign_l1_action(self._account.key, action, None, nonce, None, self.config.mainnet)
        return self._post_exchange(action, sig, nonce)

    def _user(self, action: dict[str, Any], types: list[dict[str, str]], primary: str, nonce: int) -> Any:
        sig = sign_user_action(self._account.key, action, types, primary, self.config.mainnet)
        return self._post_exchange(action, sig, nonce)

    def asset(self, coin: str) -> tuple[int, int]:
        if coin not in self._assets:
            meta = self.info({"type": "meta"})
            self._assets = {a["name"]: (i, int(a.get("szDecimals", 0))) for i, a in enumerate(meta["universe"])}
        if coin not in self._assets:
            raise ValueError(f"unknown perpetual: {coin} (the subnet counts the main perpetuals only)")
        return self._assets[coin]

    def approve_builder(self) -> Any:
        """Approve Kokoah's builder fee for this account (needs a deposit first; retried until it succeeds)."""
        rate = f"{self.config.builder_fee_tenths_bps / 1000:g}%"
        nonce = self._nonce()
        action = approve_builder_fee_action(self.config.builder, rate, nonce)
        result = self._user(action, APPROVE_BUILDER_FEE_TYPES, "HyperliquidTransaction:ApproveBuilderFee", nonce)
        if isinstance(result, dict) and result.get("status") == "ok":
            self.builder_approved = True
        return result

    def fund_perps(self) -> Any:
        """Move the account's spot USDC to its perpetuals balance, where the agent can trade with it (USDC sent with
        Hyperliquid's "send" lands in spot). The money stays in the account. None when there is under $1 to move."""
        spot = self.info({"type": "spotClearinghouseState", "user": self.address})
        usdc = next((b for b in spot.get("balances", []) if b.get("coin") == "USDC"), None)
        free = float(usdc["total"]) - float(usdc.get("hold", 0) or 0) if usdc else 0.0
        if free < 1:
            return None
        nonce = self._nonce()
        action = usd_class_transfer_action(float_to_wire(math.floor(free * 100) / 100), True, nonce)
        return self._user(action, USD_CLASS_TRANSFER_TYPES, "HyperliquidTransaction:UsdClassTransfer", nonce)

    # ----- what the agent may do -----------------------------------------------------------------------------

    def new_cloid(self) -> str:
        return "0x" + AGENT_CLOID_PREFIX + self.config.code_sha256[:16] + os.urandom(4).hex()

    def _check_price(self, px: float, reference: float, what: str) -> None:
        if abs(px / reference - 1) > self.config.price_band:
            raise ValueError(f"price {px} is more than {self.config.price_band:.0%} from {what} {reference}")

    def _wire(self, o: dict[str, Any], mids: dict[str, Any]) -> dict[str, Any]:
        """One order's wire form, checked: a known main perpetual, a finite size, a known type and time in force, and
        a price within the band of where it executes (the mid, or a resting trigger's own trigger price). It gets a
        fresh client order id with Kokoah's agent marker."""
        coin = str(o["coin"])
        asset, _ = self.asset(coin)
        px = float(o["limit_px"])
        is_buy = bool(o["is_buy"])
        mid = float(mids.get(coin, 0) or 0)
        if mid <= 0:
            raise ValueError(f"no mid price for {coin}")
        order_type = o.get("order_type") or {"limit": {"tif": "Gtc"}}
        if "limit" in order_type:
            tif = order_type["limit"].get("tif", "Gtc")
            if tif not in ("Gtc", "Ioc", "Alo"):
                raise ValueError(f"unknown time in force {tif}")
            self._check_price(px, mid, "the mid")
            t: dict[str, Any] = {"limit": {"tif": tif}}
        elif "trigger" in order_type:
            trig = order_type["trigger"]
            trigger_px = float(trig["triggerPx"])
            if not trigger_px > 0:
                raise ValueError(f"bad trigger price {trig['triggerPx']}")
            tpsl = trig.get("tpsl")
            if tpsl not in ("tp", "sl"):  # it picks the trigger's direction: never guessed
                raise ValueError(f"tpsl must be tp or sl, not {tpsl!r}")
            if trigger_fired(is_buy, tpsl, trigger_px, mid):  # it executes now: banded like a limit order
                self._check_price(px, mid, "the mid")
            else:  # it rests until the market reaches its trigger, then executes at its limit price
                self._check_price(px, trigger_px, "its trigger")
            t = {
                "trigger": {
                    "isMarket": bool(trig.get("isMarket", False)),
                    "triggerPx": float_to_wire(trigger_px),
                    "tpsl": tpsl,
                }
            }
        else:
            raise ValueError("order_type must be limit or trigger")
        return {
            "a": asset,
            "b": is_buy,
            "p": float_to_wire(px),
            "s": float_to_wire(float(o["sz"])),
            "r": bool(o.get("reduce_only", False)),
            "t": t,
            "c": self.new_cloid(),
        }

    def order(self, orders: list[dict[str, Any]], grouping: str = "na") -> Any:
        if not orders:
            raise ValueError("no orders")
        if not self.builder_approved:  # the exchange refuses builder orders until the account has approved the fee
            try:
                answer: Any = self.approve_builder()
            except (httpx.HTTPError, ValueError) as exc:
                answer = exc
            if not self.builder_approved:
                said = answer.get("response", answer) if isinstance(answer, dict) else answer
                raise ValueError(
                    f"Kokoah's builder fee is not approved yet (an account needs a deposit first): {str(said)[:200]}"
                )
        mids = self.info({"type": "allMids"})
        wires = [self._wire(o, mids) for o in orders]
        if grouping not in ("na", "normalTpsl", "positionTpsl"):
            raise ValueError("unknown grouping")
        action = {
            "type": "order",
            "orders": wires,
            "grouping": grouping,
            "builder": {"b": self.config.builder.lower(), "f": self.config.builder_fee_tenths_bps},
        }
        return {"cloids": [w["c"] for w in wires], "response": self._l1(action)}

    def modify(self, modifies: list[dict[str, Any]]) -> Any:
        """Change resting orders in place, for example move a stop-loss or a take-profit: each names its order by
        `cloid` (the id `order` returned) or by `oid`, with the order's new form, checked like a new order, and
        gets a fresh client order id with the agent marker. A modify names no builder: the order keeps the builder
        code it was placed with (every fill of a modified order pays Kokoah's fee, as on the exchange's record)."""
        if not modifies:
            raise ValueError("no modifies")
        mids = self.info({"type": "allMids"})
        refs = [_order_ref(m) for m in modifies]
        wires = [self._wire(m, mids) for m in modifies]
        action = {"type": "batchModify", "modifies": [{"oid": r, "order": w} for r, w in zip(refs, wires, strict=True)]}
        return {"cloids": [w["c"] for w in wires], "response": self._l1(action)}

    def cancel(self, coin: str, oid: int) -> Any:
        return self._l1({"type": "cancel", "cancels": [{"a": self.asset(coin)[0], "o": int(oid)}]})

    def cancel_by_cloid(self, coin: str, cloid: str) -> Any:
        return self._l1({"type": "cancelByCloid", "cancels": [{"asset": self.asset(coin)[0], "cloid": cloid}]})

    def update_leverage(self, coin: str, leverage: int, is_cross: bool = True) -> Any:
        action = {"type": "updateLeverage", "asset": self.asset(coin)[0], "isCross": bool(is_cross)}
        action["leverage"] = int(leverage)
        return self._l1(action)

    def update_isolated_margin(self, coin: str, amount_usd: float, is_buy: bool = True) -> Any:
        if not math.isfinite(float(amount_usd)):
            raise ValueError(f"not a finite amount: {amount_usd}")
        ntli = round(float(amount_usd) * 1e6)
        action = {"type": "updateIsolatedMargin", "asset": self.asset(coin)[0], "isBuy": bool(is_buy), "ntli": ntli}
        return self._l1(action)

    def schedule_cancel(self, time_ms: int | None = None) -> Any:
        action: dict[str, Any] = {"type": "scheduleCancel"}
        if time_ms is not None:
            action["time"] = int(time_ms)
        return self._l1(action)

    def call(self, method: str, params: dict[str, Any]) -> Any:
        if method not in AGENT_METHODS:  # checked before anything else: no attribute is ever looked up by name
            raise ValueError(f"method not offered: {method}")
        handlers: dict[str, Callable[..., Any]] = {
            "order": self.order,
            "modify": self.modify,
            "cancel": self.cancel,
            "cancel_by_cloid": self.cancel_by_cloid,
            "update_leverage": self.update_leverage,
            "update_isolated_margin": self.update_isolated_margin,
            "schedule_cancel": self.schedule_cancel,
        }
        with self._calls:
            if self.stopped:  # whatever of the agent may still run after a stop, nothing it asks reaches the exchange
                raise ValueError("the agent was stopped")
            self._in_flight += 1
        try:
            return handlers[method](**params)
        finally:
            with self._calls:
                self._in_flight -= 1
                self._calls.notify_all()

    def agent_info(self, request: dict[str, Any]) -> Any:
        kind = request.get("type")
        if kind in PUBLIC_INFO:
            return self.info(request)
        if kind in ACCOUNT_INFO:
            return self.info({**request, "user": self.address})  # this account only
        raise ValueError(f"info request not offered: {kind}")

    # ----- what the world may ask ----------------------------------------------------------------------------

    def binding(self) -> dict[str, str]:
        if self._binding is None:  # signed once: the signature is deterministic
            message = binding_message(self.config.netuid, self.config.hotkey, self.address)
            signed = self._account.sign_message(encode_defunct(text=message))
            sig = "0x" + bytes(signed.signature).hex()
            self._binding = {"address": self.address, "message": message, "signature": sig}
        return dict(self._binding)

    def attestation(self, challenge: str) -> dict[str, Any]:
        if len(challenge) != 64 or any(c not in "0123456789abcdef" for c in challenge.lower()):
            raise ValueError("the challenge must be 64 hex characters")
        bind = binding_digest(self.config.netuid, self.config.hotkey, self.address, self.config.code_sha256)
        return {
            "token": self.attestor.token([challenge.lower(), bind]),
            "address": self.address,
            "netuid": self.config.netuid,
            "hotkey": self.config.hotkey,
            "code_sha256": self.config.code_sha256,
            "harness_version": HARNESS_VERSION,
        }

    def _check_master(self, message: str, signature: str, time_ms: int) -> None:
        """A request signed by the miner's own address within the window, accepted once (each signed message is its
        own request: a stop and a withdrawal signed in the same millisecond are two)."""
        now = int(time.time() * 1000)
        if abs(now - time_ms) > SIGNED_REQUEST_WINDOW_MS:
            raise PermissionError("stale request: sign a new message")
        try:
            raw = bytes.fromhex(signature.removeprefix("0x"))
            signer = Account.recover_message(encode_defunct(text=message), signature=raw)
        except Exception as exc:  # noqa: BLE001 - a signature that cannot be read is not the miner's
            raise PermissionError("not signed by the miner's address") from exc
        if str(signer).lower() != self.config.master.lower():
            raise PermissionError("not signed by the miner's address")
        with self._signed_lock:  # checked and recorded together: the same request sent twice at once acts once
            for seen, t in list(self._signed.items()):
                if now - t > SIGNED_REQUEST_WINDOW_MS:
                    del self._signed[seen]
            if message in self._signed:
                raise PermissionError("replayed request")
            self._signed[message] = time_ms

    def withdraw(self, amount_usd: str, time_ms: int, signature: str) -> Any:
        message = withdraw_message(self.address, amount_usd, time_ms)
        self._check_master(message, signature, time_ms)
        nonce = self._nonce()
        action = withdraw_action(self.config.master, amount_usd, nonce)
        return self._user(action, WITHDRAW_TYPES, "HyperliquidTransaction:Withdraw", nonce)

    def stop(self, time_ms: int, signature: str) -> Any:
        self._check_master(stop_message(self.address, time_ms), signature, time_ms)
        with self._calls:
            self.stopped = True  # before the cancels, so no order of the agent's lands after them
            # and an order already on its way is answered first, so it is among the open orders cancelled below
            self._calls.wait_for(lambda: self._in_flight == 0, timeout=STOP_WAIT_S)
        open_orders = self.info({"type": "openOrders", "user": self.address})
        results = [self.cancel(o["coin"], int(o["oid"])) for o in open_orders]
        if self.on_stop:
            self.on_stop()
        return {"cancelled": len(results)}

    def status(self) -> dict[str, Any]:
        return {
            "address": self.address,
            "netuid": self.config.netuid,
            "hotkey": self.config.hotkey,
            "master": self.config.master.lower(),
            "code_sha256": self.config.code_sha256,
            "harness_version": HARNESS_VERSION,
            "builder_approved": self.builder_approved,
            "network": "mainnet" if self.config.mainnet else "testnet",
            "started_at": self.started_at,
        }


def _order_ref(m: dict[str, Any]) -> int | str:
    """The order a modify changes: its client order id (`cloid`, 0x and 32 hex digits) or its order id (`oid`, a
    whole number), exactly one of them."""
    if not isinstance(m, dict):
        raise ValueError("each modify is an object naming its order and its new form")
    cloid, oid = m.get("cloid"), m.get("oid")
    if (cloid is None) == (oid is None):
        raise ValueError("name the order by cloid or by oid, one of them")
    if cloid is not None:
        c = str(cloid).lower()
        if len(c) != 34 or not c.startswith("0x") or any(ch not in "0123456789abcdef" for ch in c[2:]):
            raise ValueError(f"not a client order id: {cloid!r}")
        return c
    if isinstance(oid, bool) or not isinstance(oid, int) or oid < 0:
        raise ValueError(f"not an order id: {oid!r}")
    return oid


def trigger_fired(is_buy: bool, tpsl: str, trigger_px: float, price: float) -> bool:
    """Whether a trigger order would fire at this price, by the exchange's rule: a stop buys at or above its trigger
    and sells at or below it; a take-profit buys at or below and sells at or above. The harness asks with the mid;
    the exchange triggers on the mark price, which near the trigger can differ by a fraction of a percent."""
    if tpsl == "sl":
        return price >= trigger_px if is_buy else price <= trigger_px
    return price <= trigger_px if is_buy else price >= trigger_px


def withdraw_message(account: str, amount_usd: str, time_ms: int) -> str:
    return f"kokoah-agent-withdraw-1 account={account.lower()} amount={amount_usd} time={time_ms}"


def stop_message(account: str, time_ms: int) -> str:
    return f"kokoah-agent-stop-1 account={account.lower()} time={time_ms}"


class Call(BaseModel):
    method: str
    params: dict[str, Any] = {}


class InfoRequest(BaseModel):
    request: dict[str, Any]


class Signed(BaseModel):
    time_ms: int
    signature: str
    amount_usd: str | None = None


def _guard(fn: Callable[[], Any]) -> Any:
    try:
        return {"ok": True, "result": fn()}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        return {"ok": False, "error": str(exc)}
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"exchange: {exc}"}


def agent_app(h: Harness) -> FastAPI:
    app = FastAPI(title="Kokoah agent harness (agent side)", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/address")
    def address() -> dict[str, str]:
        return {"address": h.address}

    @app.post("/call")
    def call(body: Call) -> Any:
        return _guard(lambda: h.call(body.method, body.params))

    @app.post("/info")
    def info(body: InfoRequest) -> Any:
        return _guard(lambda: h.agent_info(body.request))

    return app


class Throttle:
    """Token buckets: at most `per_caller` requests a minute from one caller (bursts up to the same number), and, when
    `overall` is set, from everyone. A request over either is refused before any work; idle callers are forgotten."""

    def __init__(self, per_caller: int, overall: int | None = None, max_callers: int = 4096) -> None:
        self.per_caller, self.overall, self.max_callers = per_caller, overall, max_callers
        self._lock = threading.Lock()
        self._callers: dict[str, tuple[float, float]] = {}  # caller -> (tokens, when)
        self._everyone = (float(overall or 0), time.monotonic())

    @staticmethod
    def _take(bucket: tuple[float, float], per_minute: int, now: float) -> tuple[float, float] | None:
        tokens = min(float(per_minute), bucket[0] + max(0.0, now - bucket[1]) * per_minute / 60)
        return (tokens - 1, now) if tokens >= 1 else None

    def allow(self, caller: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            mine = self._take(self._callers.get(caller, (float(self.per_caller), now)), self.per_caller, now)
            everyone = self._everyone
            if mine is not None and self.overall is not None:
                taken = self._take(self._everyone, self.overall, now)
                mine = mine if taken is not None else None
                everyone = taken or everyone
            if mine is None:
                return False
            if caller not in self._callers and len(self._callers) >= self.max_callers:
                idle = [c for c, (_, when) in self._callers.items() if now - when >= 60]  # full again: forgettable
                for c in idle or sorted(self._callers, key=lambda c: self._callers[c][1])[: self.max_callers // 2]:
                    del self._callers[c]
            self._callers[caller] = mine
            self._everyone = everyone
            return True


def caller(request: Request) -> str:
    """Who is asking, for the rate limits: the peer's address (an IPv6 caller by its /64, which one host holds)."""
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if ip.version == 6 else str(ip)


def public_app(h: Harness) -> FastAPI:
    app = FastAPI(title="Kokoah agent harness", docs_url=None, redoc_url=None)
    attestations, signed = Throttle(ATTESTATIONS_PER_MINUTE), Throttle(SIGNED_PER_MINUTE)
    # threads of their own (the agent's calls use the default ones), so these never hold up the agent
    attesting, checking = anyio.CapacityLimiter(ATTESTATION_WORKERS), anyio.CapacityLimiter(SIGNED_WORKERS)

    def admit(throttle: Throttle, request: Request) -> None:
        if not throttle.allow(caller(request)):
            raise HTTPException(status_code=429, detail="too many requests: try again in a minute")

    @app.get("/status")
    async def status() -> dict[str, Any]:
        return h.status()

    @app.get("/binding")
    async def binding() -> dict[str, str]:
        return h.binding()

    @app.get("/attestation")
    async def attestation(challenge: str, request: Request) -> Any:
        admit(attestations, request)
        try:
            return await anyio.to_thread.run_sync(h.attestation, challenge, limiter=attesting)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/withdraw")
    async def withdraw(body: Signed, request: Request) -> Any:
        if not body.amount_usd:
            raise HTTPException(status_code=400, detail="amount_usd is required")
        admit(signed, request)
        amount = body.amount_usd
        return await anyio.to_thread.run_sync(
            _guard, lambda: h.withdraw(amount, body.time_ms, body.signature), limiter=checking
        )

    @app.post("/stop")
    async def stop(body: Signed, request: Request) -> Any:
        admit(signed, request)
        return await anyio.to_thread.run_sync(_guard, lambda: h.stop(body.time_ms, body.signature), limiter=checking)

    return app

"""Proof that a fill came from an order the address signed with the scored builder (specification section 3, from
spec 7.2): the address's own transactions, recorded through the day, name the builder of every order it places;
the fill history does not.

An order reaches a fill in one of three ways, and each is traced back to the transaction that placed it:
- **its own taker transaction**: a fill that crossed the book in the transaction that placed it carries that
  transaction's hash;
- **its client order id**: the order was placed with that id, or an edit (`modify`) gave the id to an order it
  changed. An edit names no builder (the exchange keeps the edited order's), so it is traced to the order it edits;
- **its order id alone** (no client order id): the exchange's `orderStatus` gives the order's own time, coin, side,
  price and size, which name the one order of the transaction placed at that millisecond.

A fill counts only when every way its client order id came about, up to the fill, traces back to orders placed with
the scored builder: an id also used by an order without it proves nothing. Where the recording has a gap (more
transactions between two reads than the explorer lists), an order could have been placed unseen, so in the week after
the gap a fill needs more: its own taker transaction, or its own order (`orderStatus`) placed outside every gap by the
recorded transaction of that millisecond, with the scored builder (an edited order is not proven there).

Pure: `OrderIndex.resolve` asks for the order ids it needs (`orderStatus`) and the coin of each asset index instead
of reading them; `validator/proof.py` reads them and asks again.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .fills import Fill

GAP_REACH_MS = 7 * 86_400_000  # after a recording gap, how long only a fill's own transaction proves it
ASSETS = -1  # in a resolution's needs: the coin of each asset index is needed (`coin_of`)
MAX_DEPTH = 12  # edits traced back, at most (each edit names the order it changed)


@dataclass(frozen=True)
class OrderInfo:
    """What the exchange's `orderStatus` says about one of the address's orders."""

    oid: int
    coin: str
    is_buy: bool
    limit_px: float
    orig_sz: float
    time_ms: int
    cloid: str | None


def parse_order_status(oid: int, body: Any) -> OrderInfo | None:
    """An `orderStatus` answer as an `OrderInfo`; None for an order the exchange does not know for the address."""
    if not isinstance(body, Mapping) or body.get("status") != "order":
        return None
    order = (body.get("order") or {}).get("order") or {}
    try:
        cloid = order.get("cloid")
        return OrderInfo(
            oid=int(order.get("oid", oid)),
            coin=str(order["coin"]),
            is_buy=str(order["side"]).upper() == "B",
            limit_px=float(order["limitPx"]),
            orig_sz=float(order["origSz"]),
            time_ms=int(order["timestamp"]),
            cloid=str(cloid).lower() if cloid else None,
        )
    except (KeyError, TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Origin:
    """One way an order came about: placed (`ref` None) or made by an edit of the order `ref` names (its order id, or
    its client order id)."""

    time_ms: int
    builder: bool  # placed with the scored builder (always False for an edit: it names none)
    asset: int | None
    is_buy: bool | None
    px: float | None
    sz: float | None
    cloid: str | None
    ref: int | str | None = None


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ref(v: Any) -> int | str | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    text = str(v).strip().lower()
    if text.startswith("0x"):
        return text
    return int(text) if text.isdigit() else None


Resolution = bool | set[int]  # True proven, False not, or the order ids (and ASSETS) needed first


class OrderIndex:
    """An address's recorded transactions, indexed for `resolve`."""

    def __init__(
        self,
        transactions: Iterable[Mapping[str, Any]],
        builder: str,
        user: str,
        gaps: Iterable[tuple[int, int]] = (),
    ) -> None:
        b, me = builder.lower(), user.lower()
        self.builder_hashes: set[str] = set()
        self.by_cloid: dict[str, list[Origin]] = {}
        self.by_time: dict[int, list[Origin]] = {}
        self.gaps = sorted((int(a), int(z)) for a, z in gaps)
        for tx in transactions:
            if tx.get("error") or str(tx.get("user", "")).lower() != me:
                continue  # a failed transaction placed nothing; another signer's is not the address's own
            action = tx.get("action") or {}
            kind = action.get("type")
            t = int(tx.get("time", 0))
            if kind == "order":
                ours = str((action.get("builder") or {}).get("b", "")).lower() == b
                if ours:
                    self.builder_hashes.add(str(tx.get("hash", "")).lower())
                for o in action.get("orders") or []:
                    self._add(Origin(t, ours, _asset(o), _buy(o), _num(o.get("p")), _num(o.get("s")), _cloid(o)))
            elif kind in ("modify", "batchModify"):
                for m in action.get("modifies") or [action]:
                    o = m.get("order") or {}
                    ref = _ref(m.get("oid"))
                    if ref is not None:
                        self._add(
                            Origin(t, False, _asset(o), _buy(o), _num(o.get("p")), _num(o.get("s")), _cloid(o), ref)
                        )

    def _add(self, o: Origin) -> None:
        if o.cloid:
            self.by_cloid.setdefault(o.cloid, []).append(o)
        self.by_time.setdefault(o.time_ms, []).append(o)

    def gapped(self, time_ms: int) -> bool:
        """Whether a recording gap fell in the week before `time_ms` (or at it)."""
        return any(start <= time_ms and end > time_ms - GAP_REACH_MS for start, end in self.gaps)

    def in_gap(self, time_ms: int) -> bool:
        """Whether `time_ms` falls in a recording gap (its ends included: a millisecond may hold more transactions)."""
        return any(start <= time_ms <= end for start, end in self.gaps)

    def _own_order(
        self, f: Fill, orders: Mapping[int, OrderInfo | None], coin_of: Mapping[int, str] | None
    ) -> Resolution:
        """After a gap: the fill's own order, placed outside every gap by a recorded order transaction of that
        millisecond with the scored builder (its client order id, or with none its coin, side, price and size)."""
        if f.oid is None:
            return False
        if f.oid not in orders:
            return {f.oid}
        info = orders[f.oid]
        if info is None or self.in_gap(info.time_ms) or info.time_ms > f.time_ms:
            return False
        here = self.by_time.get(info.time_ms, [])
        if info.cloid:
            matches = [o for o in here if o.cloid == info.cloid]
        elif coin_of is None:
            return {ASSETS} if here else False
        else:
            matches = [o for o in here if self._same(o, info, coin_of)]
        return bool(matches) and all(o.ref is None and o.builder for o in matches)

    @staticmethod
    def _same(o: Origin, info: OrderInfo, coin_of: Mapping[int, str]) -> bool:
        return (
            o.asset is not None
            and coin_of.get(o.asset) == info.coin
            and o.is_buy == info.is_buy
            and o.px == info.limit_px
            and o.sz == info.orig_sz
        )

    def resolve(self, f: Fill, orders: Mapping[int, OrderInfo | None], coin_of: Mapping[int, str] | None) -> Resolution:
        """Whether `f` came from an order placed with the builder. `orders` holds the `orderStatus` answers read so
        far (None: unknown to the exchange), `coin_of` the coin of each asset index (None: not read yet)."""
        if f.crossed and f.hash and f.hash.lower() in self.builder_hashes:
            return True
        if self.gapped(f.time_ms):
            return self._own_order(f, orders, coin_of)
        if f.cloid:
            return self._cloid(f.cloid.lower(), f.time_ms, orders, coin_of, 0)
        if f.oid is None:
            return False
        if f.oid not in orders:
            return {f.oid}
        info = orders[f.oid]
        return False if info is None else self._order(info, f.time_ms, orders, coin_of, 0)

    def _cloid(
        self,
        cloid: str,
        until: int,
        orders: Mapping[int, OrderInfo | None],
        coin_of: Mapping[int, str] | None,
        depth: int,
    ) -> Resolution:
        """Every way an order got `cloid` up to `until` traces back to the builder."""
        origins = [o for o in self.by_cloid.get(cloid, ()) if o.time_ms <= until]
        if not origins or depth > MAX_DEPTH:
            return False
        return _all(self._origin(o, orders, coin_of, depth) for o in origins)

    def _origin(
        self, o: Origin, orders: Mapping[int, OrderInfo | None], coin_of: Mapping[int, str] | None, depth: int
    ) -> Resolution:
        if o.ref is None:
            return o.builder
        before = o.time_ms - 1  # the edited order existed before the edit
        if isinstance(o.ref, str):
            return self._cloid(o.ref, before, orders, coin_of, depth + 1)
        if o.ref not in orders:
            return {o.ref}
        info = orders[o.ref]
        return False if info is None else self._order(info, before, orders, coin_of, depth + 1)

    def _order(
        self,
        info: OrderInfo,
        until: int,
        orders: Mapping[int, OrderInfo | None],
        coin_of: Mapping[int, str] | None,
        depth: int,
    ) -> Resolution:
        if info.cloid:
            return self._cloid(info.cloid, until, orders, coin_of, depth)
        if depth > MAX_DEPTH or info.time_ms > until:
            return False
        # no client order id: the order of the transaction at the order's own millisecond with its coin, side, price
        # and size
        here = self.by_time.get(info.time_ms, [])
        if not here:
            return False
        if coin_of is None:
            return {ASSETS}
        matches = [o for o in here if self._same(o, info, coin_of)]
        if not matches:
            return False
        return _all(self._origin(o, orders, coin_of, depth) for o in matches)


def _all(results: Iterable[Resolution]) -> Resolution:
    need: set[int] = set()
    for r in results:
        if r is False:
            return False
        if isinstance(r, set):
            need |= r
    return need or True


def _asset(o: Mapping[str, Any]) -> int | None:
    a = o.get("a")
    return a if isinstance(a, int) and not isinstance(a, bool) else None


def _buy(o: Mapping[str, Any]) -> bool | None:
    b = o.get("b")
    return b if isinstance(b, bool) else None


def _cloid(o: Mapping[str, Any]) -> str | None:
    c = o.get("c")
    return str(c).lower() if c else None

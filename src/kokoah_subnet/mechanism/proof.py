"""Proof that a fill came from an order the address signed with the scored builder (specification section 3, from
spec 7.2): the address's own transactions, recorded through the day, name the builder of every order it places;
the fill history does not.

An order reaches a fill in one of three ways, and each is traced back to the transaction that placed it:
- **its own taker transaction**: a fill that crossed the book in the transaction that placed it carries that
  transaction's hash;
- **its client order id**: the order was placed with that id, or an edit (`modify`) gave the id to an order it
  changed. An edit names no builder (the exchange keeps the edited order's), so it is traced to the order it edits;
- **its order** (`orderStatus` of the fill's order id): the order's own time, client order id, or coin, side, price
  and size name the one recorded order transaction of that millisecond that placed (or last edited) it.

A client order id proves a fill only when every recorded way an order got that id, up to the fill, traces back to
orders placed with the scored builder: an id also used by an order without it proves nothing. Where the recording has
a gap (more transactions between two reads than the explorer lists, or the time before an address's recording
began, or that was forgotten), orders could have been placed unseen: the address's open orders are read once the gap
is found, and the client order ids of every one of them prove nothing on their own from the gap on; the fills before
that read, and the fills of those ids, count only by their own taker transaction or by their own order.

Every verdict is reached in one pass over the recorded orders, oldest first (an edit always follows the order it
edits), so its cost grows with the recording and not with how the edits chain. Pure: an `Evaluation` asks for the
order ids it needs (`orderStatus`) and for the coin of each asset index instead of reading them;
`validator/proof.py` reads them and evaluates again.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .fills import Fill

ASSETS = -1  # in a resolution's needs: the coin of each asset index is needed (`coin_of`)
KINDS = ("order", "modify", "batchModify")  # the transactions that place or change orders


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
    trigger: bool = False  # a stop or take-profit order: its time is its trigger's, not its placement's


def parse_order_status(oid: int, body: Any) -> OrderInfo | None:
    """An `orderStatus` answer as an `OrderInfo`; None for an order the exchange does not know for the address."""
    if not isinstance(body, Mapping) or body.get("status") != "order":
        return None
    outer = body.get("order")
    order = outer.get("order") if isinstance(outer, Mapping) else None
    if not isinstance(order, Mapping):
        return None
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
            trigger=bool(order.get("isTrigger")) or str(order.get("orderType", "Limit")) not in ("Limit", "Market"),
        )
    except (KeyError, TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Gap:
    """A span of an address's recording that may hold transactions nobody read: [`start`, `end`], `end` being the
    oldest transaction of the read that found it. `inspected` is when the address's open orders were read after it
    (None: not yet), and `cloids` their client order ids: none of them proves a fill alone from `start` on."""

    start: int
    end: int
    inspected: int | None
    cloids: frozenset[str] = frozenset()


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


Resolution = bool | frozenset[int]  # True proven, False not, or the order ids (and ASSETS) needed first
_FOREVER = 2**63 - 1


class _Spans:
    """Closed time spans, merged, for a lookup in logarithmic time."""

    def __init__(self, spans: Iterable[tuple[int, int]]) -> None:
        merged: list[list[int]] = []
        for a, z in sorted(spans):
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], z)
            else:
                merged.append([a, z])
        self.starts = [a for a, _ in merged]
        self.ends = [z for _, z in merged]

    def __contains__(self, t: int) -> bool:
        i = bisect_right(self.starts, t) - 1
        return i >= 0 and t <= self.ends[i]


class OrderIndex:
    """An address's recorded transactions and recording gaps, indexed for an `Evaluation`."""

    def __init__(
        self, transactions: Iterable[Mapping[str, Any]], builder: str, user: str, gaps: Iterable[Gap] = ()
    ) -> None:
        b, me = builder.lower(), user.lower()
        self.builder_hashes: set[str] = set()
        found: list[tuple[int, int, Origin]] = []
        for seq, tx in enumerate(transactions):
            for origin in _origins(tx, b, me, self.builder_hashes):
                found.append((origin.time_ms, seq, origin))
        found.sort(key=lambda x: (x[0], x[1]))
        self.origins: list[Origin] = [o for _, _, o in found]
        self.cloid_times: dict[str, list[int]] = {}
        self.by_time: dict[int, list[int]] = {}
        for i, o in enumerate(self.origins):
            if o.cloid:
                self.cloid_times.setdefault(o.cloid, []).append(o.time_ms)
            self.by_time.setdefault(o.time_ms, []).append(i)
        self.gaps = sorted(gaps, key=lambda g: (g.start, g.end))
        self.taint_from: dict[str, int] = {}  # client order id -> from when it proves nothing alone
        for g in self.gaps:
            for c in g.cloids:
                self.taint_from[c] = min(self.taint_from.get(c, g.start), g.start)
        self._blind = _Spans((g.start, g.inspected if g.inspected is not None else _FOREVER) for g in self.gaps)
        self._gap = _Spans((g.start, g.end) for g in self.gaps)

    def tainted(self, cloid: str, time_ms: int) -> bool:
        return time_ms >= self.taint_from.get(cloid, time_ms + 1)

    def blind(self, time_ms: int) -> bool:
        """Whether `time_ms` falls between a gap's start and the read of open orders after it (or after a gap whose
        open orders were never read)."""
        return time_ms in self._blind

    def in_gap(self, time_ms: int) -> bool:
        return time_ms in self._gap

    def evaluate(self, orders: Mapping[int, OrderInfo | None], coin_of: Mapping[int, str] | None) -> Evaluation:
        """Every recorded order's verdict, given the `orderStatus` answers read so far (`orders`; None: unknown to
        the exchange) and the coin of each asset index (`coin_of`; None: not read yet)."""
        return Evaluation(self, orders, coin_of)


class Evaluation:
    """The verdict of every recorded origin, reached oldest first: each depends only on older ones."""

    def __init__(
        self, index: OrderIndex, orders: Mapping[int, OrderInfo | None], coin_of: Mapping[int, str] | None
    ) -> None:
        self.ix, self.orders, self.coin_of = index, orders, coin_of
        self.verdicts: list[Resolution] = []
        self.cum: dict[str, list[Resolution]] = {}  # per client order id: its origins' verdicts combined, oldest first
        for o in index.origins:
            v = self._origin(o)
            self.verdicts.append(v)
            if o.cloid:
                c = self.cum.setdefault(o.cloid, [])
                c.append(v if not c else _combine((c[-1], v)))

    def resolve(self, f: Fill) -> Resolution:
        """Whether `f` came from an order placed with the builder (or what must be read first)."""
        if f.crossed and f.hash and f.hash.lower() in self.ix.builder_hashes:
            return True
        if f.cloid:
            r = self._unanchored(f.cloid.lower(), f.time_ms)
            if r is not False:
                return r
        return False if f.oid is None else self._ref_order(f.oid, f.time_ms)

    def _origin(self, o: Origin) -> Resolution:
        if o.ref is None:
            return o.builder
        before = o.time_ms - 1  # the edited order existed before the edit
        if isinstance(o.ref, str):
            return self._unanchored(o.ref, before)
        return self._ref_order(o.ref, before)

    def _cloid(self, cloid: str, until: int) -> Resolution:
        """Every recorded way an order got `cloid` up to `until` traces back to the builder."""
        k = bisect_right(self.ix.cloid_times.get(cloid, []), until)
        return False if k == 0 else self.cum[cloid][k - 1]

    def _unanchored(self, cloid: str, until: int) -> Resolution:
        """`cloid` alone, where no gap can hide another order with it."""
        if self.ix.tainted(cloid, until) or self.ix.blind(until):
            return False
        return self._cloid(cloid, until)

    def _ref_order(self, oid: int, until: int) -> Resolution:
        if oid not in self.orders:
            return frozenset({oid})
        info = self.orders[oid]
        return False if info is None else self._order(info, until)

    def _order(self, info: OrderInfo, until: int) -> Resolution:
        """The order the exchange describes: the recorded transaction of its own millisecond that placed (or last
        edited) it, or with none there (a triggered order's time is its trigger's) its client order id alone."""
        if info.time_ms > until:
            return False
        here = self.ix.by_time.get(info.time_ms, [])
        # a triggered order's time is its trigger's: whatever order was placed then is another one
        if here and not info.trigger and not self.ix.in_gap(info.time_ms):
            origins = self.ix.origins
            if info.cloid:
                anchors = [j for j in here if origins[j].cloid == info.cloid]
            elif self.coin_of is None:
                return frozenset({ASSETS})
            else:
                anchors = [j for j in here if _same(origins[j], info, self.coin_of)]
            if anchors:
                return _combine(self.verdicts[j] for j in anchors)
        return self._unanchored(info.cloid, until) if info.cloid else False


def _combine(results: Iterable[Resolution]) -> Resolution:
    need: set[int] = set()
    for r in results:
        if r is False:
            return False
        if r is not True:
            need |= r
    return frozenset(need) if need else True


def _same(o: Origin, info: OrderInfo, coin_of: Mapping[int, str]) -> bool:
    return (
        o.cloid is None
        and o.asset is not None
        and coin_of.get(o.asset) == info.coin
        and o.is_buy == info.is_buy
        and o.px == info.limit_px
        and o.sz == info.orig_sz
    )


def _origins(tx: Mapping[str, Any], builder: str, user: str, builder_hashes: set[str]) -> list[Origin]:
    """The orders a recorded transaction placed or changed; none for a failed one, another signer's or a malformed
    one."""
    if not isinstance(tx, Mapping) or tx.get("error") or str(tx.get("user", "")).lower() != user:
        return []
    action = tx.get("action")
    if not isinstance(action, Mapping):
        return []
    try:
        t = int(tx.get("time", 0))
    except (TypeError, ValueError):
        return []
    if t <= 0:
        return []
    kind = action.get("type")
    out: list[Origin] = []
    if kind == "order":
        b = action.get("builder")
        ours = isinstance(b, Mapping) and str(b.get("b", "")).lower() == builder
        if ours and tx.get("hash"):
            builder_hashes.add(str(tx["hash"]).lower())
        for o in _maps(action.get("orders")):
            out.append(Origin(t, ours, _asset(o), _buy(o), _num(o.get("p")), _num(o.get("s")), _cloid(o)))
    elif kind in ("modify", "batchModify"):
        for m in _maps(action.get("modifies")) if kind == "batchModify" else [action]:
            e = m.get("order")
            ref = _ref(m.get("oid"))
            if ref is not None and isinstance(e, Mapping):
                out.append(Origin(t, False, _asset(e), _buy(e), _num(e.get("p")), _num(e.get("s")), _cloid(e), ref))
    return out


def compact_tx(tx: Mapping[str, Any]) -> dict[str, Any] | None:
    """What a proof reads of a transaction (its hash, time, signer, and of its action the type, the builder and each
    order's asset, side, price, size and client order id, or each edit's order id): None for a failed one or one that
    places or changes no order."""
    if not isinstance(tx, Mapping) or tx.get("error") or not tx.get("hash"):
        return None
    action = tx.get("action")
    if not isinstance(action, Mapping) or action.get("type") not in KINDS:
        return None

    def order(o: Mapping[str, Any]) -> dict[str, Any]:
        return {k: o[k] for k in ("a", "b", "p", "s", "c") if k in o}

    kind = action["type"]
    out: dict[str, Any] = {"type": kind}
    if kind == "order":
        b = action.get("builder")
        if isinstance(b, Mapping):
            out["builder"] = {"b": b.get("b")}
        out["orders"] = [order(o) for o in _maps(action.get("orders"))]
    elif kind == "modify":
        out["oid"] = action.get("oid")
        if isinstance(action.get("order"), Mapping):
            out["order"] = order(action["order"])
    else:
        out["modifies"] = [
            {"oid": m.get("oid"), **({"order": order(m["order"])} if isinstance(m.get("order"), Mapping) else {})}
            for m in _maps(action.get("modifies"))
        ]
    return {"hash": str(tx["hash"]).lower(), "time": tx.get("time"), "user": tx.get("user"), "action": out}


def origin_count(tx: Mapping[str, Any]) -> int:
    """How many orders a transaction places or changes (what the recorder's daily cap counts)."""
    action = tx.get("action")
    if not isinstance(action, Mapping):
        return 0
    if action.get("type") == "order":
        return len(_maps(action.get("orders")))
    if action.get("type") == "batchModify":
        return len(_maps(action.get("modifies")))
    return 1


def unproven_cloids(transactions: Iterable[Mapping[str, Any]], builder: str | None, user: str) -> set[str]:
    """The client order ids that orders other than placements with `builder` gave (all of them without a builder):
    what must stay known about transactions that are forgotten."""
    out: set[str] = set()
    for tx in transactions:
        for o in _origins(tx, (builder or "").lower(), user.lower(), set()):
            if o.cloid and (builder is None or o.ref is not None or not o.builder):
                out.add(o.cloid)
    return out


def open_order_cloids(orders: Any) -> frozenset[str]:
    """The client order ids of the open orders (`frontendOpenOrders`), the take-profit and stop-loss orders attached to
    them included. All of them: a triggered order's time is its trigger's, so its time cannot tell whether it was
    placed in a gap."""
    out: set[str] = set()
    stack = _maps(orders)
    while stack:
        o = stack.pop()
        inner = o.get("order")
        order: Mapping[str, Any] = inner if isinstance(inner, Mapping) else o
        if order.get("cloid"):
            out.add(str(order["cloid"]).lower())
        stack.extend(_maps(order.get("children")))
    return frozenset(out)


def _maps(v: Any) -> list[Mapping[str, Any]]:
    return [m for m in v if isinstance(m, Mapping)] if isinstance(v, list) else []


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


def _asset(o: Mapping[str, Any]) -> int | None:
    a = o.get("a")
    return a if isinstance(a, int) and not isinstance(a, bool) else None


def _buy(o: Mapping[str, Any]) -> bool | None:
    b = o.get("b")
    return b if isinstance(b, bool) else None


def _cloid(o: Mapping[str, Any]) -> str | None:
    c = o.get("c")
    return str(c).lower() if c else None

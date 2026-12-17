"""The whole validator pass against fakes: a cached builder file, a fake info endpoint, a fake chain."""

import json
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import bittensor as bt
import httpx
import lz4.frame
import pytest
from eth_account import Account

from kokoah_subnet.binding import AcceptedBinding, Binding, encode_binding, sign_binding, sign_unlink
from kokoah_subnet.mechanism import DEFAULT, MinerState
from kokoah_subnet.validator.collect import (
    ValidatorConfig,
    collect_and_score,
    day_index,
    day_strings,
    retry_deadline,
)
from kokoah_subnet.validator.hyperliquid import HyperliquidInfo, day_bounds_ms
from kokoah_subnet.validator.loop import other_subnet, run_config, start_day_for, step
from kokoah_subnet.validator.serve import create_app
from kokoah_subnet.validator.store import Store, profit_key

HK_A, HK_B, OWNER, BURN, VAL = "hkA", "hkB", "hkOwner", "hkBurn", "hkValidator"
EQUITY: dict[str, float] = {}  # address -> recorded account value in the fake history (default $25,000)
PORTFOLIO_FAILS: set[str] = set()  # addresses whose history read fails
HISTORY: dict[str, list[dict[str, Any]]] = {}  # address -> extra fills in its own history (not in the builder file)
OTHER_BUILDER: set[str] = set()  # addresses whose history-only orders paid another builder
EARNED = {"builderRewards": "100000"}
ACCOUNTS: dict[str, Any] = {}  # the accounts of the latest setup (their keys sign the bindings)
LIVE: dict[str, float] = {}  # address -> live account value (default $25,000)
STEP: dict[str, tuple[int, float]] = {}  # address -> (time ms, new value): the recorded value changes then
PNL_DAY: dict[str, float] = {}  # address -> recorded profit over the scored day (default $1,000): spread evenly,
# except the off-market fill's $2,000 (an address without its own HISTORY), which shows from the fill on
GIFT_MS, GIFT = 5_000_000, 2_000.0  # when in the day the off-market fill came (1 BTC at $98,000, the mark $100,000)
LEDGER: dict[str, list[dict[str, Any]]] = {}  # address -> ledger records of the scored day
EXPLORER_FAILS: set[str] = set()  # addresses whose explorer reads fail
TX_LOOKUPS: list[str] = []  # every txDetails hash asked
SUBS: dict[str, list[str]] = {}  # address -> its sub-accounts
FILLS_FAIL: set[str] = set()  # addresses whose fill history read fails
FILLS_READ: list[str] = []  # every address whose fill history was asked
WHOLE: dict[str, float] = {}  # address -> the whole account's value (spot included), when not the perps value
SPOT_GAIN: dict[str, float] = {}  # address -> a spot token's gain through the day (in the whole value and its profit)
NO_PERPS: set[str] = set()  # addresses whose perps account held nothing all week (the exchange makes its windows up)
PERPS_JUST_FUNDED: set[str] = set()  # ... until just now: only the live point shows the money
PERPS_FUNDED_AT: dict[str, int] = {}  # address -> when its perps account was funded after an empty week
PNL_SHIFT: dict[str, float] = {}  # address -> another request's profit baseline (its window's first point moved)
DAY = "2026-10-21"
PREV = "2026-10-20"  # the swap day paid with DAY
DAY_MS = 1792540800000
H = 3_600_000
EARLY = DAY_MS / 1000 + 86_400 + 3600  # an hour after the day ended: before the deadline
OVERDUE = DAY_MS / 1000 + 86_400 + DEFAULT.file_quiet_hours * 3600 + 60  # a missing file is overdue


@dataclass
class _Balance:
    rao: int


@dataclass
class _Neuron:
    uid: int
    hotkey: str
    coldkey: str
    collateral_min: _Balance | None = None
    block_at_registration: int = 0
    validator_permit: bool = False
    last_update: int = 0


@dataclass
class _Metagraph:
    block: int
    tempo: int
    owner_hotkey: str
    neurons: list[_Neuron]
    price: float
    last_step: int | None = None


@dataclass
class _Commitment:
    data: str
    block: int
    encrypted: bool = False


class _FakeChain:
    """Enough of `bt.Subtensor` for the validator: metagraph, commitments, stake, block, execute."""

    def __init__(self, commitments: dict[str, _Commitment], block: int = 10_000) -> None:
        self._block = block
        self._commitments = commitments
        self.executed: list[Any] = []
        self.subnets = self
        self.staking = self
        self.hyperparameters = self
        self.rate_limit = 100
        self.block_times: dict[int, datetime] = {}  # set by a test; others are 12 s a block back from now
        self.neurons_at: dict[int, list[_Neuron]] = {}  # the subnet at an earlier block, when a test sets it
        self.genesis = "0x8f9cf856bf558a14440e75569c9e58594757048d7b3a84b5d25f6bd978263105"  # the test network's
        self.block_info_fails = False
        self.last_step: int | None = None  # the chain's last epoch block (None: an older client without it)
        self.neurons = [
            _Neuron(0, OWNER, "ckOwner"),
            _Neuron(1, HK_A, "ckA", _Balance(10 * 10**9)),
            _Neuron(2, HK_B, "ckB", _Balance(10 * 10**9)),
            _Neuron(3, BURN, "ckBurn"),
            _Neuron(4, VAL, "ckVal", validator_permit=True),
        ]

    async def weights_rate_limit(self, netuid: int, block: int | None = None) -> int:
        return self.rate_limit

    async def _block_hash(self, block: int | None) -> str:
        assert block == 0
        return self.genesis

    async def block_info(self, block: int | None = None) -> Any:
        if self.block_info_fails:
            raise RuntimeError("node unavailable")
        n = self._block if block is None else block
        stamp = self.block_times.get(n) or datetime.now(tz=UTC) - timedelta(seconds=12 * (self._block - n))
        return SimpleNamespace(number=n, timestamp=stamp)

    async def block(self) -> int:
        return self._block

    async def metagraph(self, netuid: int, block: int | None = None, commitments: bool = True) -> _Metagraph:
        neurons = self.neurons_at.get(block, self.neurons) if block is not None else self.neurons
        return _Metagraph(block or self._block, 360, OWNER, list(neurons), 0.5, self.last_step)

    async def commitments(self, netuid: int) -> dict[str, _Commitment]:
        return self._commitments

    async def stake(self, coldkey: str, hotkey: str, netuid: int, block: int | None = None) -> _Balance:
        return _Balance(100 * 10**9 if hotkey == HK_A else 0)

    async def execute(self, intent: Any, wallet: Any) -> bt.ExtrinsicResult:
        self.executed.append(intent)
        return bt.ExtrinsicResult(success=True, message="Success")  # what the pinned SDK returns


@dataclass
class _Hotkey:
    ss58_address: str


@dataclass
class _Wallet:
    hotkey: _Hotkey


WALLET = _Wallet(_Hotkey(VAL))  # the validator's own hotkey, registered as uid 4


def _csv(addr_a: str, addr_b: str) -> str:
    header = (
        "time,user,coin,side,px,sz,crossed,special_trade_type,tif,is_trigger,counterparty,"
        "closed_pnl,twap_id,builder_fee"
    )
    rows = [header]
    for i in range(20):
        side = "B" if i % 2 == 0 else "A"
        rows.append(f"{DAY_MS + i * 60000},{addr_a},BTC,{side},100000,0.5,True,,Ioc,False,0xcafe,0,,12.5")
    for i in range(10):
        side = "B" if i % 2 == 0 else "A"
        rows.append(f"{DAY_MS + i * 90000},{addr_b},ETH,{side},4000,5,False,,Gtc,False,0xbeef,0,,5")
    return "\n".join(rows) + "\n"


def _info_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    t = body["type"]
    if t == "userDetails" and body["user"].lower() in EXPLORER_FAILS:
        return httpx.Response(500, json={"error": "down"})
    if t == "userDetails":
        user = body["user"].lower()
        txs = [
            {
                "hash": f"0xtx{r['tid']}",
                "time": r["time"],
                "user": user,
                "error": None,
                "action": {
                    "type": "order",
                    "orders": [{"c": r["cloid"]}] if r.get("cloid") else [{"a": 0}],
                    "builder": {"b": "0xother" if user in OTHER_BUILDER and r["tid"] >= 1000 else "0xbuilder", "f": 25},
                },
            }
            for r in HISTORY.get(user, [])
        ]
        return httpx.Response(200, json={"type": "userDetails", "txs": txs})
    if t == "txDetails":
        TX_LOOKUPS.append(body["hash"])
        return httpx.Response(200, json={"type": "txDetails", "tx": {}})
    if t == "referral":
        return httpx.Response(200, json=dict(EARNED))
    if t == "extraAgents":
        return httpx.Response(200, json=[])
    if t == "userFillsByTime":
        FILLS_READ.append(body["user"].lower())
        if body["user"].lower() in FILLS_FAIL:
            return httpx.Response(500, json={"error": "down"})
    if t == "userFillsByTime" and body["user"].lower() in HISTORY and body.get("startTime") == DAY_MS:
        return httpx.Response(200, json=HISTORY[body["user"].lower()])
    if t == "userFillsByTime":
        if body["user"].lower().endswith(body["user"].lower()[-4:]) and body.get("startTime") == DAY_MS:
            return httpx.Response(
                200,
                json=[
                    {
                        "coin": "BTC",
                        "px": "98000",
                        "sz": "1",
                        "side": "B",
                        "time": DAY_MS + GIFT_MS,
                        "crossed": True,
                        "fee": "44.1",
                        "closedPnl": "0",
                    },
                ],
            )
        return httpx.Response(200, json=[])
    if t == "clearinghouseState":
        return httpx.Response(
            200,
            json={
                "marginSummary": {"accountValue": str(LIVE.get(body["user"].lower(), 25000.0))},
                "time": DAY_MS + 86_400_000 + 7_200_000,  # read two hours after the day ended
                "assetPositions": [{"position": {"coin": "BTC", "szi": "0.5", "positionValue": "50000"}}],
            },
        )
    if t == "userNonFundingLedgerUpdates":
        return httpx.Response(200, json=LEDGER.get(body["user"].lower(), []))
    if t == "userFees":
        return httpx.Response(200, json={"userCrossRate": "0.00045", "userAddRate": "0.00015"})
    if t == "spotMeta":
        return httpx.Response(
            200, json={"universe": [{"name": "@1155", "tokens": [1, 0], "index": 1155}], "tokens": []}
        )
    if t == "metaAndAssetCtxs":
        return httpx.Response(200, json=[{"universe": [{"name": "TAO"}]}, [{"markPx": "400"}]])
    if t == "candleSnapshot":
        req = body["req"]
        if req["interval"] == "1h":
            hour_px = {"BTC": "100000", "ETH": "4000"}.get(req["coin"], "400")  # TAO otherwise
            hours = [{"t": req["startTime"] + h * 3_600_000, "c": hour_px} for h in range(24)]
            if req["coin"] == "BTC":  # the candle opening at the end time too: the next day's, never the day's end
                hours.append({"t": req["endTime"], "c": "90000"})
            return httpx.Response(200, json=hours)
        px = "100000" if req["coin"] == "BTC" else "4000"
        return httpx.Response(
            200, json=[{"t": req["startTime"] + m * 60_000, "c": px, "v": "50"} for m in range(0, 1440, 1)]
        )  # a deep market: no address makes a quarter of its volume
    if t == "portfolio":
        user = body["user"].lower()
        if user in PORTFOLIO_FAILS:
            return httpx.Response(500, json={"error": "down"})
        hist = {"accountValueHistory": [[DAY_MS - 86_400_000, "24000"]], "pnlHistory": [[DAY_MS - 86_400_000, "0"]]}
        base = EQUITY.get(user, 25_000.0)
        step = STEP.get(user)
        day_pnl = PNL_DAY.get(user, 1_000.0)

        def value_at(ts: int) -> str:
            return str(step[1] if step and ts >= step[0] else base)

        gift = 0.0 if user in HISTORY else GIFT

        def pnl_at(ts: int) -> str:
            spread = (day_pnl - gift) * min(1.0, max(0.0, (ts - DAY_MS) / 86_400_000))
            return str(spread + (gift if ts >= DAY_MS + GIFT_MS else 0.0) + PNL_SHIFT.get(user, 0.0))

        # the 7-day window: a made-up point at the far edge, recorded points every two hours, the live point last
        times = [DAY_MS + h * 7_200_000 for h in range(-24, 18)]
        week = [[DAY_MS - 7 * 86_400_000 + 123, "1"]] + [[ts, value_at(ts)] for ts in times]
        week += [[DAY_MS + 86_400_000 + 3_600_000 + 456, "999999"]]
        week_pnl = [[DAY_MS - 7 * 86_400_000 + 123, "0"]] + [[ts, pnl_at(ts)] for ts in times]
        week_pnl += [[DAY_MS + 86_400_000 + 3_600_000 + 456, "777"]]
        all_time = {"accountValueHistory": [[DAY_MS - 90 * 86_400_000, "1000"]], "pnlHistory": []}
        # the whole account's windows (spot included): its own value, and a spot token's gain on top of the profit
        spot = SPOT_GAIN.get(user, 0.0)

        def through(ts: int) -> float:
            return spot * min(1.0, max(0.0, (ts - DAY_MS) / 86_400_000))

        def whole_at(ts: int) -> str:
            return str((WHOLE[user] if user in WHOLE else float(value_at(ts))) + through(ts))

        whole = [week[0]] + [[ts, whole_at(ts)] for ts in times] + [week[-1]]
        whole_pnl = [week_pnl[0]] + [[ts, str(float(pnl_at(ts)) + through(ts))] for ts in times] + [week_pnl[-1]]
        month = {
            "accountValueHistory": [[DAY_MS - 86_400_000, str(WHOLE.get(user, 24000.0))]],
            "pnlHistory": [[DAY_MS - 86_400_000, "0"]],
        }
        if user in NO_PERPS or user in PERPS_JUST_FUNDED:  # made up: zero points that reach past the day
            week = [[ts, "0.0"] for ts in [t for t, _ in week]]
            week_pnl = [[ts, "0.0"] for ts, _ in week]
            if user in PERPS_JUST_FUNDED:
                week[-1] = [week[-1][0], "5000.0"]
        if user in PERPS_FUNDED_AT:  # nothing held from the week's far edge until the funding, recorded points after it
            funded = PERPS_FUNDED_AT[user]
            week = [[week[0][0], "0"]] + [[ts, v] for ts, v in week[1:] if int(str(ts)) >= funded]
            week_pnl = [[week_pnl[0][0], "0"]] + [[ts, "0"] for ts, _ in week[1:]]
        return httpx.Response(
            200,
            json=[
                ["month", month],
                ["week", {"accountValueHistory": whole, "pnlHistory": whole_pnl}],
                ["allTime", all_time],
                ["perpMonth", hist],
                ["perpWeek", {"accountValueHistory": week, "pnlHistory": week_pnl}],
                ["perpAllTime", all_time],
            ],
        )
    if t == "subAccounts" and body["user"].lower() in SUBS:
        return httpx.Response(200, json=[{"subAccountUser": sub} for sub in SUBS[body["user"].lower()]])
    if t == "subAccounts":
        return httpx.Response(200, content=b"null", headers={"content-type": "application/json"})
    return httpx.Response(400, json={"error": t})


def _setup(tmp_path: Path) -> tuple[ValidatorConfig, Store, HyperliquidInfo, _FakeChain, str, str]:
    EQUITY.clear()
    WHOLE.clear()
    NO_PERPS.clear()
    PERPS_JUST_FUNDED.clear()
    PERPS_FUNDED_AT.clear()
    PNL_SHIFT.clear()
    SPOT_GAIN.clear()
    LIVE.clear()
    STEP.clear()
    PNL_DAY.clear()
    LEDGER.clear()
    EXPLORER_FAILS.clear()
    TX_LOOKUPS.clear()
    SUBS.clear()
    FILLS_FAIL.clear()
    FILLS_READ.clear()
    PORTFOLIO_FAILS.clear()
    HISTORY.clear()
    OTHER_BUILDER.clear()
    EARNED["builderRewards"] = "100000"
    a, b = Account.create(), Account.create()
    ACCOUNTS.update(a=a, b=b)
    cfg = ValidatorConfig(
        network="fake",
        netuid=2,
        builder="0xbuilder",
        data_dir=tmp_path,
        start_day="2026-10-21",  # the cached file is for 2026-10-21; day zero (params) is 2026-10-19
        burn_hotkey=BURN,
        weights_every_blocks=360,
        retry_missing_s=3600,
        retry_grace_hours=0.0,  # the tests set the time of each attempt themselves
    )
    cache = tmp_path / "fills" / "0xbuilder"
    cache.mkdir(parents=True)
    (cache / "20261021.csv.lz4").write_bytes(lz4.frame.compress(_csv(a.address.lower(), b.address.lower()).encode()))
    commitments = {
        HK_A: _Commitment(encode_binding(Binding(a.address, sign_binding(a.key, 2, HK_A, a.address))), 9000),
        HK_B: _Commitment(encode_binding(Binding(b.address, sign_binding(b.key, 2, HK_B, b.address))), 9001),
        OWNER: _Commitment("not a binding", 1),
    }
    store = Store(tmp_path / "v.sqlite")
    hl = HyperliquidInfo(rate_limit_s=0.0, backoff_s=0.0, budget_per_minute=10**9)  # no waiting: pacing is tested apart
    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(_info_handler))
    return cfg, store, hl, _FakeChain(commitments), a.address.lower(), b.address.lower()


async def test_spot_fills_count_from_their_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec 6.9: a spot sell in the builder file is recorded as `spot` and earns nothing before `spot_from`; from it on
    it earns credit like a perpetual fill, clipped against the spot pair's own minute candles, and its notional stays
    out of the day's credited notional (the skill pool's volume)."""
    from kokoah_subnet.validator import schema as S

    async def scored(root: Path, params: Any) -> tuple[Any, Any, dict[str, Any]]:
        cfg, store, hl, chain, addr_a, addr_b = _setup(root)
        rows = _csv(addr_a, addr_b).splitlines()
        rows += [
            f"{DAY_MS + 3_600_000 + i * 60000},{addr_a},@1155,A,4000,1,True,,Ioc,False,0xcafe,0,,1.8" for i in range(2)
        ]
        rows += [f"{DAY_MS + 7_200_000},{addr_a},@1155,A,9000,1,True,,Ioc,False,0xcafe,0,,1.8"]  # off the pair's mark
        (root / "fills" / "0xbuilder" / "20261021.csv.lz4").write_bytes(
            lz4.frame.compress(("\n".join(rows) + "\n").encode())
        )
        result = await collect_and_score(cfg, DAY, store, hl, chain, params)
        with store._engine.connect() as c:
            fills = c.execute(S.fills.select().where(S.fills.c.coin == "@1155")).all()
        day_row = next(m for m in store.miner_days(HK_A) if m["day"] == DAY)
        await hl.close()
        return {r.hotkey: r for r in result.records}[HK_A], fills, day_row

    before, fills, row = await scored(tmp_path, DEFAULT)
    assert len(fills) == 3 and {f.excluded for f in fills} == {"spot"}
    assert before.credited.builder_fee == pytest.approx(before.credited.fills * 12.5)  # the perpetual fills alone
    (tmp_path / "spot").mkdir()
    params = replace(DEFAULT, spot_from=DAY)
    after, fills, row = await scored(tmp_path / "spot", params)
    assert sorted((f.px, f.excluded) for f in fills) == [(4000.0, None), (4000.0, None), (9000.0, "mark_clip")]
    assert after.credited.fills == before.credited.fills + 3
    assert after.credited.builder_fee == pytest.approx(before.credited.builder_fee + 3 * 1.8)  # every spot fee counts
    assert after.credited.notional == pytest.approx(
        before.credited.notional + 3 * 4000.0
    )  # the clipped one at its mark
    assert row["credited_notional"] == pytest.approx(before.credited.notional)  # the skill pool's volume: perpetual
    assert after.credited_perp_notional == pytest.approx(before.credited.notional)


async def test_spot_candles_unread_leave_the_return_known(tmp_path: Path) -> None:
    """A spot pair's minute candles cannot be read past the deadline: its fills go uncounted, and the day's return
    stays known (a spot pair never reaches the return, which is the perps account's profit)."""
    from kokoah_subnet.validator import schema as S

    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    HISTORY[addr_a] = [
        {
            "coin": "@1155", "px": "4000", "sz": "1", "side": "A", "time": DAY_MS + 3_600_000 + i * 60_000,
            "crossed": True, "fee": "4.6", "builderFee": "1.8", "closedPnl": "0", "tid": 500 + i,
            "cloid": f"0xc{i}", "hash": f"0xtx{500 + i}",
        }
        for i in range(2)
    ]  # fmt: skip

    def spot_down(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "candleSnapshot" and body["req"]["coin"] == "@1155":
            return httpx.Response(500, json={"error": "down"})
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(spot_down))
    end = DAY_MS + 86_400_000
    await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, spot_from=DAY), now_ts=end / 1000 + 13 * 3600)
    with store._engine.connect() as c:
        spot = c.execute(S.fills.select().where(S.fills.c.coin == "@1155")).all()
        known = {r.address: r.return_known for r in c.execute(S.equity.select().where(S.equity.c.day == DAY)).all()}
    assert len(spot) == 2 and {f.excluded for f in spot} == {"no_mark"}
    assert known[addr_a]
    await hl.close()


async def test_no_floor_from_its_day(tmp_path: Path) -> None:
    """Spec 7.0: from `no_floor_from` on, an account averaging $50 is eligible; the day before, it is below it."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    EQUITY[addr_a] = 50.0
    result = await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, no_floor_from=DAY))
    record = {r.hotkey: r for r in result.records}[HK_A]
    assert record.eligible and record.credited.fills > 0
    await hl.close()
    (tmp_path / "before").mkdir()
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path / "before")
    EQUITY[addr_a] = 50.0
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert not {r.hotkey: r for r in result.records}[HK_A].eligible
    await hl.close()


async def test_no_smoothing_from_its_day(tmp_path: Path) -> None:
    """Spec 7.1: from `no_smoothing_from` on, the day's credit is the volume weight in full and none of it is carried;
    the record has the weight and the earlier credit in it, the stored state the last weight."""
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    result = await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, no_smoothing_from=DAY))
    record = {r.hotkey: r for r in result.records}[HK_A]
    row = next(m for m in store.miner_days(HK_A) if m["day"] == DAY)
    credit = row["credited_credit"] * row["credit_factor"]
    assert credit > 0 and row["phi_hat"] == pytest.approx(credit) and row["legacy_credit"] == 0.0
    state = store.states_before("2026-10-22")[HK_A]
    assert state.phi_hat == 0.0 and state.last_weight == pytest.approx(credit) == pytest.approx(record.phi_hat)
    await hl.close()
    (tmp_path / "before").mkdir()
    cfg, store, hl, chain, _, _ = _setup(tmp_path / "before")
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    row = next(m for m in store.miner_days(HK_A) if m["day"] == DAY)
    assert row["phi_hat"] == pytest.approx(0.3 * row["credited_credit"] * row["credit_factor"])
    assert store.states_before("2026-10-22")[HK_A].last_weight == 0.0
    await hl.close()


async def test_whole_value_from_its_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """From spec 6.7's day on, an account's value is its whole value: a unified account keeps its collateral in spot,
    so its perps value says little. Eligible on $10,300 though its perps value is $4,000; a spot token's gain is money
    moved, never profit: the day's return is the perps account's profit over the whole value."""
    import kokoah_subnet.validator.store as store_module
    from kokoah_subnet.mechanism.eligibility import day_twr

    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    EQUITY[addr_a] = 4_000.0  # the perps account's value
    WHOLE[addr_a] = 10_300.0  # the whole account's, spot included
    SPOT_GAIN[addr_a] = 300.0  # a spot token's price rises through the day
    # before the day: the perps value, below the floor
    before = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert not {r.hotkey: r for r in before.records}[HK_A].eligible
    # from the day on: the whole value
    (tmp_path / "whole").mkdir()
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path / "whole")
    EQUITY[addr_a], WHOLE[addr_a], SPOT_GAIN[addr_a] = 4_000.0, 10_300.0, 300.0
    params = replace(DEFAULT, whole_value_from=DAY)
    monkeypatch.setattr(store_module, "DEFAULT", params)
    result = await collect_and_score(cfg, DAY, store, hl, chain, params)
    record = {r.hotkey: r for r in result.records}[HK_A]
    assert record.eligible
    end = DAY_MS + 86_400_000
    values = store.equity_points(addr_a, "week", DAY_MS - H, end + H)
    profits = store.equity_points(addr_a, profit_key(DAY), DAY_MS - H, end + H)
    assert values and profits and not store.equity_points(addr_a, "perpWeek", 0, 2**62)
    # the day's value is the whole account's at its end; the spot token's gain is money moved, not profit
    last_day, last_value, _ = store.equity_series(addr_a, 5)[-1]
    assert last_day == DAY and last_value == pytest.approx(10_600.0)
    moves = store._equity_rows(addr_a, 1)[-1][5]
    assert moves is not None
    t = day_twr(values, profits, DAY_MS, end, None, moves)
    assert t is not None and t.profit == pytest.approx(-1000.0)  # the perps account's profit alone
    (r,) = store.returns(addr_a, 5)
    assert r == pytest.approx(min(t.twr, t.profit / t.capital))
    assert -0.1 < r < -0.09  # the loss of 1,000 over about 10,300: the spot gain would have made it about -0.068
    # the day before the switch is backfilled on the perps account's value, as a validator that scored it kept it
    assert store.equity_series(addr_a, 5)[0][:2] == ("2026-10-20", 24000.0)


async def test_the_switch_day_starts_from_the_whole_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The day before the switch was scored on the perps account's value (here 4,000): the switch day's money moved is
    counted from the whole value at its start, not from that, so the jump to the whole value is no deposit."""
    import kokoah_subnet.validator.store as store_module

    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    EQUITY[addr_a], WHOLE[addr_a] = 4_000.0, 10_300.0
    store.put_equity(addr_a, "2026-10-20", 4_000.0, 0.0, offmarket_moves=())  # scored on the perps value
    params = replace(DEFAULT, whole_value_from=DAY)
    monkeypatch.setattr(store_module, "DEFAULT", params)
    await collect_and_score(cfg, DAY, store, hl, chain, params)
    day, value, flows = store.equity_series(addr_a, 5)[-1]
    assert day == DAY and value == pytest.approx(10_300.0)
    # as if the day before had been measured on the whole value (the fake's off-market gift is all that moved); the
    # perps value as the base would have counted the jump from 4,000 to 10,300 as 6,300 moved in on top
    assert flows == pytest.approx(1_000.0)


async def test_a_perps_account_that_held_nothing_made_no_profit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A unified account trading nothing in perps all week: the exchange makes its perps windows up (zeros timed by the
    request). The day is known at once, with no profit, the same for every validator; nothing made up is stored."""
    import kokoah_subnet.validator.store as store_module

    cfg, store, hl, chain, _, addr_b = _setup(tmp_path)
    WHOLE[addr_b] = 10_300.0
    NO_PERPS.add(addr_b)
    params = replace(DEFAULT, whole_value_from=DAY)
    monkeypatch.setattr(store_module, "DEFAULT", params)
    await collect_and_score(cfg, DAY, store, hl, chain, params)
    end = DAY_MS + 86_400_000
    assert store.equity_points(addr_b, profit_key(DAY), 0, 2**62) == [(DAY_MS, 0.0), (end, 0.0)]
    day, value, _ = store.equity_series(addr_b, 5)[-1]
    assert day == DAY and value == pytest.approx(10_300.0)
    # no perps profit: the day's return is only the fake's off-market fill ($2,000 moved in that way) taken off, over
    # the whole value
    assert store.dated_returns(addr_b, 5) == {DAY: pytest.approx(-2_000.0 / 10_300.0)}


async def test_a_perps_account_just_funded_is_waited_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its perps window still made up but the live point showing money: the day waits for the exchange's record until
    the deadline, as for the value's window."""
    import kokoah_subnet.validator.store as store_module

    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    WHOLE[addr_a] = 10_300.0
    PERPS_JUST_FUNDED.add(addr_a)
    params = replace(DEFAULT, whole_value_from=DAY)
    monkeypatch.setattr(store_module, "DEFAULT", params)
    with pytest.raises(RuntimeError, match="does not show its perps account yet"):
        await collect_and_score(cfg, DAY, store, hl, chain, params, now_ts=EARLY)


async def test_a_perps_account_funded_after_an_empty_week_made_no_profit_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Funded during the day after an empty week: no profit before its first recorded point, a zero at the day's
    start, the same as a validator that read the window while it was still made up."""
    import kokoah_subnet.validator.store as store_module

    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    WHOLE[addr_a] = 10_300.0
    PERPS_FUNDED_AT[addr_a] = DAY_MS + 10 * H
    params = replace(DEFAULT, whole_value_from=DAY)
    monkeypatch.setattr(store_module, "DEFAULT", params)
    await collect_and_score(cfg, DAY, store, hl, chain, params)
    assert (DAY_MS, 0.0) in store.equity_points(addr_a, profit_key(DAY), 0, 2**62)


async def test_the_days_before_get_their_own_request_s_profit_points(tmp_path: Path) -> None:
    """A day kept before each day had its own request's profit points (or one missed) gets them from the next request
    whose week covers it whole."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert store.equity_points(addr_a, profit_key(DAY), 0, 2**62)
    before = store.equity_points(addr_a, profit_key("2026-10-20"), 0, 2**62)
    day0 = DAY_MS - 86_400_000
    assert before and before[0][0] < day0 and before[-1][0] > DAY_MS  # the whole day, a point on each side


async def test_a_day_scored_again_keeps_one_request_s_profit_points(tmp_path: Path) -> None:
    """A day scored again (a retried attempt, a later request with its window's first point moved, so another profit
    baseline) keeps that request's points in place of the first one's: never two baselines in one day."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    first = store.equity_points(addr_a, profit_key(DAY), 0, 2**62)
    PNL_SHIFT[addr_a] = -135.0
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    second = store.equity_points(addr_a, profit_key(DAY), 0, 2**62)
    assert [t for t, _ in second] == [t for t, _ in first]
    assert all(v2 == pytest.approx(v1 - 135.0) for (_, v1), (_, v2) in zip(first, second, strict=True))


async def test_the_days_before_keep_their_own_request_s_profit_points(tmp_path: Path) -> None:
    """A day that has its own request's profit points keeps them: a later request never replaces them."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    own = [(DAY_MS - 86_400_000 - H, 7.0), (DAY_MS + H, 7.0)]
    store.put_equity_points(addr_a, profit_key("2026-10-20"), own, "2026-10-20")
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert store.equity_points(addr_a, profit_key("2026-10-20"), 0, 2**62) == own


async def test_a_day_scored_with_its_profit_not_counted_is_never_repaired(tmp_path: Path) -> None:
    """A thin or cut day keeps the points it was scored with: a later request's points could count a profit that day
    must not count, even one scored as a loss (nothing held back)."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    store.put_note("2026-10-20", HK_A, addr_a, "marks", "the day's profit not counted (a loss is): thin market")
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert store.equity_points(addr_a, profit_key("2026-10-20"), 0, 2**62) == []
    assert store.profit_held_back(addr_a, "2026-10-20") and not store.profit_held_back(addr_a, DAY)


async def test_collect_and_score_a_day(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert day_index(cfg, DAY, DEFAULT) == 2 and result.day_index == 2
    records = {r.hotkey: r for r in result.records}
    assert records[HK_A].fees.builder_fee == pytest.approx(250.0) and records[HK_B].fees.builder_fee == pytest.approx(
        50.0
    )
    assert records[HK_B].fees.credit == pytest.approx(50.0)  # maker fills count in full
    assert result.allocation.price_usd == pytest.approx(0.5 * 400)
    assert not records[HK_A].gates_pass  # one day of history cannot pass the gates
    assert records[HK_A].skill_pool_reason is not None and records[HK_A].skill_pay_alpha == 0.0
    # stored: equity, positions, activity, bindings, states, the day's artifact with its file hash
    # the backfilled day, then today; the 2,000-dollar off-market gift (1 BTC bought 2% under the mark) is a flow
    assert store.equity_series(addr_a, 5) == [("2026-10-20", 24000.0, 0.0), (DAY, 25000.0, pytest.approx(2000.0))]
    # the gift's time is kept: the day's return takes it off the step it came in, as money moved in, so the day made
    # its loss of 1,000 (the fake's value stays at 25,000 while its record shows the loss: money moved in each step)
    from kokoah_subnet.mechanism.eligibility import day_twr

    moves = store._equity_rows(addr_a, 1)[-1][5]
    assert moves is not None and [t for t, _ in moves] == [DAY_MS + GIFT_MS] and moves[0][1] == pytest.approx(2000.0)
    end = DAY_MS + 86_400_000
    values = store.equity_points(addr_a, DEFAULT.equity_window, DAY_MS - H, end + H)
    profits = store.equity_points(addr_a, profit_key(DAY), DAY_MS - H, end + H)
    t = day_twr(values, profits, DAY_MS, end, None, moves)
    assert t is not None and t.profit == pytest.approx(-1000.0)
    assert store.returns(addr_a, 5) == [pytest.approx(min(t.twr, t.profit / t.capital))]
    assert -0.04 < store.returns(addr_a, 5)[0] < -0.038
    assert store.position_series([addr_a], [DAY])[addr_a] == {"BTC": [50000.0]}
    assert store.activity_window(addr_a, 30, DAY) == (10, 1, 1_000_000.0)
    assert set(store.bindings()) == {HK_A, HK_B}
    assert set(store.states()) == {HK_A, HK_B}
    published = json.loads(store.day(DAY) or "{}")
    assert published["builder_fills"] == 30 and len(published["builder_file_sha256"]) == 64
    assert published["min_equity_usd"] == 10_000.0  # the day's floor: before `min_equity_from`
    assert published["bindings_refused"] == {} and published["errors"] == {}
    assert BURN not in published["weights"] and published["burn_alpha"] == 0.0  # the whole pool goes to miners
    await hl.close()


async def test_step_scores_then_sets_weights_once_per_tempo(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    now = DAY_MS / 1000 + 86_400 + 600  # ten minutes into the next UTC day
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now)
    assert report["scored"]["day"] == DAY and report["weights"]["ok"]
    assert sorted(report["weights"]["uids"]) == [1, 2]
    assert len(chain.executed) == 1
    # a second pass in the same tempo: nothing scored again, no second submission
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now + 60)
    assert report["scored"] is None and report["weights"] is None
    # a tempo later the same weights are submitted again
    chain._block += 360
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now + 120)
    assert report["weights"]["ok"] and len(chain.executed) == 2
    await hl.close()


async def test_watch_mode_scores_and_records_but_never_submits_weights(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    cfg = ValidatorConfig(**{**cfg.__dict__, "watch": True})
    assert run_config(cfg)["watch"] == "True"  # what the health check reads from the run record
    now = DAY_MS / 1000 + 86_400 + 600
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now)
    assert report["scored"]["day"] == DAY and store.day(DAY) is not None
    assert report["weights"] == {"skipped": "watch mode: weights are never submitted"} and chain.executed == []
    chain._block += 360
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now + 120)
    assert chain.executed == []
    await hl.close()


def test_a_record_serves_one_subnet() -> None:
    assert other_subnet(None, "finney", 39) is None  # a fresh record
    assert other_subnet(("finney", 39), "finney", 39) is None
    assert other_subnet(("finney", 39), "wss://my-node:443", 39) is None  # an endpoint of the same chain
    refused = other_subnet(("test", 385), "finney", 39)
    assert refused and "test netuid 385" in refused and "fresh database" in refused
    assert other_subnet(("test", 385), "finney", 385)  # the same number on another network
    assert other_subnet(("finney", 39), "finney", 40)


def test_the_start_day_is_given_else_remembered_else_yesterday(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    now = DAY_MS / 1000 + 86_400 + 600  # early on the day after DAY
    assert start_day_for(store, "", now) == DAY  # a fresh record starts with yesterday
    assert start_day_for(store, "", now + 5 * 86_400) == DAY  # and remembers it across restarts
    assert start_day_for(store, "2026-10-23", now) == "2026-10-23"  # a given day wins and is remembered
    assert start_day_for(store, "", now) == "2026-10-23"
    store.close()


def test_the_record_remembers_its_subnet(tmp_path: Path) -> None:
    store = Store(tmp_path / "v.sqlite")
    assert store.last_run_subnet() is None
    store.start_run(network="test", netuid=385)
    store.start_run(network="finney", netuid=39)
    assert store.last_run_subnet() == ("finney", 39)
    store.close()


async def test_step_retries_a_missing_file_hourly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kokoah_subnet.validator import collect as collect_module
    from kokoah_subnet.validator.builder_feed import NotPublished

    async def not_published(cfg: Any, day: str) -> Any:
        raise NotPublished(day)

    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    monkeypatch.setattr(collect_module, "fetch_builder_file", not_published)
    now = DAY_MS / 1000 + 86_400 + 600
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now)
    assert report["scored"] == {"day": DAY, "missing": True} and FILLS_READ == []  # waited for, nothing read
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now + 60)
    assert report["scored"] is None  # not retried within the hour
    await hl.close()


def test_day_strings() -> None:
    assert day_strings("2026-10-21", 3) == ["2026-10-19", "2026-10-20", "2026-10-21"]


async def test_serve_reads_the_store(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    app = create_app(store)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://v") as c:
        assert (await c.get("/health")).json() == {"ok": True, "latest_day": DAY}
        assert (await c.get("/days")).json() == [DAY]
        assert (await c.get("/days/latest")).json()["day"] == DAY
        assert (await c.get("/days/2026-01-01")).status_code == 404
        assert len((await c.get("/bindings")).json()) == 2
        board = (await c.get("/leaderboard")).json()
        assert len(board) == 2 and board[0]["volume_usd"] >= board[1]["volume_usd"]
        assert board[0]["days"] == 1 and board[0]["total_volume_usd"] == board[0]["volume_usd"]
        assert board[0]["volume_pay_alpha"] > 0 and board[0]["skill_pay_alpha"] == 0.0
        assert all(r["eligible"] and r["qualified"] and r["avg_equity_usd"] == 25_000.0 for r in board)
        page = await c.get("/")
        assert page.status_code == 200 and "Leaderboard" in page.text and 'fetch("leaderboard")' in page.text
        summary = (await c.get("/summary")).json()
        assert summary["latest_day"] == DAY and summary["days"] == 1
        # each row carries the account's record, and the whole record is one request away
        assert {
            "record_days",
            "return_90d",
            "worst_drop_90d",
            "losing_days_90d",
            "return_days_90d",
            "agent_days",
        } <= set(board[0])
        account = (await c.get(f"/accounts/{board[0]['address']}")).json()
        assert account["hotkey"] == board[0]["hotkey"] and account["linked"] is True
        assert account["days"][-1]["day"] == DAY and account["days"][-1]["scored"] is True
        assert account["record"]["record_days"] == board[0]["record_days"]
        assert (await c.get("/accounts/0x" + "99" * 20)).status_code == 404
        assert (await c.get("/accounts/not-an-address")).status_code == 400
        assert summary["burn_alpha"] == pytest.approx(DEFAULT.miner_pool_alpha - summary["paid_alpha"])
        # planned (the scored day's allocation) and earned (what the chain paid): nothing paid on chain yet
        assert board[0]["planned_alpha"] == board[0]["pay_alpha"] > 0
        assert board[0]["total_planned_alpha"] == board[0]["total_pay_alpha"]
        assert board[0]["earned_alpha"] == 0.0 and board[0]["total_earned_alpha"] == 0.0
        assert summary["planned_alpha"] == summary["paid_alpha"] and summary["earned_alpha"] == 0.0
        assert account["record"]["planned_alpha"] == pytest.approx(board[0]["pay_alpha"])
        assert account["record"]["earned_alpha"] == 0.0 and account["days"][-1]["earned_alpha"] == 0.0
        # the chain pays the hotkey: the interface reports it as earned
        from datetime import datetime

        ran = datetime.fromisoformat(f"{DAY}T12:00:00+00:00")
        assert store.put_epoch(9_999, 27, 360, 0.01, [{"uid": 0, "hotkey": board[0]["hotkey"], "emission": 147.6}], ran)
        paid = (await c.get("/leaderboard")).json()
        row = next(r for r in paid if r["hotkey"] == board[0]["hotkey"])
        assert row["earned_alpha"] == pytest.approx(147.6) and row["total_earned_alpha"] == pytest.approx(147.6)
        assert (await c.get("/summary")).json()["earned_alpha"] == pytest.approx(147.6)
        assert summary["builder_fee_usd"] == pytest.approx(300.0)
        assert "access-control-allow-origin" in {
            k.lower() for k in (await c.get("/summary", headers={"Origin": "https://x"})).headers
        }
    await hl.close()


async def test_the_metagraph_is_recorded_once_per_epoch_of_the_chain_dated_by_its_block(tmp_path: Path) -> None:
    """With the chain's last epoch block the validator records each epoch once, however its passes fall in the
    tempo windows, dated by that block; a newer epoch is recorded again."""
    from kokoah_subnet.validator.loop import chain_step

    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    chain._block, chain.last_step = 10_000, 9_700
    now = DAY_MS / 1000 + 86_400 + 600
    first = await chain_step(cfg, store, chain, WALLET, DAY, now)
    assert first["epoch"]["block"] == 10_000
    chain._block = 10_100  # a later pass in the same epoch (and another tempo window): nothing new
    assert "epoch" not in await chain_step(cfg, store, chain, WALLET, DAY, now + 1_200)
    chain._block, chain.last_step = 10_200, 10_061  # the next epoch ran
    assert (await chain_step(cfg, store, chain, WALLET, DAY, now + 2_400))["epoch"]["block"] == 10_200
    with store._engine.connect() as c:
        from kokoah_subnet.validator import schema as S

        rows = c.execute(S.epochs.select().order_by(S.epochs.c.block)).mappings().all()
    assert [(r["block"], r["step"]) for r in rows] == [(10_000, 9_700), (10_200, 10_061)]
    # dated by the epoch's block, 12 s a block before the pass that read it
    at = rows[0]["at"]
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    assert at.timestamp() == pytest.approx(now - 300 * 12, abs=1)
    await hl.close()


async def test_an_epoch_an_older_release_recorded_is_not_recorded_again(tmp_path: Path) -> None:
    """An older release recorded once per tempo window (its `step` the window, not the epoch's block): after the
    upgrade, an epoch it already read is not added to earned a second time; the next one is."""
    from kokoah_subnet.validator.loop import chain_step

    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    store.put_epoch(10_085, 10_085 // 360, 360, 0.5, [{"uid": 0, "hotkey": HK_A, "emission": 147.6}])
    chain._block, chain.last_step = 10_200, 10_061  # the epoch the older release read at 10,085
    now = DAY_MS / 1000 + 86_400 + 600
    assert "epoch" not in await chain_step(cfg, store, chain, WALLET, DAY, now)
    assert sum(store.earned_by_day([HK_A])[HK_A].values()) == pytest.approx(147.6)  # counted once
    chain._block, chain.last_step = 10_500, 10_421  # the next epoch
    assert (await chain_step(cfg, store, chain, WALLET, DAY, now + 4_320))["epoch"]["block"] == 10_500
    assert store.last_epoch_block() == 10_500
    await hl.close()


async def test_without_a_registered_burn_hotkey_the_owner_hotkey_is_the_fallback(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    cfg = ValidatorConfig(**{**cfg.__dict__, "burn_hotkey": "hkNowhere"})
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    published = json.loads(store.day(DAY) or "{}")
    assert published["burn_hotkey"] == OWNER and result.allocation.burn_alpha == 0.0
    await hl.close()


async def test_step_survives_a_refused_submission(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)

    async def refuse(intent: Any, wallet: Any) -> Any:
        raise RuntimeError("Weights on netuid 2 were last set 11 blocks ago; the rate limit is 100 blocks. Retry.")

    chain.execute = refuse  # type: ignore[method-assign]
    now = DAY_MS / 1000 + 86_400 + 600
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now)
    assert report["weights"]["ok"] is False and "rate limit" in report["weights"]["message"]
    assert store.get_meta("weights:rate_limit") == "100"  # the subnet's hyperparameter
    # the next passes do not try again until a tempo has passed since the failure
    chain._block += 50
    assert (await step(cfg, store, hl, chain, wallet=WALLET, now=now + 60))["weights"] is None
    chain.execute = _FakeChain.execute.__get__(chain)  # type: ignore[method-assign]
    chain._block += 310
    assert (await step(cfg, store, hl, chain, wallet=WALLET, now=now + 120))["weights"]["ok"] is True
    # the failure is on the record and the loop goes on
    with store._engine.connect() as c:
        from kokoah_subnet.validator import schema as S

        rows = c.execute(S.weights_submitted.select()).all()
    assert [r.ok for r in rows] == [False, True]
    await hl.close()


async def test_the_sdk_result_decides_whether_a_submission_counts(tmp_path: Path) -> None:
    """The SDK's result says whether the chain accepted the weights: an accepted one moves `weights:block` on, a
    refused one is recorded as failed and waits a tempo."""
    cfg, store, hl, chain, _, _ = _setup(tmp_path)

    async def refused(intent: Any, wallet: Any) -> bt.ExtrinsicResult:
        return bt.ExtrinsicResult(success=False, message="SettingWeightsTooFast")

    chain.execute = refused  # type: ignore[method-assign]
    now = DAY_MS / 1000 + 86_400 + 600
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now)
    assert report["weights"]["ok"] is False and report["weights"]["message"] == "SettingWeightsTooFast"
    assert store.get_meta("weights:block", "0") == "0" and store.get_meta("weights:failed_block") == str(chain._block)
    chain.execute = _FakeChain.execute.__get__(chain)  # type: ignore[method-assign]
    chain._block += 360
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now + 60)
    assert report["weights"]["ok"] is True and store.get_meta("weights:block") == str(chain._block)
    rows = store.execute_sql("select ok from weights_submitted order by id")
    assert [bool(r["ok"]) for r in rows] == [False, True]
    await hl.close()


async def test_weights_go_out_after_the_chain_was_reset_below_the_recorded_blocks(tmp_path: Path) -> None:
    """The record says weights were set (and once refused) at blocks the chain has not reached: a reset local chain
    or a record moved to another network. Those blocks count as long ago, so weights still go out."""
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    store.set_meta("weights:block", str(chain._block + 50_000))
    store.set_meta("weights:failed_block", str(chain._block + 50_000))
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=DAY_MS / 1000 + 86_400 + 600)
    assert report["weights"]["ok"] is True and store.get_meta("weights:block") == str(chain._block)
    await hl.close()


async def test_an_unregistered_validator_does_not_submit(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    now = DAY_MS / 1000 + 86_400 + 600
    report = await step(cfg, store, hl, chain, wallet=_Wallet(_Hotkey("hkNotHere")), now=now)
    assert report["scored"]["day"] == DAY and "is not registered" in report["weights"]["skipped"]
    assert chain.executed == [] and store.execute_sql("select count(*) as n from weights_submitted") == [{"n": 0}]
    await hl.close()


async def test_catching_up_does_not_submit_each_old_day(tmp_path: Path) -> None:
    """Two days to catch up: the first scored day is submitted (the first submission), the second one scored in the
    same tempo is not, until no older day is pending."""
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    store.put_day("2026-10-20", 1, json.dumps({"weights": {HK_A: 1.0}}))
    store.set_meta("weights:block", str(chain._block))  # weights were set this tempo
    store.set_meta("weights:day", "2026-10-20")
    now = DAY_MS / 1000 + 2 * 86_400 + 600  # 2026-10-21 and 2026-10-22 are pending
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now)
    assert report["scored"]["day"] == DAY and report["weights"] is None and chain.executed == []
    store.put_day("2026-10-22", 3, json.dumps({"weights": {HK_B: 1.0}}))  # caught up
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now + 60)
    assert report["weights"]["day"] == "2026-10-22" and report["weights"]["ok"]
    await hl.close()


async def test_pending_days_are_scored_in_order_and_a_missing_file_blocks(tmp_path: Path) -> None:
    from kokoah_subnet.validator.loop import pending_days

    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    cfg = ValidatorConfig(**{**cfg.__dict__, "start_day": "2026-10-20", "builder_base_url": "http://127.0.0.1:9/none"})
    # two days are due (10-20 and 10-21); 10-20 has no file, so the loop waits on it and never jumps to 10-21
    now = DAY_MS / 1000 + 86_400 + 600
    assert pending_days(store, "2026-10-20", "2026-10-21") == ["2026-10-20", "2026-10-21"]
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now)
    assert report["scored"]["day"] == "2026-10-20" and report["pending_days"] == ["2026-10-20", "2026-10-21"]
    assert store.day("2026-10-21") is None
    await hl.close()


async def test_days_are_scored_only_in_order(tmp_path: Path) -> None:
    from kokoah_subnet.validator.loop import pending_days

    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    cfg = ValidatorConfig(**{**cfg.__dict__, "start_day": "2026-10-20"})
    now = DAY_MS / 1000 + 86_400 + 600
    # 2026-10-20 is pending: asking for 2026-10-21 first is refused, nothing is scored
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=now, day=DAY)
    assert report["scored"] == {"day": DAY, "error": f"{DAY} is out of order: the oldest pending day is 2026-10-20"}
    assert store.days_list() == []
    # an unscored day before the latest scored one is never pending again
    store.put_day(DAY, 2, "{}")
    assert pending_days(store, "2026-10-19", "2026-10-23") == ["2026-10-22", "2026-10-23"]
    await hl.close()


async def test_nothing_is_scored_before_the_start_day(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    cfg = ValidatorConfig(**{**cfg.__dict__, "start_day": "2026-10-25"})  # after yesterday
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=DAY_MS / 1000 + 86_400 + 600)
    assert report["scored"] is None and store.days_list() == []
    await hl.close()


def test_skip_day_refuses_a_day_out_of_order(tmp_path: Path) -> None:
    from kokoah_subnet.validator.skip import skip_day

    store = Store(tmp_path / "o.sqlite")
    store.put_day("2026-10-20", 1, "{}")
    for day in ("2026-10-19", "2026-10-22"):
        with pytest.raises(ValueError, match="the next day to score or close is 2026-10-21"):
            skip_day(store, day, 3, BURN, "never published", DEFAULT)
    assert "closed as skipped" in skip_day(store, "2026-10-21", 2, BURN, "never published", DEFAULT)


def test_skip_day_advances_states_with_zero_credit(tmp_path: Path) -> None:
    from kokoah_subnet.mechanism import MinerState
    from kokoah_subnet.validator.skip import skip_day

    store = Store(tmp_path / "s.sqlite")
    store.put_states({"hk": MinerState(phi_hat=100.0, g=0.5, paid_days=((0, 10.0),))}, day="2026-10-20")
    msg = skip_day(store, "2026-10-21", 2, BURN, "never published", DEFAULT)
    assert "closed as skipped" in msg
    after = store.states()["hk"]
    assert after.phi_hat == pytest.approx(70.0) and after.g == pytest.approx(0.35)
    artifact = json.loads(store.day("2026-10-21") or "{}")
    assert artifact["skipped"] == "never published" and artifact["weights"] == {BURN: 1.0}
    assert "already scored" in skip_day(store, "2026-10-21", 2, BURN, "x", DEFAULT)


async def test_eligibility_through_the_whole_pass(tmp_path: Path) -> None:
    """A new miner qualifies on its third trade (the first two earn nothing); one below $10,000 of average equity
    is recorded but paid nothing and takes no share; the averages and their points are on the record."""
    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    EQUITY[addr_b] = 9_999.0
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    ra, rb = (next(r for r in result.records if r.hotkey == hk) for hk in (HK_A, HK_B))
    assert ra.eligible and ra.qualified and ra.qual_trades == 3 and ra.avg_equity_usd == pytest.approx(25_000.0)
    assert ra.credited.fills == 18 and ra.credited.builder_fee == pytest.approx(18 * 12.5)
    assert ra.pay_alpha > 0
    assert not rb.eligible and rb.ineligible_reason == "average equity below the minimum"
    assert rb.qualified  # trades still count toward qualification
    assert rb.fees.fills == 10 and rb.credited.fills == 0  # recorded, not credited
    assert rb.pay_alpha == 0.0 and rb.volume_pay_alpha == 0.0
    assert store.states()[HK_B].phi_hat == 0.0
    with store._engine.connect() as c:
        from kokoah_subnet.validator import schema as S

        daily = {r.address: r for r in c.execute(S.equity_daily.select()).all()}
        rows = {r.hotkey: r for r in c.execute(S.miner_days.select()).all()}
        points = c.execute(S.equity_points.select().where(S.equity_points.c.address == addr_a)).all()
    assert daily[addr_b].avg_equity_usd == pytest.approx(9_999.0) and daily[addr_a].points == 12
    assert rows[HK_A].eligible is True and rows[HK_A].credited_fills == 18 and rows[HK_A].qual_trades == 3
    assert rows[HK_B].ineligible_reason == "average equity below the minimum"
    assert all(p.value not in (1.0, 999999.0) for p in points)  # the edge and live points were dropped
    await hl.close()


async def test_a_failed_history_read_fails_the_day_instead_of_zeroing_the_trader(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    PORTFOLIO_FAILS.add(addr_a)
    with pytest.raises(RuntimeError, match="portfolio history"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=EARLY)
    assert store.day(DAY) is None  # not scored: the loop retries within the hour
    await hl.close()


async def test_after_the_deadline_a_failed_history_read_costs_that_address_the_day_only(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    PORTFOLIO_FAILS.add(addr_a)
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)  # long past the deadline
    records = {r.hotkey: r for r in result.records}
    assert not records[HK_A].eligible and records[HK_A].pay_alpha == 0.0
    assert records[HK_B].eligible and records[HK_B].pay_alpha > 0
    assert store.execute_sql(f"select stage from errors where day = '{DAY}' and stage = 'portfolio'")
    # unknown, not $0; and no equity row, so the address's history is still backfilled once a read succeeds
    daily = store.execute_sql(f"select avg_equity_usd, note from equity_daily where address = '{addr_a}'")
    assert daily == [{"avg_equity_usd": None, "note": "recorded history unavailable"}]
    assert store.equity_series(addr_a, 5) == []
    await hl.close()


async def test_past_the_deadline_a_failed_own_fill_history_leaves_only_that_return_unknown(tmp_path: Path) -> None:
    """A's own fill history cannot be read, past the deadline: its off-market fills cannot be checked, so A's return
    for the day is unknown; B is scored as usual."""
    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    FILLS_FAIL.add(addr_a)
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)  # long past the deadline
    known = store.execute_sql(f"select address, return_known from equity where day = '{DAY}' order by address")
    assert {r["address"]: bool(r["return_known"]) for r in known} == {addr_a: False, addr_b: True}
    assert {r.hotkey: r for r in result.records}[HK_B].pay_alpha > 0
    await hl.close()


async def test_points_an_earlier_attempt_stored_still_measure_the_day(tmp_path: Path) -> None:
    """The first attempt read A's recorded history (past the day's end) and then failed on its fill history; by the
    retry past the deadline the history read fails. The stored points still give the same average for every
    validator."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    FILLS_FAIL.add(addr_a)
    with pytest.raises(RuntimeError, match="fill history"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=EARLY)
    first = store.execute_sql(f"select avg_equity_usd from equity_daily where address = '{addr_a}'")[0]
    FILLS_FAIL.clear()
    PORTFOLIO_FAILS.add(addr_a)
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert {r.hotkey: r for r in result.records}[HK_A].eligible
    again = store.execute_sql(f"select avg_equity_usd from equity_daily where address = '{addr_a}'")
    assert again == [{"avg_equity_usd": first["avg_equity_usd"]}]
    await hl.close()


async def test_a_retried_day_keeps_its_binding_events(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    PORTFOLIO_FAILS.add(addr_a)
    with pytest.raises(RuntimeError, match="portfolio history"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=EARLY)
    assert store.bindings() == {}  # nothing accepted on a day that was not scored
    PORTFOLIO_FAILS.clear()
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    events = store.execute_sql(f"select event, hotkey from binding_events where day = '{DAY}' order by hotkey")
    assert events == [{"event": "accepted", "hotkey": HK_A}, {"event": "accepted", "hotkey": HK_B}]
    assert set(store.bindings()) == {HK_A, HK_B}
    await hl.close()


async def test_a_failed_address_cancels_the_other_reads(tmp_path: Path) -> None:
    import asyncio

    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    PORTFOLIO_FAILS.add(addr_a)
    cancelled: list[str] = []

    async def slow_b(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "portfolio" and body["user"].lower() == addr_b:
            try:
                await asyncio.Event().wait()  # B's history answers only after A's has failed for good
            except asyncio.CancelledError:
                cancelled.append(addr_b)
                raise
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(slow_b))
    with pytest.raises(RuntimeError, match="portfolio history"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=EARLY)
    assert cancelled == [addr_b] and store.equity_series(addr_b, 5) == []
    await hl.close()


async def test_minute_candles_are_read_once_per_coin(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    asked: list[str] = []

    async def counting(request: httpx.Request) -> httpx.Response:
        import asyncio

        body = json.loads(request.content)
        if body["type"] == "candleSnapshot" and body["req"]["interval"] == "1m":
            asked.append(body["req"]["coin"])
            await asyncio.sleep(0.2)  # a slow answer: the other address asks for the same coin meanwhile
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(counting))
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert sorted(asked) == ["BTC", "ETH"]  # both addresses traded BTC; one read serves both
    await hl.close()


async def test_failed_minute_candles_wait_for_the_deadline_then_leave_the_coin_uncounted(tmp_path: Path) -> None:
    """BTC's minute candles cannot be read: the day waits until the deadline (the clip is an anti-wash rule); after
    it, the BTC builder fills go uncounted, the return of an address that traded BTC is unknown, ETH is untouched."""
    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)

    def btc_down(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "candleSnapshot" and body["req"]["interval"] == "1m" and body["req"]["coin"] == "BTC":
            return httpx.Response(500, json={"error": "down"})
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(btc_down))
    end = DAY_MS + 86_400_000
    with pytest.raises(RuntimeError, match="minute candles of BTC"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 3600)
    assert [e["stage"] for e in store.execute_sql("select stage from errors where level = 'error'")] == ["marks"]
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 13 * 3600)
    records = {r.hotkey: r for r in result.records}
    assert records[HK_A].fees.fills == 0 and records[HK_B].fees.fills == 10  # A traded BTC only, B traded ETH
    excluded = store.execute_sql(f"select distinct excluded from fills where address = '{addr_a}'")
    assert excluded == [{"excluded": "no_mark"}]
    known = store.execute_sql(f"select address, return_known from equity where day = '{DAY}' order by address")
    assert {r["address"]: bool(r["return_known"]) for r in known} == {addr_a: False, addr_b: False}  # both: BTC history
    await hl.close()


@pytest.mark.parametrize("days_late", [5, 3.6, 1])
async def test_a_day_older_than_the_minute_candles_kept_is_settled_at_once(tmp_path: Path, days_late: float) -> None:
    """The exchange keeps only its latest 5000 minute candles. Scored 5 days late, BTC's day answers empty; 3.6 days
    late, its first hours are gone: waiting cannot help and part of a day must not be clipped, so the day is scored at
    once (even inside this validator's retry window) with the BTC builder fills uncounted. A day within reach whose
    answer starts late (a quiet coin) keeps its marks."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    now_ms = DAY_MS + 86_400_000 + int(days_late * 86_400_000)
    kept_from = now_ms - 5000 * 60_000 if days_late > 3.5 else DAY_MS + 16 * 60_000

    def btc_kept(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        req = body.get("req", {})
        if body["type"] == "candleSnapshot" and req["interval"] == "1m" and req["coin"] == "BTC":
            minutes = range(req["startTime"], req["endTime"] + 1, 60_000)
            return httpx.Response(200, json=[{"t": t, "c": "100000"} for t in minutes if t >= kept_from])
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(btc_kept))
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=now_ms / 1000)
    records = {r.hotkey: r for r in result.records}
    lost = store.execute_sql("select message from errors where stage = 'marks' and level = 'error'")
    if days_late > 3.5:
        assert records[HK_A].fees.fills == 0 and records[HK_B].fees.fills == 10  # A traded BTC only, B traded ETH
        excluded = store.execute_sql(f"select distinct excluded from fills where address = '{addr_a}'")
        assert excluded == [{"excluded": "no_mark"}]
        assert [e["message"] for e in lost] == ["minute candles of BTC: older than the exchange keeps"]
    else:
        assert records[HK_A].fees.fills > 0 and lost == []
    await hl.close()


@pytest.mark.parametrize("listed", [False, True])
async def test_a_coin_the_exchange_does_not_list_never_holds_the_day(tmp_path: Path, listed: bool) -> None:
    """BTC's minute candles fail the way the exchange answers a coin it does not list (an error and `null`). Unlisted,
    waiting cannot help: the day is scored at once, with the BTC builder fills uncounted. Listed, the read is waited
    for until the deadline as usual."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)

    def btc_unknown(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "meta":
            names = ["ETH", "TAO", *(["BTC"] if listed else [])]
            return httpx.Response(200, json={"universe": [{"name": n} for n in names]})
        if body["type"] == "candleSnapshot" and body["req"]["interval"] == "1m" and body["req"]["coin"] == "BTC":
            return httpx.Response(500, content=b"null")
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(btc_unknown))
    if listed:
        with pytest.raises(RuntimeError, match="minute candles of BTC"):
            await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=EARLY)
    else:
        result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=EARLY)
        records = {r.hotkey: r for r in result.records}
        assert records[HK_A].fees.fills == 0 and records[HK_B].fees.fills == 10
        excluded = store.execute_sql(f"select distinct excluded from fills where address = '{addr_a}'")
        assert excluded == [{"excluded": "no_mark"}]
    await hl.close()


async def test_a_truncated_cached_file_is_downloaded_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kokoah_subnet.validator import collect

    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    cached = tmp_path / "fills" / "0xbuilder" / "20261021.csv.lz4"
    whole = cached.read_bytes()
    cached.write_bytes(whole[: len(whole) // 2])  # a write cut short
    asked: list[tuple[str, str]] = []

    async def download(builder: str, day: str, base_url: str) -> bytes:
        asked.append((builder, day))
        return whole

    monkeypatch.setattr(collect, "download", download)
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert asked == [("0xbuilder", DAY)] and cached.read_bytes() == whole
    assert sum(r.fees.fills for r in result.records) == 30
    assert [p.name for p in cached.parent.iterdir()] == [cached.name]  # no partial file left behind
    assert cached.stat().st_mode & 0o777 == 0o644  # readable by another validator sharing the cache
    await hl.close()


KO = "0x6b6f0101" + "cd" * 12


def _history_of_file_fills(offset_ms: int = 321) -> list[dict[str, Any]]:
    """Trader A's own history: the 20 fills the file lists (to the millisecond) and four more after midday."""
    out = []
    for i in range(20):
        side = "B" if i % 2 == 0 else "A"
        t = DAY_MS + i * 60000 + offset_ms
        out.append(
            {
                "time": t,
                "coin": "BTC",
                "side": side,
                "px": "100000",
                "sz": "0.5",
                "crossed": True,
                "fee": "35",
                "builderFee": "12.5",
                "tid": 1 + i,
                "cloid": KO[:-4] + f"{i:04x}",
                "closedPnl": "0",
            }
        )
    for i in range(4):
        side = "B" if i % 2 == 0 else "A"
        t = DAY_MS + 15 * 3_600_000 + i * 60000 + offset_ms
        out.append(
            {
                "time": t,
                "coin": "BTC",
                "side": side,
                "px": "100000",
                "sz": "0.5",
                "crossed": True,
                "fee": "35",
                "builderFee": "12.5",
                "tid": 1000 + i,
                "cloid": KO[:-4] + f"{1000 + i:04x}",
                "closedPnl": "0",
            }
        )
    return out


async def test_fills_after_midday_count_from_the_traders_own_history(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    HISTORY[addr_a] = _history_of_file_fills()
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    ra = next(r for r in result.records if r.hotkey == HK_A)
    assert ra.fees.fills == 24 and ra.fees.builder_fee == pytest.approx(300.0)
    assert ra.fees.total_fee == pytest.approx(24 * 35.0)  # exact total fees, matched on the second
    assert ra.credited.fills == 22  # the first two trades qualify but earn nothing
    with store._engine.connect() as c:
        from kokoah_subnet.validator import schema as S

        rows = c.execute(S.fills.select().where(S.fills.c.address == addr_a)).all()
        earned = c.execute(S.builder_rewards.select()).all()
    sources = sorted(r.source for r in rows)
    assert sources.count("both") == 20 and sources.count("history") == 4
    assert all(r.tid is not None and r.cloid.startswith(KO[:-4]) for r in rows)
    assert len(earned) == 1 and earned[0].builder_rewards == 100000.0
    await hl.close()


async def test_a_missing_file_waits_until_the_deadline_then_the_histories_score_the_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kokoah_subnet.validator import collect as collect_module
    from kokoah_subnet.validator.builder_feed import NotPublished

    async def not_published(cfg: Any, day: str) -> Any:
        raise NotPublished(day)

    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    monkeypatch.setattr(collect_module, "fetch_builder_file", not_published)
    HISTORY[addr_a] = _history_of_file_fills()
    end_s = DAY_MS / 1000 + 86_400
    with pytest.raises(NotPublished):  # not overdue yet: waited for, nothing read
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end_s + 3_600)
    assert FILLS_READ == []
    with pytest.raises(NotPublished, match="paid builder fees that day"):  # overdue, but a miner paid builder fees
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=OVERDUE)
    assert store.file(DAY) is None  # nothing recorded of the file while it is waited for
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end_s + 13 * 3_600)
    ra = next(r for r in result.records if r.hotkey == HK_A)
    assert ra.fees.fills == 24 and ra.fees.builder_fee == pytest.approx(300.0)
    assert store.file(DAY) == ("", 0)
    rows = store.execute_sql("select level, message from errors where stage = 'builder file'")
    assert [r["level"] for r in rows] == ["error"] and "paid builder fees that day" in rows[0]["message"]
    await hl.close()


async def test_a_day_no_bound_address_paid_builder_fees_is_scored_once_its_file_is_overdue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exchange writes no file for a day without builder fills, about an hour after the day otherwise. Until the
    file is overdue it is simply waited for, with nothing read. After that, when no bound address's own history shows
    a builder fee that day, the day is scored, and the missing file is a note, not an error, so the health check
    stays green."""
    from kokoah_subnet.validator import collect as collect_module
    from kokoah_subnet.validator.builder_feed import NotPublished
    from kokoah_subnet.validator.health import check

    async def not_published(cfg: Any, day: str) -> Any:
        raise NotPublished(day)

    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    monkeypatch.setattr(collect_module, "fetch_builder_file", not_published)
    with pytest.raises(NotPublished):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=EARLY)  # an hour after the day
    assert FILLS_READ == [] and store.file(DAY) is None
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=OVERDUE)
    assert {r.hotkey for r in result.records} == {HK_A, HK_B}
    assert all(r.fees.fills == 0 for r in result.records)
    assert store.file(DAY) == ("", 0)
    rows = store.execute_sql("select level, message from errors where stage = 'builder file'")
    assert [r["level"] for r in rows] == ["note"] and "shows a builder fee" in rows[0]["message"]
    report = check(store)
    assert not any("errors recorded" in p for p in report["problems"])
    await hl.close()


def _other_traders_file() -> str:
    """A day's file holding only fills of traders no hotkey is bound to."""
    lines = _csv("0x" + "77" * 20, "0x" + "88" * 20).splitlines()
    return "\n".join(lines) + "\n"


async def test_a_quiet_day_pays_the_same_with_a_file_of_other_traders_or_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a day no bound address paid builder fees, a file holds only other traders' fills, and those pay nobody:
    the day scored without it gives every hotkey the same figures as with it."""
    from kokoah_subnet.validator import collect as collect_module
    from kokoah_subnet.validator.builder_feed import NotPublished

    def figures(result: Any) -> list[tuple[Any, ...]]:
        return sorted(
            (r.hotkey, round(r.pay_alpha, 9), r.fees.fills, r.fees.notional, r.qual_trades, r.eligible)
            for r in result.records
        )

    (tmp_path / "file").mkdir()
    cfg, store, hl, chain, _, _ = _setup(tmp_path / "file")
    cache = tmp_path / "file" / "fills" / "0xbuilder" / "20261021.csv.lz4"
    cache.write_bytes(lz4.frame.compress(_other_traders_file().encode()))
    with_file = figures(await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=OVERDUE))
    await hl.close()

    async def not_published(cfg: Any, day: str) -> Any:
        raise NotPublished(day)

    (tmp_path / "none").mkdir()
    cfg, store, hl, chain, _, _ = _setup(tmp_path / "none")
    monkeypatch.setattr(collect_module, "fetch_builder_file", not_published)
    without = figures(await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=OVERDUE))
    await hl.close()
    assert with_file == without and {f[0] for f in without} == {HK_A, HK_B}


async def test_a_day_is_known_quiet_only_from_histories_read_in_full() -> None:
    """Any fill of the day that paid a builder fee counts as activity (the history cannot name the builder); an
    unreadable history, a millisecond left unread or a history the exchange may have cut leaves the day waiting for
    its file."""
    from kokoah_subnet.mechanism.fills import Fill
    from kokoah_subnet.validator.collect import bound_builder_activity
    from kokoah_subnet.validator.hyperliquid import FILLS_KEPT

    end = DAY_MS + 86_400_000

    def fill(t: int, builder_fee: float) -> Fill:
        return Fill(t, "0xa", "BTC", "B", 100_000.0, 0.1, True, builder_fee)

    class History:
        def __init__(self, fills: list[Fill], gaps: list[int] | None = None, fails: bool = False) -> None:
            self.fills, self.gaps, self.fails = fills, gaps or [], fails

        async def fills_by_time(self, user: str, start_ms: int, end_ms: int, gaps: list[int]) -> list[Fill]:
            assert start_ms == DAY_MS and end_ms == end + 3_600_000
            if self.fails:
                raise RuntimeError("down")
            gaps.extend(self.gaps)
            return self.fills

    async def activity(history: History) -> str | None:
        return await bound_builder_activity(history, ["0xa"], DAY_MS, end, end + 3_600_000)  # type: ignore[arg-type]

    assert await activity(History([])) is None
    assert await activity(History([fill(DAY_MS + 1, 0.0)])) is None  # no builder on the order
    assert await activity(History([fill(end, 2.5)])) is None  # after the day: tomorrow's file
    for t, fee in ((DAY_MS, 2.5), (end - 1, 2.5), (DAY_MS + 1, 50.0)):  # a fee above the rate counts too
        assert await activity(History([fill(t, fee)])) == "0xa paid builder fees that day"
    assert "may not hold the whole day" in str(await activity(History([], gaps=[DAY_MS + 5])))
    assert "may not hold the whole day" in str(await activity(History([fill(end + 1, 0.0)] * FILLS_KEPT)))
    assert "unavailable" in str(await activity(History([], fails=True)))


async def test_credited_fees_beyond_what_the_builder_earned_raise_the_alarm(tmp_path: Path) -> None:
    from kokoah_subnet.validator.health import check

    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    EARNED["builderRewards"] = "1"  # the exchange says the builder earned $1; the day credits $300
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    report = check(store)
    assert report["builder_earned_usd"] == 1.0 and report["credited_builder_fees_usd"] > 1.0
    assert any("did not reach the builder" in p for p in report["problems"])
    await hl.close()


async def test_an_order_that_paid_another_builder_is_not_counted(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    HISTORY[addr_a] = _history_of_file_fills()
    OTHER_BUILDER.add(addr_a)  # the four afternoon orders carried someone else's builder code
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    ra = next(r for r in result.records if r.hotkey == HK_A)
    assert ra.fees.fills == 20  # only the fills the file confirms
    with store._engine.connect() as c:
        from kokoah_subnet.validator import schema as S

        rows = c.execute(S.errors.select()).all()
    assert ("builder", "note") in [(r.stage, r.level) for r in rows]  # another builder's orders: routine
    await hl.close()


async def test_a_sealed_machine_agent_is_verified_through_the_whole_pass(tmp_path: Path) -> None:
    """Hotkey A's account trades from a sealed machine (the real harness, a development attestor standing in for
    Google): its binding carries the agent field, the validator challenges the machine and reads the operator's
    released list over HTTP, and the day records A as a verified agent; once the key is released, it is not."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    from kokoah_subnet.agent.attest import DevelopmentAttestor, StaticKeys
    from kokoah_subnet.agent.harness import Harness, HarnessConfig, public_app
    from kokoah_subnet.binding import AgentRef

    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    image, code = "sha256:" + "ab" * 32, "cd" * 32
    machine_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    harness = Harness(
        HarnessConfig(netuid=2, hotkey=HK_A, master=Account.create().address, code_sha256=code, builder="0xbuilder"),
        ACCOUNTS["a"].key,
        DevelopmentAttestor(machine_key, image),
    )
    line = harness.binding()
    assert line["address"] == addr_a
    agent_binding = Binding(line["address"], line["signature"], agent=AgentRef(code, "203.0.113.7", 8080))
    chain._commitments[HK_A] = _Commitment(encode_binding(agent_binding), 9000)
    released: list[dict[str, Any]] = []
    machine = httpx.ASGITransport(app=public_app(harness))

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "203.0.113.7":
            return await machine.handle_async_request(request)
        if request.url.path == "/unlinks":
            return httpx.Response(200, json={"unlinks": []})
        assert request.url.path == "/key-store/released"
        return httpx.Response(200, json={"released": released})

    class Router(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return await route(request)

    cfg = ValidatorConfig(**{**cfg.__dict__, "agent_images": (image,), "agent_service": "https://svc.example"})
    keys = StaticKeys(machine_key.public_key())
    async with httpx.AsyncClient(transport=Router()) as http:
        result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, agent_keys=keys, agent_http=http)
        records = {r.hotkey: r for r in result.records}
        assert records[HK_A].agent_verified and not records[HK_B].agent_verified
        assert records[HK_A].fees.builder_fee == pytest.approx(250.0)  # an agent's fills count like anyone's
        artifact = json.loads(store.day(DAY) or "{}")
        assert next(m for m in artifact["miners"] if m["hotkey"] == HK_A)["agent_verified"] is True
        released.append({"address": addr_a, "released_at": 1.0})  # the miner takes the key out
        again = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, agent_keys=keys, agent_http=http)
        assert not {r.hotkey: r for r in again.records}[HK_A].agent_verified
    await hl.close()


async def test_money_back_from_a_vault_is_not_trading_profit(tmp_path: Path) -> None:
    """B's account value jumps by $5,000 at noon: a vault withdrawal (whose record names the amount as
    `netWithdrawnUsd`), while the exchange's recorded profit stays flat. The day's return is the recorded profit
    over the account value, not the jump."""
    cfg, store, hl, chain, _, addr_b = _setup(tmp_path)
    noon = DAY_MS + 12 * 3_600_000
    STEP[addr_b] = (noon, 30_000.0)
    LIVE[addr_b] = 30_000.0
    PNL_DAY[addr_b] = 2_000.0  # the day's recorded profit: the off-market fill's gain, which the return leaves out
    LEDGER[addr_b] = [
        {
            "time": noon,
            "hash": "0x" + "ab" * 32,
            "delta": {
                "type": "vaultWithdraw",
                "vault": "0x" + "cd" * 20,
                "user": addr_b,
                "requestedUsd": "5000.0",
                "commission": "0.0",
                "closingCost": "0.0",
                "basis": "5000.0",
                "netWithdrawnUsd": "5000.0",
            },
        },
    ]
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert store.dated_returns(addr_b, 5) == {DAY: pytest.approx(0.0)}
    await hl.close()


async def test_the_return_does_not_depend_on_when_a_validator_scores(tmp_path: Path) -> None:
    """Two validators score the same day at different times, with different live account values: the return is
    read from the recorded history at the day's edges, so both get the same."""
    results = []
    for i, live in enumerate((25_000.0, 31_000.0)):
        (tmp_path / f"v{i}").mkdir()
        cfg, store, hl, chain, addr_a, _ = _setup(tmp_path / f"v{i}")
        LIVE[addr_a] = live
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
        results.append(store.dated_returns(addr_a, 5)[DAY])
        await hl.close()
    assert results[0] == pytest.approx(results[1])


async def test_a_day_the_record_does_not_cover_has_no_return(tmp_path: Path) -> None:
    """Without recorded points around the end of the day, the day is waited for until the file deadline (the
    record catches up within hours), then scored without a return: it is never guessed from a live value."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    STEP[addr_a] = (DAY_MS + 22 * 3_600_000, 25_000.0)
    end = DAY_MS + 86_400_000
    import test_validator_loop as me

    original = me._info_handler

    def no_late_points(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if json.loads(request.content)["type"] == "portfolio":
            windows = response.json()
            for name, w in windows:
                if name == "perpWeek":
                    for key in ("accountValueHistory", "pnlHistory"):
                        w[key] = [p for p in w[key] if p[0] < end - 3_600_000] + [w[key][-1]]
            return httpx.Response(200, json=windows)
        return response

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(no_late_points))
    with pytest.raises(RuntimeError, match="does not reach the end"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 3600)
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 13 * 3600)
    assert DAY not in store.dated_returns(addr_a, 5)
    with store._engine.connect() as c:
        from kokoah_subnet.validator import schema as S

        stages = [r.stage for r in c.execute(S.errors.select()).all()]
    assert "daily return" in stages
    await hl.close()


@pytest.mark.parametrize("hours_after", [1, 5])
async def test_an_account_that_held_nothing_all_week_does_not_hold_the_day(tmp_path: Path, hours_after: int) -> None:
    """The exchange keeps no history for an account that never held anything: it makes up evenly spaced zero points
    that end at the request, so they pass the day's end only many hours later. Such an account's day is known at the
    first attempt: its average is zero (below the floor), it has no change, and nothing is recorded as an error. The
    made-up points are timed by the request, so a validator reading an hour after the day and one reading five hours
    after it would store different ones: neither stores any."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    LIVE[addr_a] = 0.0
    asked = DAY_MS + 86_400_000 + hours_after * 3_600_000

    def made_up(days: int) -> dict[str, list[list[Any]]]:
        points = [[asked - days * 86_400_000 + i * days * 8_640_000, "0.0"] for i in range(11)]
        return {"accountValueHistory": points, "pnlHistory": points}

    def nothing_held(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "portfolio" and body["user"].lower() == addr_a:
            windows = [["perpMonth", made_up(30)], ["perpWeek", made_up(7)], ["perpAllTime", made_up(30)]]
            return httpx.Response(200, json=windows)
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(nothing_held))
    now = asked / 1000  # before the deadline
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=now)
    ra, rb = (next(r for r in result.records if r.hotkey == hk) for hk in (HK_A, HK_B))
    assert not ra.eligible and ra.avg_equity_usd == 0.0 and ra.ineligible_reason == "average equity below the minimum"
    for window in ("perpWeek", "perpWeek:pnl", profit_key(DAY)):
        assert store.equity_points(addr_a, window, 0, 2**62) == []
    assert store.equity_points(rb.address, "perpWeek", 0, 2**62)  # a real history is stored as before
    assert rb.eligible and rb.pay_alpha > 0
    daily = store.execute_sql(
        f"select avg_equity_usd, points, origin_ms, note from equity_daily where address = '{addr_a}'"
    )
    assert daily == [
        {"avg_equity_usd": 0.0, "points": 0, "origin_ms": None, "note": "the perps account held nothing all week"}
    ]
    assert store.execute_sql(f"select stage from errors where address = '{addr_a}' and level = 'error'") == []
    assert store.equity_value(addr_a, DAY) == 0.0
    await hl.close()


def _funded_windows(asked: int, funded: int, value: float, origin: int) -> list[Any]:
    """The exchange's windows for an account that held nothing until `funded`: a zero far edge, a zero point just
    before the deposit, recorded points every two hours, the live point last; the all-time window begins at `origin`."""
    recorded = [[funded - 17 * 60_000, "0.0"]] + [[t, str(value)] for t in range(funded, asked, 7_200_000)]

    def window(first: int) -> dict[str, list[list[Any]]]:
        values = [[first, "0.0"], *recorded, [asked, str(value)]]
        return {"accountValueHistory": values, "pnlHistory": [[t, "0.0"] for t, _ in values]}

    return [["perpMonth", window(asked - 30 * 86_400_000)], ["perpWeek", window(asked - 7 * 86_400_000)],
            ["perpAllTime", window(origin)]]  # fmt: skip


@pytest.mark.parametrize("hours_after", [3, 9])
@pytest.mark.parametrize("old_account", [False, True])
async def test_the_day_an_empty_account_is_funded_starts_from_nothing(
    tmp_path: Path, old_account: bool, hours_after: int
) -> None:
    """Funded at 13:54 after an empty week, a brand-new account or an old one alike: the record begins that day, so
    the day counts nothing before it (a known average), starts from a zero value (a known day, its deposit money
    moved in), and nothing is recorded as an error, on every validator alike."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    end = DAY_MS + 86_400_000
    asked, funded = end + hours_after * 3_600_000, DAY_MS + 13 * 3_600_000 + 54 * 60_000  # reads 3 h and 9 h after
    origin = DAY_MS - 200 * 86_400_000 if old_account else funded - 77 * 60_000
    LIVE[addr_a] = 20_000.0

    def funded_day(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "portfolio" and body["user"].lower() == addr_a:
            return httpx.Response(200, json=_funded_windows(asked, funded, 20_000.0, origin))
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(funded_day))
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=asked / 1000)
    (daily,) = store.execute_sql(f"select avg_equity_usd, note from equity_daily where address = '{addr_a}'")
    held = 20_000.0 * ((end - funded) + 17 * 60_000 / 2) / 86_400_000
    assert daily["avg_equity_usd"] == pytest.approx(held) and daily["note"] == "account history begins during the day"
    (row,) = store.execute_sql(
        f"select value, flows, return_known from equity where address = '{addr_a}' and day = '{DAY}'"
    )
    assert row["value"] == pytest.approx(20_000.0) and row["flows"] == pytest.approx(20_000.0) and row["return_known"]
    errors = store.execute_sql(f"select stage from errors where address = '{addr_a}' and level = 'error'")
    assert errors == []
    await hl.close()


async def test_an_account_funded_but_not_yet_recorded_is_waited_for(tmp_path: Path) -> None:
    """A made-up week whose live point shows money: the account was just funded and the exchange has not recorded it
    yet. Nothing of the read is stored, and the day waits for the record."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    asked = DAY_MS + 86_400_000 + 3_600_000
    points = [[asked - 7 * 86_400_000 + i * 60_480_000, "0.0"] for i in range(10)] + [[asked, "20000.0"]]

    def not_recorded(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "portfolio" and body["user"].lower() == addr_a:
            week = {"accountValueHistory": points, "pnlHistory": [[t, "0.0"] for t, _ in points]}
            return httpx.Response(200, json=[["perpMonth", week], ["perpWeek", week], ["perpAllTime", week]])
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(not_recorded))
    with pytest.raises(RuntimeError, match="does not show its money yet"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=asked / 1000)
    for window in ("perpWeek", "perpWeek:pnl", profit_key(DAY)):
        assert store.equity_points(addr_a, window, 0, 2**62) == []
    points[-1][1] = (
        "0.0"  # nothing on the live point either, but the week no longer covers the day: nothing to wait for
    )
    days_late = DAY_MS + 8 * 86_400_000
    for i, p in enumerate(points):
        p[0] = days_late - 7 * 86_400_000 + i * 60_480_000 if i < len(points) - 1 else days_late
    late_cfg = ValidatorConfig(**{**cfg.__dict__, "retry_grace_hours": 3.0})  # a first attempt: not past the deadline
    await collect_and_score(late_cfg, DAY, store, hl, chain, DEFAULT, now_ts=days_late / 1000)
    assert store.equity_points(addr_a, "perpWeek", 0, 2**62) == []
    await hl.close()


def _taker_fills_after_midday(n: int) -> list[dict[str, Any]]:
    """Tiny taker fills after the file's cut, each its own transaction, none of them a Kokoah order."""
    return [
        {
            "time": DAY_MS + 15 * 3_600_000 + i * 1000,
            "coin": "BTC",
            "side": "B" if i % 2 == 0 else "A",
            "px": "100000",
            "sz": "0.0001",
            "crossed": True,
            "fee": "0.007",
            "builderFee": "0.0025",
            "tid": 50_000 + i,
            "hash": f"0x{i:064x}",
            "closedPnl": "0",
        }
        for i in range(n)
    ]


async def test_cheap_tiny_orders_cannot_flood_the_validator_with_lookups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kokoah_subnet.validator import collect

    monkeypatch.setattr(collect, "MAX_TX_LOOKUPS", 30)
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    HISTORY[addr_a] = _history_of_file_fills() + _taker_fills_after_midday(300)
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert len(TX_LOOKUPS) == 30  # the cap, not 300
    assert {r.hotkey: r for r in result.records}[HK_A].pay_alpha > 0  # the day is scored
    with store._engine.connect() as c:
        from kokoah_subnet.validator import schema as S

        messages = [r.message for r in c.execute(S.errors.select()).all()]
    assert any("beyond the daily lookup cap" in m for m in messages)
    await hl.close()


async def test_one_accounts_explorer_failure_affects_only_that_account_after_the_deadline(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    HISTORY[addr_a] = _history_of_file_fills()
    HISTORY[addr_b] = _taker_fills_after_midday(3)
    EXPLORER_FAILS.add(addr_b)
    end = DAY_MS + 86_400_000
    with pytest.raises(RuntimeError, match="unavailable"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 3600)
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 13 * 3600)
    records = {r.hotkey: r for r in result.records}
    assert records[HK_A].credited.fills == 22  # A's day is untouched: its four history fills confirmed as usual
    assert records[HK_B].fees.fills == 10  # B keeps its file fills; its three unconfirmed later fills do not count
    await hl.close()


async def test_a_spec_7_2_day_is_scored_from_the_histories_and_the_recorded_orders(tmp_path: Path) -> None:
    """From spec 7.2 the builder file is never read: a history fill counts once its order traces back to one the
    address signed with Kokoah's builder (all 24 of A's); B's file fills, absent from its history, do not count. The
    file, once it comes, is only compared: B's ten fills show as not counted."""
    from kokoah_subnet.mechanism.fills import parse_builder_csv
    from kokoah_subnet.validator.builder_feed import NotPublished
    from kokoah_subnet.validator.loop import compare_file

    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    HISTORY[addr_a] = _history_of_file_fills()
    params = replace(DEFAULT, recorded_proof_from=DAY)
    with pytest.raises(NotPublished):
        await collect_and_score(cfg, DAY, store, hl, chain, params, now_ts=EARLY - 60)
    result = await collect_and_score(cfg, DAY, store, hl, chain, params, now_ts=EARLY)
    records = {r.hotkey: r for r in result.records}
    assert records[HK_A].fees.fills == 24 and records[HK_A].fees.builder_fee == pytest.approx(300.0)
    assert HK_B not in records or records[HK_B].fees.fills == 0
    assert store.file(DAY) == ("", 0)  # no file read
    assert store.execute_sql(f"select message from errors where stage = 'builder' and day = '{DAY}'") == []
    assert TX_LOOKUPS == []  # the recording held every order
    missed = compare_file(store, DAY, parse_builder_csv(_csv(addr_a, addr_b)))
    assert list(missed) == [addr_b] and missed[addr_b][0] == 10 and missed[addr_b][1] == pytest.approx(50.0)
    rows = store.execute_sql("select address, message from errors where stage = 'file check'")
    assert rows == [{"address": addr_b, "message": "10 builder file fills ($50.00 in fees) not in the day's record"}]
    await hl.close()


async def test_a_spec_7_2_day_refuses_history_fills_of_another_builders_orders(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    HISTORY[addr_a] = _history_of_file_fills()
    OTHER_BUILDER.add(addr_a)  # its four fills after midday came from orders that paid another builder
    result = await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, recorded_proof_from=DAY))
    assert {r.hotkey: r for r in result.records}[HK_A].fees.fills == 20
    notes = store.execute_sql(f"select address, message from errors where stage = 'builder' and day = '{DAY}'")
    assert notes == [{"address": addr_a, "message": "4 history fills not proven as Kokoah orders"}]
    await hl.close()


async def test_a_spec_7_2_day_waits_until_an_hour_after_it_ends(tmp_path: Path) -> None:
    """Every validator starts the day at the same hour, so their reads of the addresses' histories line up."""
    from kokoah_subnet.validator.loop import scoring_due

    cfg, store, hl, _, _, _ = _setup(tmp_path)
    params = replace(DEFAULT, recorded_proof_from=DAY)
    end = DAY_MS / 1000 + 86_400
    assert not scoring_due(cfg, store, end + 3599, DAY, params)
    assert scoring_due(cfg, store, end + 3600, DAY, params)
    assert scoring_due(cfg, store, end + 60, DAY)  # before spec 7.2 a day is tried as soon as it ends
    swap_on = replace(params, swap_from=PREV)  # paying the day before's swaps changes nothing in the hour
    assert not scoring_due(cfg, store, end + 3599, DAY, swap_on)
    assert scoring_due(cfg, store, end + 3600, DAY, swap_on)
    await hl.close()


async def test_the_recheck_compares_a_late_file_with_a_spec_7_2_days_fills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kokoah_subnet.validator import loop

    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    HISTORY[addr_a] = _history_of_file_fills()
    params = replace(DEFAULT, recorded_proof_from=DAY)
    end = DAY_MS / 1000 + 86_400
    await step(cfg, store, hl, chain, wallet=WALLET, params=params, now=end + 3600)  # scored at 01:00, no re-check
    assert store.execute_sql("select count(*) as n from errors where stage = 'file check'") == [{"n": 0}]
    file: bytes = lz4.frame.compress(_csv(addr_a, addr_b).encode())

    async def published(builder: str, day: str, base_url: str) -> bytes:
        assert day == DAY  # the days before were never scored here
        return file

    monkeypatch.setattr(loop, "download", published)
    report = await step(cfg, store, hl, chain, wallet=WALLET, params=params, now=end + 7 * 3600)
    assert report["file_recheck"] == {"day": DAY, "changed": False}
    rows = store.execute_sql("select address, message from errors where stage = 'file check'")
    assert rows == [{"address": addr_b, "message": "10 builder file fills ($50.00 in fees) not in the day's record"}]
    await hl.close()


def _unlinks_service(rows: list[dict[str, Any]], fail: bool = False) -> httpx.AsyncClient:
    def answer(request: httpx.Request) -> httpx.Response:
        if fail:
            return httpx.Response(503)
        assert request.url.path == "/unlinks"
        return httpx.Response(200, json={"unlinks": rows})

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


async def test_an_address_that_unlinked_itself_earns_its_hotkey_nothing_from_its_day(tmp_path: Path) -> None:
    """A's owner signed an unlink the day before: from this day A's hotkey is no longer linked, its commitment is
    refused, and A's trades pay nobody; B is untouched."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    cfg = ValidatorConfig(**{**cfg.__dict__, "agent_service": "https://svc.example"})
    t = DAY_MS - 3_600_000  # an hour before the day starts
    signed = sign_unlink(ACCOUNTS["a"].key, 2, HK_A, addr_a, t)
    forged = sign_unlink(Account.create().key, 2, HK_B, ACCOUNTS["b"].address, t)  # not B's own signature
    rows = [
        {"hotkey": HK_A, "address": addr_a, "time_ms": t, "signature": signed},
        {"hotkey": HK_B, "address": ACCOUNTS["b"].address.lower(), "time_ms": t, "signature": forged},
    ]
    store.put_bindings({HK_A: AcceptedBinding(HK_A, addr_a, 9000, 9000)})  # A was linked before
    async with _unlinks_service(rows) as http:
        result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, agent_http=http)
    assert {r.hotkey for r in result.records} == {HK_B}
    assert HK_A not in store.bindings() and HK_B in store.bindings()
    events = store.execute_sql(f"select event, hotkey, reason from binding_events where day = '{DAY}'")
    assert {"event": "unlinked", "hotkey": HK_A, "reason": "the address ended the link"} in events
    assert {"event": "refused", "hotkey": HK_A, "reason": "the address unlinked itself from this hotkey"} in events
    assert [u.hotkey for u in store.unlinks()] == [HK_A]
    await hl.close()


async def test_a_validator_waits_for_the_unlink_list_until_the_deadline(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    cfg = ValidatorConfig(**{**cfg.__dict__, "agent_service": "https://svc.example"})
    early = DAY_MS / 1000 + 86_400 + 3600  # an hour after the day ended
    async with _unlinks_service([], fail=True) as http:
        with pytest.raises(RuntimeError, match="unlinks unavailable"):
            await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, agent_http=http, now_ts=early)
        late = DAY_MS / 1000 + 86_400 + (DEFAULT.file_deadline_hours + 1) * 3600
        result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, agent_http=http, now_ts=late)
    assert {r.hotkey for r in result.records} == {HK_A, HK_B}
    await hl.close()


async def test_a_validator_back_after_the_deadline_still_retries_a_failed_read_for_a_while(tmp_path: Path) -> None:
    """Back from an outage two days later, a validator's first attempt at a day is already past the file deadline: a
    failed read still fails the attempt for the grace period after that first attempt, then the day is scored."""
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    cfg = ValidatorConfig(**{**cfg.__dict__, "agent_service": "https://svc.example", "retry_grace_hours": 3.0})
    back = DAY_MS / 1000 + 3 * 86_400  # two days after the day ended
    async with _unlinks_service([], fail=True) as http:
        with pytest.raises(RuntimeError, match="unlinks unavailable"):
            await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, agent_http=http, now_ts=back)
        with pytest.raises(RuntimeError, match="unlinks unavailable"):
            await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, agent_http=http, now_ts=back + 2 * 3600)
        result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, agent_http=http, now_ts=back + 4 * 3600)
    assert {r.hotkey for r in result.records} == {HK_A, HK_B}
    await hl.close()


def test_a_backlog_after_an_outage_shares_one_grace_window(tmp_path: Path) -> None:
    """On time, a day waits until its file deadline. Back from a week away, the first pending day gets the grace from
    that first attempt, and every later day of the backlog shares it instead of waiting another grace each."""
    store = Store(tmp_path / "g.sqlite")
    hour = 3600.0

    def end(day: str) -> int:
        return day_bounds_ms(day)[1]

    on_time = end("2026-10-01") / 1000 + 600
    assert (
        retry_deadline(store, "2026-10-01", on_time, end("2026-10-01"), DEFAULT, 3.0)
        == end("2026-10-01") / 1000 + 12 * hour
    )
    nxt = end("2026-10-02") / 1000 + 600  # the next day, attempted on time too: its own file deadline
    assert (
        retry_deadline(store, "2026-10-02", nxt, end("2026-10-02"), DEFAULT, 3.0)
        == end("2026-10-02") / 1000 + 12 * hour
    )
    back = end("2026-10-09") / 1000 + 5 * hour  # away from 10-03 to 10-09
    assert retry_deadline(store, "2026-10-03", back, end("2026-10-03"), DEFAULT, 3.0) == back + 3 * hour
    later = back + 3.5 * hour  # 10-03 was scored after its grace; 10-04 is first attempted now
    assert retry_deadline(store, "2026-10-04", later, end("2026-10-04"), DEFAULT, 3.0) == back + 3 * hour  # shared
    assert retry_deadline(store, "2026-10-04", later + hour, end("2026-10-04"), DEFAULT, 3.0) == back + 3 * hour
    # tried just after the day ended, then away until the evening: the day's window starts again on return
    first = end("2026-10-20") / 1000 + 300
    assert retry_deadline(store, "2026-10-20", first, end("2026-10-20"), DEFAULT, 3.0) == first - 300 + 12 * hour
    evening = first + 20 * hour
    assert retry_deadline(store, "2026-10-20", evening, end("2026-10-20"), DEFAULT, 3.0) == evening + 3 * hour
    assert retry_deadline(store, "2026-10-20", evening + hour, end("2026-10-20"), DEFAULT, 3.0) == evening + 3 * hour
    # attempts that are always more than two hours apart restart the window once, then it ends
    t = evening + 3 * hour
    assert retry_deadline(store, "2026-10-20", t, end("2026-10-20"), DEFAULT, 3.0) == evening + 3 * hour
    assert retry_deadline(store, "2026-10-20", t + 3 * hour, end("2026-10-20"), DEFAULT, 3.0) < t + 3 * hour


def _swap_hotkey_a(store: Store, chain: _FakeChain, registered: tuple[int, int]) -> None:
    """The day before, uid 1 was hotkey A (registered at `registered[0]`), with a smoothed skill of 0.4; today uid 1
    on the same coldkey is hotkey A2 (registered at `registered[1]`), bound to the same account."""
    store.put_neurons(
        "2026-10-20", 9_000, [{"uid": 1, "hotkey": HK_A, "coldkey": "ckA", "block_at_registration": registered[0]}]
    )
    store.put_states({HK_A: MinerState(g=0.4, phi_hat=50.0, qualified=True)}, day="2026-10-20")
    a = ACCOUNTS["a"]
    chain.neurons[1] = _Neuron(1, "hkA2", "ckA", _Balance(10 * 10**9), block_at_registration=registered[1])
    chain._commitments["hkA2"] = _Commitment(
        encode_binding(Binding(a.address, sign_binding(a.key, 2, "hkA2", a.address))), 9500
    )
    del chain._commitments[HK_A]
    # a failed earlier attempt of the same day recorded today's metagraph already: it is not the previous day
    store.put_neurons(
        DAY, 9_900, [{"uid": 1, "hotkey": "hkA2", "coldkey": "ckA", "block_at_registration": registered[1]}]
    )


async def test_a_departed_hotkeys_link_left_on_chain_frees_the_address_for_a_new_hotkey(tmp_path: Path) -> None:
    """Hotkey A left the subnet; the chain keeps its commitment. A new registration on another coldkey links the same
    account: it is accepted, nothing is refused, and A is reported as having left."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    store.put_bindings({HK_A: AcceptedBinding(HK_A, addr_a, 9_000, 9_000)}, day="2026-10-20")
    a = ACCOUNTS["a"]
    chain.neurons[1] = _Neuron(1, "hkN", "ckN", _Balance(10 * 10**9), block_at_registration=9_600)
    chain._commitments["hkN"] = _Commitment(
        encode_binding(Binding(a.address, sign_binding(a.key, 2, "hkN", a.address))), 9_700
    )
    assert HK_A in chain._commitments  # left on chain
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert {hk: b.address for hk, b in store.bindings().items() if hk in (HK_A, "hkN")} == {"hkN": addr_a}
    events = store.execute_sql(f"select event, hotkey from binding_events where day = '{DAY}'")
    assert {"event": "left", "hotkey": HK_A} in events and {"event": "accepted", "hotkey": "hkN"} in events
    assert json.loads(store.day(DAY) or "{}")["bindings_refused"] == {}
    await hl.close()


async def test_a_hotkey_swap_is_detected_between_two_scored_days(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    _swap_hotkey_a(store, chain, (100, 100))
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert store.swaps_through(DAY) == [(DAY, HK_A, "hkA2")]
    events = store.execute_sql(f"select event, hotkey from binding_events where day = '{DAY}'")
    assert {"event": "swapped", "hotkey": "hkA2"} in events
    a2 = next(r for r in result.records if r.hotkey == "hkA2")
    assert a2.g == pytest.approx(0.7 * 0.4 + 0.3 * a2.skill_raw)  # the skill record follows the new hotkey
    assert a2.phi_hat == pytest.approx(0.3 * a2.credited.credit)  # the credit does not
    await hl.close()


async def test_a_retried_day_forgets_a_swap_its_first_attempt_saw(tmp_path: Path) -> None:
    """A failed first attempt recorded a swap; by the retry the earlier metagraph shows a new registration instead,
    so the retried day applies no swap."""
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    _swap_hotkey_a(store, chain, (100, 200))
    store.put_swap(DAY, 1, HK_A, "hkA2", "ckA")  # what the failed first attempt recorded
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert store.swaps_through(DAY) == []
    await hl.close()


async def test_a_new_registration_on_the_same_uid_is_not_a_swap(tmp_path: Path) -> None:
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    _swap_hotkey_a(store, chain, (100, 200))  # uid 1 was deregistered and registered again by the same coldkey
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert store.swaps_through(DAY) == []
    a2 = next(r for r in result.records if r.hotkey == "hkA2")
    assert a2.g == pytest.approx(0.3 * a2.skill_raw)  # a fresh hotkey: no skill record carried over
    await hl.close()


def _noon_days_before(days: int) -> datetime:
    return datetime.fromisoformat(DAY).replace(tzinfo=UTC) - timedelta(days=days) + timedelta(hours=12)


def _bind_days_before(chain: _FakeChain, hotkey: str, days: int, block: int = 5_000) -> None:
    """Move the hotkey's binding to a block whose chain time is noon UTC `days` before DAY."""
    chain._commitments[hotkey] = _Commitment(chain._commitments[hotkey].data, block)
    chain.block_times[block] = _noon_days_before(days)


def _walk(store: Store, address: str, days: int, skip: int | None = None) -> None:
    import random

    rng = random.Random(5)
    value = 25_000.0
    for back in range(days, 0, -1):
        value *= 1 + rng.gauss(0.002, 0.01)
        if back != skip:
            store.put_equity(address, (date.fromisoformat(DAY) - timedelta(days=back)).isoformat(), value, 0.0)


async def test_one_missing_day_keeps_a_long_record_in_the_entry_test(tmp_path: Path) -> None:
    """A's 120 stored days miss one day ten days ago (an account read that failed): the entry test still has its 90
    returns."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    _bind_days_before(chain, HK_A, 130)
    _walk(store, addr_a, 120, skip=10)
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    a = next(r for r in result.records if r.hotkey == HK_A)
    assert a.entry_psr is not None and a.returns_days == 90
    await hl.close()


@pytest.mark.parametrize(("joined", "counted"), [(40, 40), (20, 20), (0, 0)])
async def test_the_skill_record_counts_only_the_days_after_the_binding(
    tmp_path: Path, joined: int, counted: int
) -> None:
    """120 days of history are stored (as a backfill would), but only the returns after the day the binding was
    accepted reach the skill test: a lucky past cannot be brought in, and under 30 days there is no entry."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    _bind_days_before(chain, HK_A, joined)
    _walk(store, addr_a, 120)
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    a = next(r for r in result.records if r.hotkey == HK_A)
    assert a.returns_days == counted
    assert (a.entry_psr is not None) == (counted >= 30)
    assert len(store.returns(addr_a, 200)) == 120  # the history itself stays stored
    await hl.close()


async def test_a_new_registration_starts_a_new_record_from_its_block(tmp_path: Path) -> None:
    """The old link stays on chain while the hotkey is away but no longer counts once it registers again; the link it
    publishes again dates the record, so only the days after it count, the same for every validator."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    _bind_days_before(chain, HK_A, 100)
    old = chain._commitments[HK_A]
    chain.neurons[1].block_at_registration = 7_000
    chain.block_times[7_000] = _noon_days_before(36)
    _walk(store, addr_a, 120)
    store.put_bindings({HK_A: AcceptedBinding(HK_A, addr_a, 5_000, 5_000)}, day="2026-10-20")  # from before
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert HK_A not in {r.hotkey for r in result.records}  # the link from the earlier registration does not count
    events = store.execute_sql(f"select event, hotkey, reason from binding_events where day = '{DAY}'")
    assert {"event": "reregistered", "hotkey": HK_A} in [{k: e[k] for k in ("event", "hotkey")} for e in events]
    refused = json.loads(store.day(DAY) or "{}")["bindings_refused"]
    assert refused == {HK_A: "published before the hotkey's current registration: publish the binding again"}
    chain._commitments[HK_A] = _Commitment(old.data, 7_500)  # published again after registering
    chain.block_times[7_500] = _noon_days_before(35)
    store.put_bindings({HK_A: AcceptedBinding(HK_A, addr_a, 5_000, 5_000)}, day="2026-10-20")  # as if not seen yet
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    seen = [
        (e["event"], e["hotkey"])
        for e in store.execute_sql(f"select event, hotkey from binding_events where day = '{DAY}'")
    ]
    assert ("reregistered", HK_A) in seen and ("accepted", HK_A) in seen and ("migrated", HK_A) not in seen
    a = next(r for r in result.records if r.hotkey == HK_A)
    assert a.returns_days == 35
    row = next(m for m in store.miner_days(HK_A) if m["day"] == DAY)
    assert row["joined_day"] == _noon_days_before(35).strftime("%Y-%m-%d")
    assert store.get_meta("block_day:7500") == row["joined_day"]  # read once, kept
    await hl.close()


async def test_an_unreadable_block_time_fails_the_day_before_the_deadline(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    _bind_days_before(chain, HK_A, 40)
    # the head sits where block 5000 is noon 40 days before DAY at 12 s a block (the estimate's own measure)
    chain._block = 5_000 + int((datetime.now(tz=UTC) - _noon_days_before(40)).total_seconds() / 12)
    _walk(store, addr_a, 120)
    chain.block_info_fails = True
    with pytest.raises(RuntimeError, match="time of block 5000"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=EARLY)
    # after the deadline the estimate stands in (never earlier than the block's real time), and is not kept
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=DAY_MS / 1000 + 3 * 86_400)
    a = next(r for r in result.records if r.hotkey == HK_A)
    row = next(m for m in store.miner_days(HK_A) if m["day"] == DAY)
    assert row["joined_day"] == _noon_days_before(40).strftime("%Y-%m-%d") and a.returns_days == 40
    assert store.get_meta("block_day:5000") is None
    await hl.close()


def _sends(user: str, amounts: dict[str, float]) -> list[dict[str, Any]]:
    """Ledger records of USDC sent from `user` to each address."""
    return [
        {
            "time": DAY_MS + i,
            "hash": f"0x{i:064x}",
            "delta": {
                "type": "send",
                "user": user,
                "destination": to,
                "token": "USDC",
                "amount": str(usd),
                "usdcValue": str(usd),
            },
        }
        for i, (to, usd) in enumerate(amounts.items())
    ]


async def test_dust_transfers_cannot_push_a_sub_account_out_of_the_linked_reads(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    sub = "0x" + "ff" * 20
    SUBS[addr_a] = [sub]
    dust = {f"0x{i:040x}": 0.01 for i in range(1, 31)}  # 30 addresses that sort before the sub-account
    partner = "0x" + "ee" * 20
    LEDGER[addr_a] = _sends(addr_a, {**dust, partner: 5_000.0})
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    linked = [u for u in FILLS_READ if u not in (addr_a, ACCOUNTS["b"].address.lower())]
    assert len(linked) == DEFAULT.max_linked_accounts and linked[:2] == [sub, partner]
    messages = [e["message"] for e in store.execute_sql("select message from errors")]
    assert "7 linked accounts beyond the cap not read" in messages
    await hl.close()


async def test_one_linked_account_read_failure_does_not_skip_the_others(tmp_path: Path) -> None:
    """A sent money to two accounts: the first one's fills cannot be read. Until the deadline the day waits; after
    it, the second account's fills are still read and name the counterparty of A's afternoon trade."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    HISTORY[addr_a] = _history_of_file_fills()
    broken, partner = "0x" + "e1" * 20, "0x" + "e2" * 20
    LEDGER[addr_a] = _sends(addr_a, {broken: 9_000.0, partner: 5_000.0})
    FILLS_FAIL.add(broken)
    HISTORY[partner] = [dict(HISTORY[addr_a][-1], side="B", cloid=None)]  # the other side of A's last trade
    end = DAY_MS + 86_400_000
    with pytest.raises(RuntimeError, match="linked to"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 3600)
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 13 * 3600)
    traded = store.execute_sql(f"select counterparty, excluded from fills where tid = 1003 and address = '{addr_a}'")
    assert traded == [{"counterparty": partner, "excluded": "cluster"}]  # a transfer partner: the same cluster
    await hl.close()


async def test_transfers_from_a_rival_cannot_join_a_miner_to_its_counterparty(tmp_path: Path) -> None:
    """Miner B sends a dollar to miner A and a dollar to the account A trades against. A transfer links only the two
    sides that made it: B is linked to each, never A to its counterparty through B, so A's trade still counts."""
    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    HISTORY[addr_a] = _history_of_file_fills()
    maker = "0x" + "e2" * 20
    LEDGER[addr_b] = _sends(addr_b, {addr_a: 1.0, maker: 1.0})
    HISTORY[maker] = [dict(HISTORY[addr_a][-1], side="B", cloid=None)]  # the other side of A's last trade
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    traded = store.execute_sql(f"select counterparty, excluded from fills where tid = 1003 and address = '{addr_a}'")
    assert traded == [{"counterparty": maker, "excluded": None}]
    ra = next(r for r in result.records if r.hotkey == HK_A)
    assert ra.fees.fills == 24  # every fill of A counts
    await hl.close()


async def test_a_fill_that_needed_a_failed_linked_read_goes_uncounted(tmp_path: Path) -> None:
    """The only linked account on the other side of A's afternoon trade cannot be read: after the deadline, A's
    history fills with no named counterparty go uncounted; the fills the file names stay as they were."""
    cfg, store, hl, chain, addr_a, _ = _setup(tmp_path)
    HISTORY[addr_a] = _history_of_file_fills()
    broken = "0x" + "e1" * 20
    LEDGER[addr_a] = _sends(addr_a, {broken: 9_000.0})
    FILLS_FAIL.add(broken)
    HISTORY[broken] = [dict(HISTORY[addr_a][-1], side="B", cloid=None)]  # the other side of A's last trade
    end = DAY_MS + 86_400_000
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 13 * 3600)
    ra = next(r for r in result.records if r.hotkey == HK_A)
    assert ra.fees.fills == 20 and ra.credited.fills == 18  # the four history-only fills are not counted
    rows = store.execute_sql(f"select tid, excluded from fills where address = '{addr_a}' and tid >= 1000")
    assert sorted((r["tid"], r["excluded"]) for r in rows) == [(1000 + i, "unchecked_counterparty") for i in range(4)]
    messages = [e["message"] for e in store.execute_sql("select message from errors where stage = 'clusters'")]
    assert any("fills of" in m for m in messages) and "4 fills uncounted: their counterparty could not be checked" in (
        messages
    )
    assert store.activity_window(addr_a, 30, DAY)[2] == pytest.approx(1_000_000.0)  # the file's 20 fills only
    await hl.close()


async def test_a_failed_transfer_read_keeps_the_sub_accounts_and_leaves_open_counterparties_uncounted(
    tmp_path: Path,
) -> None:
    """A's ledger cannot be read after the deadline: its sub-account stays in its cluster, and every fill of A
    whose counterparty is not a bound address goes uncounted (it may be a transfer partner). B is untouched."""
    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    sub = "0x" + "ff" * 20
    SUBS[addr_a] = [sub]

    def ledger_down(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "userNonFundingLedgerUpdates" and body["user"].lower() == addr_a:
            return httpx.Response(500, json={"error": "down"})
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(ledger_down))
    end = DAY_MS + 86_400_000
    with pytest.raises(RuntimeError, match="transfer partners"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 3600)
    result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 13 * 3600)
    records = {r.hotkey: r for r in result.records}
    assert records[HK_A].fees.fills == 0 and records[HK_B].fees.fills == 10
    excluded = store.execute_sql(f"select distinct excluded from fills where address = '{addr_a}'")
    assert excluded == [{"excluded": "unchecked_counterparty"}]
    edges = store.execute_sql(f"select b, source from cluster_edges where a = '{addr_a}'")
    assert edges == [{"b": sub, "source": "subaccount"}]
    await hl.close()


async def test_a_failed_pass_does_not_end_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The chain connection drops during a pass: the failure is recorded, the connection is opened again and the
    next pass runs."""
    import asyncio

    import bittensor as bt

    from kokoah_subnet.validator import loop

    opened: list[str] = []

    class Subtensor:
        def __init__(self, network: str) -> None:
            opened.append(network)

        async def __aenter__(self) -> str:
            return f"client {len(opened)}"

        async def __aexit__(self, *exc: object) -> None:
            return None

    passes: list[str] = []

    async def one_pass(
        cfg: Any, store: Any, client: str, wallet: Any, target: str, now: Any = None, params: Any = None
    ) -> Any:
        passes.append(client)
        if len(passes) == 1:
            raise RuntimeError("websocket closed")
        raise asyncio.CancelledError  # ends the test's loop

    monkeypatch.setattr(bt, "Subtensor", Subtensor)
    monkeypatch.setattr(bt, "Wallet", lambda **_: WALLET)
    monkeypatch.setattr(loop, "chain_step", one_pass)
    monkeypatch.setattr(loop, "scoring_due", lambda *a, **k: False)  # nothing to score: no connection of its own
    cfg = ValidatorConfig(network="fake", netuid=2, builder="0xbuilder", data_dir=tmp_path, poll_s=0)
    with pytest.raises(asyncio.CancelledError):
        await loop.run(cfg)
    assert passes == ["client 1", "client 2"] and opened == ["fake", "fake"]
    store = Store(tmp_path / "validator.sqlite")
    assert store.execute_sql("select message from errors where stage = 'loop'") == [{"message": "websocket closed"}]
    assert store.execute_sql("select count(*) as n from runs") == [{"n": 1}]


async def test_weights_go_out_every_pass_while_a_long_scoring_pass_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A scoring pass that takes long (heavy hotkeys, a slow exchange) runs beside the loop on a connection of its
    own: every pass of the loop still records the tempo and submits the weights, and the scoring pass's result is
    reported once it is done."""
    import asyncio
    import logging

    import bittensor as bt

    from kokoah_subnet.validator import loop

    opened: list[str] = []

    class Subtensor:
        def __init__(self, network: str) -> None:
            opened.append(network)

        async def __aenter__(self) -> str:
            return f"client {len(opened)}"

        async def __aexit__(self, *exc: object) -> None:
            return None

    release = asyncio.Event()
    scored_with: list[str] = []

    async def slow_score(
        cfg: Any, store: Any, hl: Any, client: str, params: Any, now: Any = None, day: Any = None, **kw: Any
    ) -> Any:
        scored_with.append(client)
        await release.wait()
        return {"scored": {"day": DAY, "paid": 1.0, "burn": 0.0}}

    chain_passes: list[str] = []

    async def chain(
        cfg: Any, store: Any, client: str, wallet: Any, target: str, now: Any = None, params: Any = None
    ) -> Any:
        chain_passes.append(client)
        if len(chain_passes) == 3:
            release.set()  # the scoring pass finishes while the loop goes on
        if len(chain_passes) == 6:
            raise asyncio.CancelledError  # ends the test's loop
        return {"weights": {"day": "earlier", "ok": True}}

    due = iter([True] + [False] * 10)
    monkeypatch.setattr(bt, "Subtensor", Subtensor)
    monkeypatch.setattr(bt, "Wallet", lambda **_: WALLET)
    monkeypatch.setattr(loop, "score_step", slow_score)
    monkeypatch.setattr(loop, "chain_step", chain)
    monkeypatch.setattr(loop, "scoring_due", lambda *a, **k: next(due))
    cfg = ValidatorConfig(network="fake", netuid=2, builder="0xbuilder", data_dir=tmp_path, poll_s=0)
    caplog.set_level(logging.INFO, logger="kokoah_subnet.validator")
    with pytest.raises(asyncio.CancelledError):
        await loop.run(cfg)
    steps = [r.getMessage() for r in caplog.records if r.getMessage().startswith("step: ")]
    reports = [json.loads(m.removeprefix("step: ")) for m in steps]
    assert scored_with == ["client 2"] and chain_passes == ["client 1"] * 6  # scoring on a connection of its own
    assert all(r["weights"] == {"day": "earlier", "ok": True} for r in reports)  # weights every pass
    assert [r["scored"] for r in reports].count({"day": DAY, "paid": 1.0, "burn": 0.0}) == 1  # reported once done
    assert reports[0]["scored"] is None and reports[1]["scored"] is None  # not while it ran


async def test_a_scoring_pass_that_raises_is_reported_and_the_next_one_starts() -> None:
    import asyncio

    from kokoah_subnet.validator.loop import BackgroundScoring

    runs: list[int] = []

    async def scoring_pass() -> dict[str, Any]:
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("websocket closed")
        return {"scored": {"day": DAY, "missing": True}}

    scorer = BackgroundScoring(scoring_pass)
    assert scorer.poll() == {}  # started
    await asyncio.sleep(0)
    assert scorer.poll() == {"scored": {"error": "websocket closed"}}  # reported, and the next one started
    await asyncio.sleep(0)
    assert scorer.poll() == {"scored": {"day": DAY, "missing": True}}
    await scorer.close()
    assert len(runs) == 2  # the third pass was started, and stopped on close before it ran


async def test_closing_stops_a_running_scoring_pass() -> None:
    import asyncio

    from kokoah_subnet.validator.loop import BackgroundScoring

    started, stopped = asyncio.Event(), asyncio.Event()

    async def endless() -> dict[str, Any]:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return {}

    scorer = BackgroundScoring(endless)
    scorer.poll()
    await started.wait()
    await scorer.close()
    assert stopped.is_set()


def test_the_run_record_hides_the_database_password(tmp_path: Path) -> None:
    from kokoah_subnet.validator.loop import run_config

    url = "postgresql+psycopg://kokoah:s3cret-pw@127.0.0.1:48110/kokoah_subnet"
    cfg = ValidatorConfig(network="test", netuid=385, builder="0xbuilder", data_dir=tmp_path, db_url=url)
    config = run_config(cfg)
    assert "s3cret-pw" not in json.dumps(config)
    assert config["db_url"] == "postgresql+psycopg://kokoah:***@127.0.0.1:48110/kokoah_subnet"
    assert config["netuid"] == "385" and "extra" not in config
    assert run_config(ValidatorConfig(network="test", netuid=1, builder="0xb", data_dir=tmp_path))["db_url"] == ""


def test_runs_recorded_with_a_password_have_it_hidden_by_the_migration(tmp_path: Path) -> None:
    from sqlalchemy import text

    from kokoah_subnet.validator.migrations import STEPS

    path = tmp_path / "old.sqlite"
    store = Store(path)
    url = "postgresql+psycopg://kokoah:s3cret-pw@127.0.0.1:48110/kokoah_subnet"
    store.start_run(network="test", netuid=385, config={"db_url": url, "netuid": "385"})
    with store._engine.begin() as c:  # a record from before the step
        c.execute(text("UPDATE meta SET value = '9' WHERE key = 'schema_version'"))
    store.close()
    again = Store(path)
    assert again.migrations_applied[0] == f"10: {STEPS[9][1]}"
    (row,) = again.execute_sql("select config from runs")
    config = json.loads(row["config"]) if isinstance(row["config"], str) else row["config"]
    assert config == {"db_url": "postgresql+psycopg://kokoah:***@127.0.0.1:48110/kokoah_subnet", "netuid": "385"}


async def test_the_file_recheck_waits_an_hour_between_tries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kokoah_subnet.validator import loop
    from kokoah_subnet.validator.builder_feed import NotPublished

    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    tries: list[float] = []

    async def unpublished(builder: str, day: str, base_url: str) -> bytes:
        tries.append(1.0)
        raise NotPublished(day)

    monkeypatch.setattr(loop, "download", unpublished)
    late = DAY_MS / 1000 + 86_400 + 7 * 3600  # 07:00 UTC the next day
    await step(cfg, store, hl, chain, wallet=WALLET, now=late)  # scores the day, then the first re-check
    for minutes in (1, 2, 30):
        await step(cfg, store, hl, chain, wallet=WALLET, now=late + minutes * 60)
    assert len(tries) == 1  # not once a pass
    await step(cfg, store, hl, chain, wallet=WALLET, now=late + 3700)
    assert len(tries) == 2
    await hl.close()


async def test_a_file_published_after_scoring_is_recorded_as_such(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kokoah_subnet.validator import loop

    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    late = DAY_MS / 1000 + 86_400 + 600  # scored before 06:00 UTC: no re-check yet
    await step(cfg, store, hl, chain, wallet=WALLET, now=late)
    store.put_file(DAY, "", 0)  # as if the day had been scored past the deadline without a file

    async def published(builder: str, day: str, base_url: str) -> bytes:
        return b"the late file"

    monkeypatch.setattr(loop, "download", published)
    report = await step(cfg, store, hl, chain, wallet=WALLET, now=late + 7 * 3600)
    assert report["file_recheck"] == {"day": DAY, "changed": False}
    rows = store.execute_sql("select level, message from errors where stage = 'file recheck'")
    assert len(rows) == 1 and rows[0]["level"] == "note" and rows[0]["message"].startswith("published after scoring")
    await hl.close()


async def test_a_coin_whose_volume_is_mostly_the_address_s_own_counts_its_loss_but_not_its_profit(
    tmp_path: Path,
) -> None:
    """In a coin almost nobody else traded, the minute marks are the address's own prices (and its counterparty's),
    so they say nothing about what the account made there. The day stays known, since a day left out would hide a
    loss: a profit counts as nothing, a loss counts in full; its fees still count."""
    # the recorded profit, and what the return counts of it (the 2,000-dollar off-market gift is removed first)
    for pnl, expected in ((5_000.0, 0.0), (-1_500.0, -3_500.0)):
        sub = tmp_path / f"pnl{int(pnl)}"
        sub.mkdir()
        cfg, store, hl, chain, addr_a, addr_b = _setup(sub)
        PNL_DAY[addr_a] = pnl

        def thin_btc(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            req = body.get("req", {})
            if body["type"] == "candleSnapshot" and req.get("interval") == "1m" and req.get("coin") == "BTC":
                candles = [{"t": req["startTime"] + m * 60_000, "c": "100000", "v": "0.00001"} for m in range(1440)]
                return httpx.Response(200, json=candles)  # about $1,440 of BTC traded all day
            return _info_handler(request)

        hl._client = httpx.AsyncClient(transport=httpx.MockTransport(thin_btc))
        try:
            result = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
        finally:
            PNL_DAY.pop(addr_a, None)
            await hl.close()
        records = {r.hotkey: r for r in result.records}
        assert records[HK_A].fees.fills > 0  # the builder fees were paid: they count
        series = store.equity_series(addr_a, 5)
        (_, v0, _), (_, v1, moved) = series[-2], series[-1]
        assert v1 - v0 - moved == pytest.approx(expected, abs=1e-6)
        notes = store.execute_sql(f"select message from errors where address = '{addr_a}' and stage = 'marks'")
        assert any("profit not counted" in n["message"] for n in notes)


async def test_failed_reads_of_the_day_s_end_wait_for_the_deadline_then_leave_the_positions_out(tmp_path: Path) -> None:
    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    end = DAY_MS + 86_400_000

    def since_end_down(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "userFillsByTime" and body.get("startTime") == end and body["user"].lower() == addr_a:
            return httpx.Response(500, json={"error": "down"})
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(since_end_down))
    with pytest.raises(RuntimeError, match="since the day's end"):
        await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 3600)
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 13 * 3600)
    held = store.position_series([addr_a, addr_b], [DAY])
    assert held[addr_a] == {} and held[addr_b] == {"BTC": [50000.0]}  # only the address that could not be read
    await hl.close()


async def test_a_day_whose_later_fills_cannot_be_read_counts_its_loss_but_not_its_profit(tmp_path: Path) -> None:
    """Past the deadline, a validator that cannot read the fills since the day ended cannot tell whether the day's own
    were cut: its loss counts, its profit does not."""
    end = DAY_MS + 86_400_000
    # the recorded profit, and what the return counts of it (the 2,000-dollar off-market gift is removed first)
    for pnl, expected in ((5_000.0, 0.0), (-1_500.0, -3_500.0)):
        sub = tmp_path / f"pnl{int(pnl)}"
        sub.mkdir()
        cfg, store, hl, chain, addr_a, addr_b = _setup(sub)

        def since_end_down(request: httpx.Request, a: str = addr_a) -> httpx.Response:
            body = json.loads(request.content)
            if body["type"] == "userFillsByTime" and body.get("startTime") == end and body["user"].lower() == a:
                return httpx.Response(500, json={"error": "down"})
            return _info_handler(request)

        PNL_DAY[addr_a] = pnl
        hl._client = httpx.AsyncClient(transport=httpx.MockTransport(since_end_down))
        try:
            await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT, now_ts=end / 1000 + 13 * 3600)
        finally:
            PNL_DAY.pop(addr_a, None)
            await hl.close()
        (_, v0, _), (_, v1, moved) = store.equity_series(addr_a, 5)[-2:]
        assert v1 - v0 - moved == pytest.approx(expected, abs=1e-6)
        notes = store.execute_sql(f"select message from errors where address = '{addr_a}' and stage = 'fill history'")
        assert any("could not be read" in n["message"] for n in notes)


async def test_positions_are_left_out_when_the_fills_since_the_day_s_end_may_be_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kokoah_subnet.validator import collect

    monkeypatch.setattr(collect, "FILLS_KEPT", 1)  # the exchange holds this many fills of an address
    cfg, store, hl, chain, addr_a, addr_b = _setup(tmp_path)
    end = DAY_MS + 86_400_000
    later = [{"coin": "BTC", "px": "100000", "sz": "0.1", "side": "B", "time": end + 60_000, "crossed": True,
              "fee": "1", "closedPnl": "0", "startPosition": "0.4", "hash": "0x1", "tid": 9}]  # fmt: skip

    def busy(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "userFillsByTime" and body.get("startTime") == end and body["user"].lower() == addr_a:
            return httpx.Response(200, json=later)
        return _info_handler(request)

    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(busy))
    await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    assert store.position_series([addr_a], [DAY])[addr_a] == {}
    notes = store.execute_sql(f"select message from errors where address = '{addr_a}' and stage = 'positions'")
    assert any("left out" in n["message"] for n in notes)
    await hl.close()


async def test_a_day_the_exchange_may_have_cut_counts_its_loss_but_not_its_profit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Thousands of fills after the day ends can push the day's own fills beyond what the exchange keeps, and the
    thin-coin and off-market checks with them: such a day keeps its loss and loses its profit, like a thin one; its
    positions are still recorded (the fills since are few)."""
    from kokoah_subnet.validator import collect

    monkeypatch.setattr(collect, "FILLS_KEPT", 2)  # the day's one fill and one in the hour after make two
    end = DAY_MS + 86_400_000
    # the recorded profit, and what the return counts of it (the 2,000-dollar off-market gift is removed first)
    for pnl, expected in ((5_000.0, 0.0), (-1_500.0, -3_500.0)):
        sub = tmp_path / f"pnl{int(pnl)}"
        sub.mkdir()
        cfg, store, hl, chain, addr_a, addr_b = _setup(sub)
        later = [{"coin": "ETH", "px": "4000", "sz": "0.1", "side": "B", "time": end + 60_000, "crossed": True,
                  "fee": "1", "closedPnl": "0", "startPosition": "0", "hash": "0x2", "tid": 10}]  # fmt: skip

        def busy(request: httpx.Request, a: str = addr_a, fills: list[Any] = later) -> httpx.Response:
            body = json.loads(request.content)
            if body["type"] == "userFillsByTime" and body.get("startTime") == end and body["user"].lower() == a:
                return httpx.Response(200, json=fills)
            return _info_handler(request)

        PNL_DAY[addr_a] = pnl
        hl._client = httpx.AsyncClient(transport=httpx.MockTransport(busy))
        try:
            await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
        finally:
            PNL_DAY.pop(addr_a, None)
            await hl.close()
        (_, v0, _), (_, v1, moved) = store.equity_series(addr_a, 5)[-2:]
        assert v1 - v0 - moved == pytest.approx(expected, abs=1e-6)  # a profit not counted, a loss kept
        assert store.position_series([addr_a], [DAY])[addr_a] != {}


async def test_a_validator_that_reads_later_never_counts_a_profit_it_could_not_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The day's one fill and one 90 minutes after the day ended make two, the limit here. A validator that read the
    account before that later fill sees one and counts the day's profit; one that read after it sees two, so the
    day's own fills may be gone from what it read, and it counts none (its loss would still count)."""
    from kokoah_subnet.validator import collect

    monkeypatch.setattr(collect, "FILLS_KEPT", 2)
    end = DAY_MS + 86_400_000
    later: list[dict[str, Any]] = [
        {"coin": "ETH", "px": "4000", "sz": "0.1", "side": "B", "time": end + 90 * 60_000, "crossed": True,
         "fee": "1", "closedPnl": "0", "startPosition": "0", "hash": "0x2", "tid": 10},
    ]  # fmt: skip
    # the recorded profit is 5,000 dollars, 3,000 once the 2,000-dollar off-market gift is removed
    for read_at, expected in ((end + 65 * 60_000, 3_000.0), (end + 120 * 60_000, 0.0)):
        sub = tmp_path / f"read{read_at}"
        sub.mkdir()
        cfg, store, hl, chain, addr_a, addr_b = _setup(sub)

        def reads_at(request: httpx.Request, a: str = addr_a, at: int = read_at) -> httpx.Response:
            body = json.loads(request.content)
            if body["type"] == "clearinghouseState" and body["user"].lower() == a:
                return httpx.Response(200, json={**_info_handler(request).json(), "time": at})
            if body["type"] == "userFillsByTime" and body.get("startTime") == end and body["user"].lower() == a:
                return httpx.Response(200, json=[f for f in later if int(f["time"]) <= body["endTime"]])
            return _info_handler(request)

        PNL_DAY[addr_a] = 5_000.0
        hl._client = httpx.AsyncClient(transport=httpx.MockTransport(reads_at))
        try:
            await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
        finally:
            PNL_DAY.pop(addr_a, None)
            await hl.close()
        (_, v0, _), (_, v1, moved) = store.equity_series(addr_a, 5)[-2:]
        assert v1 - v0 - moved == pytest.approx(expected, abs=1e-6), read_at


async def test_the_swap_track_is_scored_only_from_its_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Section 17: while the track is off the day is scored exactly as before and its record has no swap part; on, the
    swap scores are paid first, up to what they earned, the rest is split as before, and the record shows the swap
    side. One UID earns both kinds of pay."""
    from kokoah_subnet.validator import collect as C
    from kokoah_subnet.validator.swap_day import SwapInputs, SwapResult

    calls: list[str] = []

    async def fetch(network: str, path: str, day: str, http: Any) -> SwapInputs:
        calls.append(day)
        return SwapInputs(dep=None)

    async def score(
        inputs: Any,
        day: str,
        seats: Any,
        params: Any,
        reader: Any = None,
        http: Any = None,
        current: Any = (),
        deadline: Any = None,
        ahead: Any = None,
    ) -> SwapResult:
        assert HK_A in {s.hotkey for s in await seats()}  # the subnet at the day's last block
        return SwapResult({HK_A: 30.0}, {"deployed": True, "trades": []}, [])

    async def day_end_block(client: Any, store: Any, day: str, head: int) -> int:
        return 9_000

    monkeypatch.setattr(C, "fetch_swap_inputs", fetch)
    monkeypatch.setattr(C, "score_swap_day", score)
    monkeypatch.setattr(C, "day_end_block", day_end_block)
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    off = await collect_and_score(cfg, DAY, store, hl, chain, DEFAULT)
    off_json = json.loads(store.day(DAY) or "{}")
    await hl.close()
    assert not calls and "swap" not in off_json and off.allocation.swap_pays == {}
    (tmp_path / "on").mkdir()
    cfg, store, hl, chain, _, _ = _setup(tmp_path / "on")
    on = await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, swap_from=PREV))
    on_json = json.loads(store.day(DAY) or "{}")
    await hl.close()
    assert calls == [PREV]  # the day before's swaps, paid with this day
    price = on_json["swap"]["price_usd"]
    assert price >= on_json["price_usd"] > 0  # the safe side: the day's highest sampled price
    a = on.allocation
    assert a.swap_pays == {HK_A: pytest.approx(30.0 * 2 / price)} and on_json["swap"]["earned_alpha"] == a.swap_earned
    assert sum(a.volume_pays.values()) + sum(a.skill_pays.values()) == pytest.approx(a.pool_alpha - a.swap_pool)
    assert on.weights(BURN)[HK_A] == pytest.approx(a.pays[HK_A] / a.pool_alpha) and BURN not in on.weights(BURN)
    # the trading side is the same day, scaled to the smaller trading pool
    scale = (a.pool_alpha - a.swap_pool) / a.pool_alpha
    assert a.volume_pays[HK_B] == pytest.approx(off.allocation.volume_pays[HK_B] * scale)


def _swap_stand_ins(monkeypatch: pytest.MonkeyPatch, scores: dict[str, float]) -> None:
    from kokoah_subnet.validator import collect as C
    from kokoah_subnet.validator.swap_day import SwapInputs, SwapResult

    async def fetch(network: str, path: str, day: str, http: Any) -> SwapInputs:
        return SwapInputs(dep=None)

    async def score(
        inputs: Any,
        day: str,
        seats: Any,
        params: Any,
        reader: Any = None,
        http: Any = None,
        current: Any = (),
        deadline: Any = None,
        ahead: Any = None,
    ) -> SwapResult:
        await seats()
        return SwapResult(dict(scores), {"deployed": True, "trades": [], "scores": scores}, [])

    async def day_end_block(client: Any, store: Any, day: str, head: int) -> int:
        return 9_000

    monkeypatch.setattr(C, "fetch_swap_inputs", fetch)
    monkeypatch.setattr(C, "score_swap_day", score)
    monkeypatch.setattr(C, "day_end_block", day_end_block)


@pytest.mark.parametrize("candles", ["none", "down"])
async def test_without_the_swap_days_own_tao_candles_the_swap_pool_pays_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, candles: str
) -> None:
    """Section 17: the swap pool converts at the swap day's own prices, from blocks spread over that day; without its
    TAO candles (none, or the exchange failing) the swap pool pays nothing, and the traders' day is scored at its hour
    as usual (never waited for, never failed)."""
    asked: list[int] = []
    swap_start = DAY_MS - 86_400_000

    def no_swap_day_candles(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "candleSnapshot" and body["req"]["interval"] == "1h" and body["req"]["coin"] == "TAO":
            asked.append(body["req"]["startTime"])
            if body["req"]["startTime"] == swap_start:
                return httpx.Response(200, json=[]) if candles == "none" else httpx.Response(500)
        return _info_handler(request)

    _swap_stand_ins(monkeypatch, {HK_A: 30.0})
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    now = datetime.now(tz=UTC).timestamp()
    chain._block = 20_000 + int((now - DAY_MS / 1000) / 12)  # a chain that reaches back past both days
    hl._client = httpx.AsyncClient(transport=httpx.MockTransport(no_swap_day_candles))
    try:
        result = await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, swap_from=PREV))
    finally:
        await hl.close()
    assert swap_start in asked and DAY_MS in asked  # the swap day's candles for the swap pool, the day's for its own
    assert sum(result.allocation.swap_pays.values()) == 0.0 and result.allocation.swap_pool == 0.0
    assert sum(result.allocation.volume_pays.values()) > 0
    rows = store.execute_sql("select message from errors where stage = 'swap'")
    assert any(f"no TAO candles of {PREV}" in r["message"] and "pays nothing" in r["message"] for r in rows)
    blocks = json.loads(store.day(DAY) or "{}")["swap"]["price_blocks"]
    swap_start_block = chain._block - (now - swap_start / 1000) / 12
    assert len(blocks) == DEFAULT.price_samples
    assert all(swap_start_block - 400 <= b <= swap_start_block + 7_200 + 400 for b in blocks)  # the swap day's own


async def test_a_node_without_the_swap_days_state_pays_no_swap_pool_and_never_holds_the_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The swap day's price samples reach up to 49 h back, older than any read of the traders' part: a node that
    keeps less state pays no swap pool that day (recorded), and the traders' day is scored at its hour."""
    from kokoah_subnet.validator import collect as C

    _swap_stand_ins(monkeypatch, {HK_A: 30.0})
    monkeypatch.setattr(C, "PRICE_PAUSE_S", 0.0)
    real = C.price_samples  # type: ignore[attr-defined]

    async def pruned(client: Any, netuid: int, blocks: Any) -> Any:
        if min(blocks) < chain._block - (now - DAY_MS / 1000) / 12:  # the swap day's: past what this node keeps
            raise RuntimeError("State already discarded")
        return await real(client, netuid, blocks)

    monkeypatch.setattr(C, "price_samples", pruned)
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    now = datetime.now(tz=UTC).timestamp()
    chain._block = 20_000 + int((now - DAY_MS / 1000) / 12)
    try:
        result = await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, swap_from=PREV))
    finally:
        await hl.close()
    assert result.allocation.swap_pool == 0.0 and sum(result.allocation.volume_pays.values()) > 0
    rows = [r["message"] for r in store.execute_sql("select message from errors where stage = 'swap'")]
    assert any(m.startswith(f"no price samples of {PREV}") and "State already discarded" in m for m in rows)


async def test_the_start_day_itself_pays_no_swaps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On the swap track's start day nothing of it is read and the day is exactly the track-off day."""
    calls: list[str] = []
    _swap_stand_ins(monkeypatch, {HK_A: 30.0})
    from kokoah_subnet.validator import collect as C

    async def fetch(network: str, path: str, day: str, http: Any) -> Any:
        calls.append(day)
        raise AssertionError("not read on the start day")

    monkeypatch.setattr(C, "fetch_swap_inputs", fetch)
    results = []
    for name, params in (("off", DEFAULT), ("start", replace(DEFAULT, swap_from=DAY))):
        (tmp_path / name).mkdir()
        cfg, store, hl, chain, _, _ = _setup(tmp_path / name)
        try:
            results.append((await collect_and_score(cfg, DAY, store, hl, chain, params), store.day(DAY)))
        finally:
            await hl.close()
    (off, off_json), (start, start_json) = results
    assert not calls and start.weights(BURN) == off.weights(BURN) and start.allocation == off.allocation
    assert "swap" not in json.loads(start_json or "{}")


async def test_a_missing_swap_list_is_recorded_and_the_day_scored(tmp_path: Path) -> None:
    """The real fetch with Kokoah Swap's list and the additions both missing: the day is scored at its hour, the swap
    pool pays nothing and both gaps are recorded."""
    dep = tmp_path / "dep.json"
    dep.write_text(
        json.dumps(
            {
                "list_url": "https://swap.example/{day}.json",
                "additions_url": "https://service.example/swap/additions/{day}",
                "bittensor": {"rpc": ["https://bt.example"], "pay_in": "0x" + "a1" * 20},
                "chains": {},
            }
        )
    )
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    cfg = replace(cfg, swap_deployment=str(dep))
    swap_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    try:
        result = await collect_and_score(
            cfg, DAY, store, hl, chain, replace(DEFAULT, swap_from=PREV), swap_http=swap_http
        )
    finally:
        await hl.close()
        await swap_http.aclose()
    assert result.allocation.swap_pool == 0.0 and sum(result.allocation.volume_pays.values()) > 0
    assert not store.execute_sql("select message from errors where stage = 'swap'")  # not published: no fault here
    swap = json.loads(store.day(DAY) or "{}")["swap"]
    notes = swap["notes"]
    assert swap["day"] == PREV and any(m.startswith("swap list:") for m in notes)
    assert any(m.startswith("swap additions:") for m in notes)


@pytest.mark.parametrize("answer", ["404", "503", "refused", "timeout", "html", "junk", "undeployed"])
async def test_with_no_swap_service_the_traders_are_paid_exactly_as_today(
    tmp_path: Path, answer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The swap track on before Kokoah Swap's list and the subnet's additions exist (or with no deployment at all):
    the day is scored at its hour with exactly the weights of the track off, and the swap pool pays nothing."""
    from kokoah_subnet.validator import swap as S

    monkeypatch.setattr(S, "FETCH_PAUSE_S", 0.0)

    def serve(request: httpx.Request) -> httpx.Response:
        if answer == "refused":
            raise httpx.ConnectError("connection refused", request=request)
        if answer == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if answer == "html":
            return httpx.Response(200, text="<html><body>bad gateway</body></html>")
        if answer == "junk":
            return httpx.Response(200, json={"version": 99, "trades": "none"})
        return httpx.Response(int(answer))

    dep = tmp_path / "dep.json"
    results = []
    for name, params in (("off", DEFAULT), ("on", replace(DEFAULT, swap_from=PREV))):
        (tmp_path / name).mkdir()
        cfg, store, hl, chain, _, _ = _setup(tmp_path / name)
        deployment = {
            "list_url": "https://swap.example/{day}.json",
            "additions_url": "https://service.example/swap/additions/{day}",
            "bittensor": {"rpc": ["https://bt.example"], "pay_in": "0x" + "a1" * 20},
            "chains": {},
        }
        dep.write_text(json.dumps({cfg.network: None} if answer == "undeployed" else deployment))
        cfg = replace(cfg, swap_deployment=str(dep))
        store.set_meta(f"day_end_block:{PREV}", "9000")  # the fake chain's blocks are stamped from now
        swap_http = httpx.AsyncClient(transport=httpx.MockTransport(serve))
        try:
            results.append((await collect_and_score(cfg, DAY, store, hl, chain, params, swap_http=swap_http), store))
        finally:
            await hl.close()
            await swap_http.aclose()
    (off, _), (on, store) = results
    assert on.weights(BURN) == off.weights(BURN) and on.allocation == off.allocation
    assert on.allocation.swap_pool == 0.0 and sum(on.allocation.volume_pays.values()) > 0
    rows = [r["message"] for r in store.execute_sql("select message from errors where stage = 'swap'")]
    swap = json.loads(store.day(DAY) or "{}")["swap"]
    if answer in ("undeployed", "404"):  # nothing deployed, or nothing published yet: notes in the day, no error
        assert not rows and swap["deployed"] is (answer == "404")
        assert answer == "undeployed" or any(m.startswith("swap list:") for m in swap["notes"])
    else:
        assert any(m.startswith("swap list:") for m in rows) and any(m.startswith("swap additions:") for m in rows)
        assert swap["deployed"] is True and swap["list_entries"] == 0 and swap["scores"] == {}


async def test_no_failure_of_the_swap_side_fails_the_traders_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever breaks on the swap side (here a document nested past Python's limit) is recorded, the swap pool pays
    nothing, and the traders are paid exactly as with the track off."""
    from kokoah_subnet.validator import collect as C

    async def broken(network: str, path: str, day: str, http: Any) -> Any:
        raise RecursionError("maximum recursion depth exceeded")

    results = []
    for name, params in (("off", DEFAULT), ("on", replace(DEFAULT, swap_from=PREV))):
        (tmp_path / name).mkdir()
        cfg, store, hl, chain, _, _ = _setup(tmp_path / name)
        monkeypatch.setattr(C, "fetch_swap_inputs", broken)
        try:
            results.append((await collect_and_score(cfg, DAY, store, hl, chain, params), store))
        finally:
            await hl.close()
    (off, _), (on, store) = results
    assert on.weights(BURN) == off.weights(BURN) and on.allocation == off.allocation
    rows = [r["message"] for r in store.execute_sql("select message from errors where stage = 'swap'")]
    assert rows == [f"the swap side of {PREV} failed: RecursionError: maximum recursion depth exceeded"]


async def test_the_validators_own_node_failing_the_swap_side_makes_the_day_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seats at the swap day's end come from the validator's own node, as the traders' reads do: when it fails,
    the day is tried again later rather than scored without them."""
    from kokoah_subnet.validator import collect as C

    _swap_stand_ins(monkeypatch, {HK_A: 30.0})

    async def no_node(client: Any, store: Any, day: str, head: int) -> int:
        raise RuntimeError("node gone")

    monkeypatch.setattr(C, "day_end_block", no_node)
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    try:
        with pytest.raises(C.SwapNodeError, match="node gone"):
            await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, swap_from=PREV))
    finally:
        await hl.close()
    assert store.day(DAY) is None


@pytest.mark.parametrize(
    ("genesis", "network"),
    [
        ("0x2f0555cc76fc2840a25a6ea3b9637146806f1f44b090c175ffde2a7e5ab36c03", "finney"),
        ("0x8f9cf856bf558a14440e75569c9e58594757048d7b3a84b5d25f6bd978263105", "test"),
        ("0x" + "00" * 32, ""),
        ("no read", ""),
        ("node down", ""),
    ],
)
async def test_a_validator_on_an_endpoint_url_finds_its_swap_deployment_by_genesis(
    tmp_path: Path, genesis: str, network: str
) -> None:
    from kokoah_subnet.validator.collect import SwapNodeError, swap_network

    cfg, _, hl, chain, _, _ = _setup(tmp_path)
    await hl.close()
    cfg = replace(cfg, network="ws://127.0.0.1:9944")
    assert await swap_network(replace(cfg, network="finney"), chain) == ("finney", "")
    if genesis == "node down":  # the validator's own node: the day waits

        async def gone(block: int | None) -> str:
            raise ConnectionError("no answer")

        chain._block_hash = gone  # type: ignore[method-assign]
        with pytest.raises(SwapNodeError, match="no answer"):
            await swap_network(cfg, chain)
        return
    if genesis == "no read":
        chain._block_hash = None  # type: ignore[assignment,method-assign]
    else:
        chain.genesis = genesis
    got, why = await swap_network(cfg, chain)
    assert got == network and bool(why) == (not network)  # never silently without a deployment


async def test_a_hotkey_swapped_after_the_day_keeps_its_swap_pay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The swap pay is earned by the seat at the day's last block; a hotkey swap since then (the same UID, coldkey and
    registration) moves it to the new hotkey, which the weights go to. A new registration on the UID gets nothing."""
    for new_registration in (False, True):
        sub = tmp_path / str(new_registration)
        sub.mkdir()
        _swap_stand_ins(monkeypatch, {"hkOld": 30.0})
        cfg, store, hl, chain, _, _ = _setup(sub)
        chain.neurons[1] = replace(chain.neurons[1], block_at_registration=500)
        old = replace(chain.neurons[1], hotkey="hkOld", block_at_registration=500 if not new_registration else 400)
        chain.neurons_at[9_000] = [old if n.uid == 1 else n for n in chain.neurons]
        try:
            result = await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, swap_from=PREV))
        finally:
            await hl.close()
        pays = result.allocation.swap_pays
        if new_registration:
            assert pays.get(HK_A, 0.0) == 0.0
        else:
            assert pays[HK_A] > 0 and "hkOld" not in pays
    # a freed hotkey taken by another UID: uid 2 moved from HK_A to hkNew, then uid 1 from hkOld to HK_A; each UID
    # keeps its own day's pay
    sub = tmp_path / "chained"
    sub.mkdir()
    _swap_stand_ins(monkeypatch, {"hkOld": 30.0, HK_A: 10.0})
    cfg, store, hl, chain, _, _ = _setup(sub)
    chain.neurons[1] = replace(chain.neurons[1], block_at_registration=500)
    chain.neurons[2] = replace(chain.neurons[2], block_at_registration=600, hotkey="hkNew")
    chain.neurons_at[9_000] = [
        replace(n, hotkey={1: "hkOld", 2: HK_A}[n.uid]) if n.uid in (1, 2) else n for n in chain.neurons
    ]
    try:
        result = await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, swap_from=PREV))
    finally:
        await hl.close()
    pays = result.allocation.swap_pays
    assert pays[HK_A] == pytest.approx(3 * pays["hkNew"]) and "hkOld" not in pays


async def test_the_days_last_block_from_the_validators_own_node(tmp_path: Path) -> None:
    """The last block stamped before midnight UTC, found from the blocks' own timestamps whatever the block time, and
    kept once found."""
    from kokoah_subnet.validator.collect import day_end_block

    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    await hl.close()
    end = datetime.fromtimestamp(DAY_MS / 1000 + 86_400, tz=UTC)
    chain._block = 20_000
    for n in range(1, 20_001):  # 6 s blocks until block 12,000, 12 s after; block 12,000 is stamped 4 s before midnight
        seconds = (n - 12_000) * 6 if n <= 12_000 else (n - 12_000) * 12
        chain.block_times[n] = end + timedelta(seconds=seconds - 4)
    asked: list[int] = []
    block_info = chain.block_info

    async def counted(block: int | None = None) -> Any:
        asked.append(block or 0)
        return await block_info(block)

    chain.block_info = counted  # type: ignore[method-assign]
    assert await day_end_block(chain, store, DAY, chain._block) == 12_000
    assert asked and len(asked) < 60
    asked.clear()
    assert await day_end_block(chain, store, DAY, chain._block) == 12_000 and not asked


async def test_a_short_failure_of_the_validators_node_costs_no_swap_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kokoah_subnet.validator import collect as C

    _swap_stand_ins(monkeypatch, {HK_A: 30.0})
    monkeypatch.setattr(C, "PRICE_PAUSE_S", 0.0)
    real = C.price_samples  # type: ignore[attr-defined]
    failed = 0

    async def blips(client: Any, netuid: int, blocks: Any) -> Any:
        nonlocal failed
        if min(blocks) < chain._block - (now - DAY_MS / 1000) / 12 and failed < C.PRICE_ATTEMPTS - 1:
            failed += 1
            raise RuntimeError("websocket closed")
        return await real(client, netuid, blocks)

    monkeypatch.setattr(C, "price_samples", blips)
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    now = datetime.now(tz=UTC).timestamp()
    chain._block = 20_000 + int((now - DAY_MS / 1000) / 12)
    try:
        result = await collect_and_score(cfg, DAY, store, hl, chain, replace(DEFAULT, swap_from=PREV))
    finally:
        await hl.close()
    assert failed == C.PRICE_ATTEMPTS - 1 and result.allocation.swap_pays[HK_A] > 0
    assert not store.execute_sql("select message from errors where stage = 'swap'")


def test_a_swap_day_is_read_ahead_from_its_settlement_to_its_scoring_hour(tmp_path: Path) -> None:
    from kokoah_subnet.validator.loop import swap_days_ahead

    cfg = ValidatorConfig(network="fake", netuid=2, builder="0xb", data_dir=tmp_path, start_day="2026-12-01")
    on = replace(DEFAULT, swap_from="2026-12-01")

    def at(when: str, cfg: ValidatorConfig = cfg, params: Any = on) -> list[str]:
        return swap_days_ahead(cfg, params, datetime.fromisoformat(when + "+00:00").timestamp())

    assert at("2026-12-01T10:00") == []  # the first swap day has not ended
    assert at("2026-12-02T02:59") == []  # trades of it may complete until 02:00, in final blocks an hour later
    assert at("2026-12-02T03:00") == at("2026-12-03T00:59") == ["2026-12-01"]
    assert at("2026-12-03T01:00") == []  # its scoring hour
    assert at("2026-12-03T03:00") == ["2026-12-02"]
    assert at("2026-12-03T00:59", params=DEFAULT) == []  # the track is off
    assert at("2026-12-03T12:00", replace(cfg, start_day="2026-12-04")) == []  # paid with a day not scored here


async def test_the_checks_read_ahead_reach_the_days_scoring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kokoah_subnet.validator import collect as C
    from kokoah_subnet.validator.loop import read_swaps_ahead, score_step
    from kokoah_subnet.validator.swap import ReadAhead

    _swap_stand_ins(monkeypatch, {HK_A: 30.0})
    stand_in = C.score_swap_day  # type: ignore[attr-defined]
    used: list[tuple[str, Any]] = []

    async def score(inputs: Any, day: str, *rest: Any) -> Any:
        used.append((day, rest[-1]))
        return await stand_in(inputs, day, *rest)

    monkeypatch.setattr(C, "score_swap_day", score)
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    on = replace(DEFAULT, swap_from=PREV)
    ahead: dict[str, ReadAhead] = {}
    try:
        noon = DAY_MS / 1000 + 43_200
        report = await read_swaps_ahead(cfg, store, chain, ahead, on, now=noon)
        assert report == {PREV: {"entries": 0, "kept": 0, "unread": 0}}
        assert store.day(DAY) is None and not store.execute_sql("select message from errors")  # nothing is scored
        scored = await score_step(cfg, store, hl, chain, on, day=DAY, swaps_ahead=ahead)
    finally:
        await hl.close()
    assert scored["scored"]["day"] == DAY and scored["scored"]["paid"] > 0
    assert [d for d, _ in used] == [PREV, PREV] and all(a is ahead[PREV] for _, a in used)


async def test_a_pass_ahead_ends_at_the_scoring_hour_and_only_the_last_days_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from kokoah_subnet.validator import loop
    from kokoah_subnet.validator.swap import ReadAhead
    from kokoah_subnet.validator.swap_day import SwapResult

    left: list[float] = []

    async def checks(
        cfg: Any, day: str, store: Any, client: Any, snap: Any, params: Any, deadline: float, *a: Any
    ) -> Any:
        left.append(deadline - time.monotonic())
        trades = [{"reason": None}, {"reason": "unreadable: base"}, {"reason": "the transaction failed"}]
        return SwapResult({}, {"trades": trades}, []), [], []

    monkeypatch.setattr(loop, "swap_checks", checks)
    cfg, store, hl, chain, _, _ = _setup(tmp_path)
    await hl.close()
    ahead = {f"2026-10-{d}": ReadAhead() for d in (15, 16, 17, 18)}
    two_hours_before = DAY_MS / 1000 + 86_400 - 3600  # 23:00: the swap day is scored at 01:00
    report = await loop.read_swaps_ahead(
        cfg, store, chain, ahead, replace(DEFAULT, swap_from=PREV), now=two_hours_before
    )
    assert report == {PREV: {"entries": 3, "kept": 0, "unread": 1}}
    assert left == [pytest.approx(7_200, abs=5)]
    assert sorted(ahead) == ["2026-10-17", "2026-10-18", PREV]


@pytest.mark.parametrize("on", [True, False])
async def test_swaps_are_read_ahead_beside_the_loop_and_a_failure_never_stops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    import asyncio

    import bittensor as bt

    from kokoah_subnet.validator import loop

    class Subtensor:
        def __init__(self, network: str) -> None: ...

        async def __aenter__(self) -> str:
            return "client"

        async def __aexit__(self, *exc: object) -> None: ...

    reads = passes = 0

    filled: list[Any] = []
    used: list[Any] = []

    async def read(cfg: Any, store: Any, client: Any, ahead: Any, *rest: Any) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        filled.append(ahead)
        if reads == 1:
            raise RuntimeError("no endpoint answers")
        return {}

    async def one_pass(*args: Any, **kw: Any) -> Any:
        nonlocal passes
        passes += 1
        await asyncio.sleep(0.01)
        if passes == 10:
            raise asyncio.CancelledError  # ends the test's loop
        return {}

    monkeypatch.setattr(bt, "Subtensor", Subtensor)
    monkeypatch.setattr(bt, "Wallet", lambda **_: WALLET)
    monkeypatch.setattr(loop, "chain_step", one_pass)

    async def score(*args: Any, swaps_ahead: Any = None, **kw: Any) -> dict[str, Any]:
        used.append(swaps_ahead)
        return {"scored": None}

    monkeypatch.setattr(loop, "read_swaps_ahead", read)
    monkeypatch.setattr(loop, "score_step", score)
    monkeypatch.setattr(loop, "SWAPS_AHEAD_EVERY_S", 0.001)
    monkeypatch.setattr(loop, "scoring_due", lambda *a, **k: True)
    cfg = ValidatorConfig(network="fake", netuid=2, builder="0xbuilder", data_dir=tmp_path, poll_s=0)
    with pytest.raises(asyncio.CancelledError):
        await loop.run(cfg, replace(DEFAULT, swap_from="2020-01-01") if on else DEFAULT)
    assert passes == 10 and (reads >= 2 if on else reads == 0)
    assert used and all(a is used[0] and a is not None for a in [*used, *filled])  # scoring takes what the passes fill

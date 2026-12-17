"""The swap track's checks (specification section 17), on receipts, blocks and reads built here the way the nodes
return them: a trade scores only when every leg is on chain, final, of the configured contracts and matches."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from bittensor.evm.addresses import h160_to_ss58, ss58_to_pubkey
from eth_abi.abi import encode

from kokoah_subnet.mechanism import DEFAULT
from kokoah_subnet.mechanism.swap import swap_emission_alpha, swap_scores, trade_score
from kokoah_subnet.validator import evm
from kokoah_subnet.validator import swap as S
from kokoah_subnet.validator.builder_feed import NotPublished
from kokoah_subnet.validator.evm import ReadError, Reverted, Rpc, Unreachable
from kokoah_subnet.validator.swap_day import SwapInputs, fetch_swap_inputs, score_swap_day

ON = replace(DEFAULT, swap_from="2026-12-01")
DAY = "2026-12-20"
T0 = int(datetime(2026, 12, 20, tzinfo=UTC).timestamp())
BT0 = 7_000_000  # the Bittensor block stamped T0 (12 s a block)
ESCROW = "0x" + "e1" * 20
PAY_IN = "0x" + "a1" * 20
USDC = "0x" + "0c" * 20
JUNK = "0x" + "99" * 20
ETH_FEED = "0x" + "fe" * 20
FILLER = "0x" + "f1" * 20
CUSTOMER = "0x" + "c1" * 20
TAO_USD = 400.0

DEP = S.parse_deployment(
    {
        "list_url": "https://swap.example/days/{day}.json",
        "additions_url": "https://service.example/swap/additions/{day}",
        "bittensor": {"rpc": ["https://bt.example"], "pay_in": PAY_IN, "deployed_block": 1},
        "chains": {
            "base": {
                "chain_id": 8453,
                "rpc": ["https://base.example", "https://base2.example"],
                "escrow": ESCROW,
                "deployed_block": 1,
                "tokens": {USDC: {"symbol": "USDC", "decimals": 6}, S.NATIVE: {"symbol": "ETH", "decimals": 18}},
                "feeds": {"ETH": ETH_FEED},
            }
        },
    }
)


def bt_ts(n: int) -> int:
    return T0 + (n - BT0) * 12


def h(i: int) -> str:
    return "0x" + f"{i:064x}"


def pad(addr: str) -> str:
    return "0x" + "0" * 24 + addr[2:]


def bhash(chain: str, n: int) -> str:
    return "0x" + hashlib.sha256(f"{chain}:{n}".encode()).hexdigest()


class Fake:
    """Recorded chain answers, and failures to simulate."""

    def __init__(self) -> None:
        self.receipts: dict[tuple[str, str], dict[str, Any]] = {}
        self.blocks: dict[str, dict[int, int]] = {"base": {}}
        self.finalized = {"base": 10**9, S.BITTENSOR: 10**9}
        self.calls: dict[tuple[str, str, str, int | str], str | Exception] = {}
        self.tao: dict[int, tuple[int, int]] = {}
        self.down: set[str] = set()
        self.final_ts = T0 + 30 * 86_400  # the outside chain's final block: long past the day

    def _up(self, chain: str) -> None:
        if chain in self.down:
            raise ReadError(f"{chain} unreachable")

    async def receipt(self, chain: str, tx: str) -> dict[str, Any] | None:
        self._up(chain)
        r = self.receipts.get((chain, tx))
        if r is None:
            return None
        return {"blockHash": bhash(chain, int(r["blockNumber"], 16)), "transactionHash": tx, **r}

    async def block(self, chain: str, number: int | str) -> dict[str, Any]:
        self._up(chain)
        if number == "finalized":
            number = self.finalized[chain]
            ts = bt_ts(number) if chain == S.BITTENSOR else self.final_ts
            return {"number": hex(number), "timestamp": hex(ts), "hash": bhash(chain, number), "transactions": []}
        assert isinstance(number, int)
        ts = bt_ts(number) if chain == S.BITTENSOR else self.blocks[chain][number]
        txs = [tx for (c, tx), r in self.receipts.items() if c == chain and int(r["blockNumber"], 16) == number]
        return {"number": hex(number), "timestamp": hex(ts), "hash": bhash(chain, number), "transactions": txs}

    async def call(self, chain: str, to: str, data: str, block: int | str = "latest") -> str:
        self._up(chain)
        out: Any = self.calls[(chain, to, data, block)]
        if isinstance(out, Exception):
            raise out
        return str(out)

    async def tao_usd(self, block: int) -> tuple[int, int] | None:
        self._up(S.BITTENSOR)
        return self.tao.get(block, (int(TAO_USD * 1e9), block - 10))


def receipt(block: int, logs: list[dict[str, Any]], status: int = 1) -> dict[str, Any]:
    return {"status": hex(status), "blockNumber": hex(block), "logs": logs}


def escrow_locked(
    lock_id: str, payer: str, payee: str, token: str, amount: int, hashlock: str, deadline: int = T0 + 9999
) -> dict[str, Any]:
    data = encode(["address", "uint128", "uint64", "bytes32"], [token, amount, deadline, bytes.fromhex(hashlock[2:])])
    return {"address": ESCROW, "topics": [S.ESCROW_LOCKED, lock_id, pad(payer), pad(payee)], "data": "0x" + data.hex()}


def escrow_claimed(lock_id: str, payee: str, amount: int, fee: int) -> dict[str, Any]:
    data = encode(["uint128", "uint128", "bytes32", "bytes32"], [amount - fee, fee, b"\1" * 32, b"\2" * 32])
    return {"address": ESCROW, "topics": [S.ESCROW_CLAIMED, lock_id, pad(payee)], "data": "0x" + data.hex()}


def payin_locked(
    lock_id: str, locker: str, kind: int, netuid: int, hashlock: str, amount: int, deadline: int = T0 + 9999
) -> dict[str, Any]:
    data = encode(
        ["uint8", "uint16", "bytes32", "uint64", "uint64"],
        [kind, netuid, bytes.fromhex(hashlock[2:]), amount, deadline],
    )
    return {"address": PAY_IN, "topics": [S.PAYIN_LOCKED, lock_id, pad(locker)], "data": "0x" + data.hex()}


def payin_delivered(lock_id: str, amount: int, plain: bool = False) -> dict[str, Any]:
    data = encode(["uint64", "bool"], [amount, plain])
    return {"address": PAY_IN, "topics": [S.PAYIN_DELIVERED, lock_id], "data": "0x" + data.hex()}


SEATS = [S.MinerSeat(uid=7, hotkey="hk-filler", coldkey=h160_to_ss58(FILLER), registered_block=BT0 - 100_000)]
_n = iter(range(1, 10**6))


def trade(
    fake: Fake,
    kind: str = "pay_in",
    out: int = 4,  # HashPayIn kind: 4 TAO, 3 alpha
    amount: int = 1_000 * 10**6,  # USDC base units
    token: str = USDC,
    decimals: int = 6,
    coin_usd: float = 1.0,
    at: int = 3600,  # the customer's lock, seconds into the day
    delay: int = 10,  # the filler's time to lock
    settle: int = 60,  # completion after the later lock
    filler: str = FILLER,
    customer: str = CUSTOMER,
    fee_bps: int = 75,
    worse: float = 0.0,  # how much less than the pool the customer got
    plain: bool = False,  # a Gamma lock delivered as plain TAO or alpha
    longer: int = 300,  # how much longer the filler's lock runs than the customer's
    network_fee: int | None = None,  # Tron's: paid to the filler on top of the fee, in the coin's base units
    bt_customer: str | None = None,  # the customer's Bittensor side when not `customer`: a pay-in's recipient, a
    # cash-out's locker
) -> S.Entry:
    k = next(_n)
    hashlock, out_id, bt_id = h(10_000 + k), h(20_000 + k), h(30_000 + k)
    txs = [h(40_000 + 10 * k + i) for i in range(4)]
    fee = amount * fee_bps // 10_000
    size = amount / 10**decimals * coin_usd
    network_usd = (network_fee or 0) / 10**decimals * coin_usd  # an honest fill prices it in
    if kind == "pay_in":
        out_ts, bt_lock_ts = T0 + at, T0 + at + delay
        payer, payee, locker = customer, filler, filler
        out_deadline, bt_deadline = T0 + 9999, T0 + 9999 + longer
    else:
        bt_lock_ts, out_ts = T0 + at, T0 + at + delay
        payer, payee, locker = filler, customer, bt_customer or customer
        bt_deadline, out_deadline = T0 + 9999, T0 + 9999 + longer
    out_block = 50_000 + k
    fake.blocks["base"][out_block] = out_ts
    fake.blocks["base"][out_block + 1] = max(out_ts, bt_lock_ts) + settle
    bt_block = BT0 + (bt_lock_ts - T0) // 12
    bt_done = bt_block + (settle + 23) // 12 + 1
    fake.receipts[("base", txs[0])] = receipt(
        out_block, [escrow_locked(out_id, payer, payee, token, amount, hashlock, out_deadline)]
    )
    fake.receipts[("base", txs[1])] = receipt(out_block + 1, [escrow_claimed(out_id, payee, amount, fee)])
    netuid = 39
    if kind == "pay_in":
        net_rao = int((size * (1 - 75 / 1e4) - network_usd) / TAO_USD * 1e9)
        ref_block = BT0 + (out_ts - T0) // 12
        if out == 4 or (out == 1 and plain):
            pool_out, bt_amount = net_rao, net_rao
        elif out in (1, 2) and not plain:  # Gamma minted with the TAO
            pool_out, bt_amount = net_rao * 3, net_rao * 3
            sim = S.calldata("simMintGamma(uint16,uint64)", ["uint16", "uint64"], [netuid, net_rao])
            minted = "0x" + encode(["uint64", "uint64", "uint64"], [1, 2, pool_out]).hex()
            fake.calls[(S.BITTENSOR, S.GAMMA_PRECOMPILE, sim, ref_block)] = minted
        else:
            pool_out, bt_amount = net_rao * 50, net_rao * 50
            sim = S.calldata("simSwapTaoForAlpha(uint16,uint64)", ["uint16", "uint64"], [netuid, net_rao])
            fake.calls[(S.BITTENSOR, S.ALPHA_PRECOMPILE, sim, ref_block)] = "0x" + encode(["uint256"], [pool_out]).hex()
        got = int(pool_out * (1 - worse))
    else:  # the customer sells alpha for the coin: the pool would give `tao` for it
        bt_amount = 1_000_000_000_000
        tao = int((size + network_usd / (1 - 75 / 1e4)) / TAO_USD * 1e9)
        sim = S.calldata("simSwapAlphaForTao(uint16,uint64)", ["uint16", "uint64"], [netuid, bt_amount])
        fake.calls[(S.BITTENSOR, S.ALPHA_PRECOMPILE, sim, bt_block)] = "0x" + encode(["uint256"], [tao]).hex()
        got = bt_amount
    # the Bittensor lock's keys: its recipient is the customer (pay-in) or the filler (cash-out)
    to = (bt_customer or customer) if kind == "pay_in" else filler
    recipient = bytes.fromhex(ss58_to_pubkey(h160_to_ss58(to))[2:])
    fields = [
        out,
        3,
        netuid,
        locker,
        bt_deadline,
        bt_amount,
        0,
        0,
        0,
        bytes.fromhex(hashlock[2:]),
        recipient,
        b"\0" * 32,
    ]
    lock_call = S.calldata("locks(bytes32)", ["bytes32"], [bytes.fromhex(bt_id[2:])])
    fake.calls[(S.BITTENSOR, PAY_IN, lock_call, "latest")] = (
        "0x" + encode(list(S.LOCK_STRUCT), [*fields, b"\3" * 32, 1]).hex()
    )
    fake.receipts[(S.BITTENSOR, txs[2])] = receipt(
        bt_block, [payin_locked(bt_id, locker, out, netuid, hashlock, bt_amount, bt_deadline)]
    )
    fake.receipts[(S.BITTENSOR, txs[3])] = receipt(bt_done, [payin_delivered(bt_id, got, plain)])
    return S.Entry(hashlock, filler, "base", txs[0], txs[1], txs[2], txs[3], network_fee=network_fee)


async def check(fake: Fake, e: S.Entry, seats: list[S.MinerSeat] = SEATS) -> S.Checked:
    return await S.Checker(DEP, fake, ON, DAY).check(e, seats)


async def test_a_settled_pay_in_scores_with_its_speed() -> None:
    fake = Fake()
    c = await check(fake, trade(fake, delay=60))
    assert c.trade.reason is None and c.detail["reason"] is None
    assert c.trade.kind == "pay_in" and c.trade.hotkey == "hk-filler" and c.detail["uid"] == 7
    assert c.trade.size_usd == pytest.approx(1000.0) and c.trade.improvement == pytest.approx(0.0, abs=1e-6)
    assert trade_score(c.trade, ON) == pytest.approx(1000 * 0.00225 * 1.25)


async def test_alpha_pay_ins_and_cash_outs_score() -> None:
    fake = Fake()
    alpha = await check(fake, trade(fake, out=3))
    assert alpha.trade.reason is None and trade_score(alpha.trade, ON) > 0
    sale = await check(fake, trade(fake, kind="cash_out", out=3))
    assert sale.trade.reason is None and sale.trade.kind == "cash_out" and trade_score(sale.trade, ON) > 0


async def test_a_fill_more_than_2_percent_worse_scores_nothing() -> None:
    fake = Fake()
    near = await check(fake, trade(fake, out=3, worse=0.019))
    far = await check(fake, trade(fake, out=3, worse=0.025))
    assert trade_score(near.trade, ON) > 0
    assert far.trade.reason is None and far.trade.improvement < -0.02 and trade_score(far.trade, ON) == 0.0


@pytest.mark.parametrize(
    ("spoil", "reason"),
    [
        ("missing_claim", "no such transaction"),
        ("claim_of_other_lock", "the claim is not of the outside lock"),
        ("bt_other_hash", "not one HashPayIn lock under the trade's hash"),
        ("other_contract", "not one HashEscrow lock"),
        ("failed_tx", "the transaction failed"),
        ("wrong_filler", "not the one paid"),
        ("other_chain", "is not a swap chain"),
    ],
)
async def test_a_fake_or_mismatched_transaction_scores_nothing(spoil: str, reason: str) -> None:
    fake = Fake()
    e = trade(fake)
    other = trade(fake)
    if spoil == "missing_claim":
        e = replace(e, claim_tx=h(99_999_999))
    elif spoil == "claim_of_other_lock":
        e = replace(e, claim_tx=other.claim_tx)
    elif spoil == "bt_other_hash":
        e = replace(e, bittensor_lock_tx=other.bittensor_lock_tx)
    elif spoil == "other_contract":
        r = fake.receipts[("base", e.lock_tx)]
        r["logs"][0]["address"] = JUNK
    elif spoil == "failed_tx":
        fake.receipts[("base", e.lock_tx)]["status"] = "0x0"
    elif spoil == "wrong_filler":
        e = replace(e, filler=CUSTOMER)
    elif spoil == "other_chain":
        e = replace(e, chain="solana")
    c = await check(fake, e)
    assert c.trade.reason is not None and reason in c.trade.reason and trade_score(c.trade, ON) == 0.0


async def test_a_refunded_lock_scores_nothing() -> None:
    fake = Fake()
    e = trade(fake)
    refunded = {
        "address": ESCROW,
        "topics": [S._topic("Refunded(bytes32,address,uint128)"), h(1), pad(CUSTOMER)],
        "data": "0x",
    }
    fake.receipts[("base", e.claim_tx)]["logs"] = [refunded]
    c = await check(fake, e)
    assert c.trade.reason is not None and "refunded or open" in c.trade.reason


async def test_a_coin_that_is_not_scored_and_a_fee_not_paid() -> None:
    fake = Fake()
    junk = await check(fake, trade(fake, token=JUNK))
    assert junk.trade.reason == "a coin that is not scored"
    cheap = await check(fake, trade(fake, fee_bps=50))
    assert cheap.trade.reason == "the full fee was not paid"


async def test_the_day_and_the_settlement_window() -> None:
    fake = Fake()
    other_day = await check(fake, trade(fake, at=86_400 + 60))
    assert other_day.trade.reason == "the outside lock is not in this day"
    late = await check(fake, trade(fake, at=86_000, settle=3 * 3600))
    assert late.trade.reason is not None and "after the day" in late.trade.reason
    just = await check(fake, trade(fake, at=86_000, settle=3600))
    assert just.trade.reason is None


async def test_the_customer_must_lock_first() -> None:
    # whoever locked first is the customer: a "filler" whose lock came first is the customer of a cash-out, not the
    # filler it says it is
    fake = Fake()
    c = await check(fake, trade(fake, delay=-30))
    assert c.trade.reason == "the filler is not the one paid in this trade" and trade_score(c.trade, ON) == 0.0


@pytest.mark.parametrize("kind", ["pay_in", "cash_out"])
async def test_a_same_second_trade_goes_to_the_lock_that_runs_longer(kind: str) -> None:
    """One address on both sides fits both roles; in the same second the filler's lock is the one with the later
    deadline (a filler always locks until after the customer's), so the customer cannot claim the fill."""
    fake = Fake()
    tie = trade(fake, kind=kind, delay=0)
    filled = await check(fake, tie)
    assert filled.trade.reason is None and filled.trade.kind == kind and filled.trade.seconds == 0
    claimed = await check(
        fake, replace(tie, filler=CUSTOMER), [*SEATS, S.MinerSeat(9, "hk-c", h160_to_ss58(CUSTOMER), 1)]
    )
    assert claimed.trade.reason == "the filler is not the one paid in this trade"
    unknown = await check(fake, trade(fake, kind=kind, delay=0, longer=0))
    assert unknown.trade.reason == "the two locks fit both roles in the same second: who filled is unknown"


async def test_a_deregistered_or_reused_seat_is_never_paid() -> None:
    fake = Fake()
    e = trade(fake)
    gone = await check(fake, e, [])  # the filler's coldkey has no seat any more
    assert gone.trade.hotkey is None and gone.detail["reason"] == "the filler is not a miner"
    reused = [S.MinerSeat(7, "hk-new-owner", h160_to_ss58(CUSTOMER), BT0 - 50_000)]  # uid 7 has a new owner
    assert (await check(fake, e, reused)).trade.hotkey is None
    later = [S.MinerSeat(7, "hk-filler", h160_to_ss58(FILLER), BT0 + 86_400)]  # registered after the fill
    assert (await check(fake, e, later)).trade.hotkey is None
    two = [*SEATS, S.MinerSeat(3, "hk-second", h160_to_ss58(FILLER), BT0 - 1)]  # the earliest seat is paid, once
    assert (await check(fake, e, two)).trade.hotkey == "hk-filler"


async def test_a_trade_listed_twice_or_added_by_two_miners_counts_once() -> None:
    fake = Fake()
    e = trade(fake)
    by_miner = replace(e, source="miner hk-filler")
    checker = S.Checker(DEP, fake, ON, DAY)
    trades, details, errors = await S.check_day(checker, [e, e, by_miner], SEATS)
    assert [t.reason for t in trades] == [None, "already counted", "already counted"] and not errors
    assert swap_scores(trades, ON) == {"hk-filler": pytest.approx(trade_score(trades[0], ON))}


async def test_an_invalid_list_entry_does_not_hide_a_valid_addition() -> None:
    fake = Fake()
    e = trade(fake)
    wrong = replace(e, filler=CUSTOMER)  # the list names the wrong filler
    trades, _, _ = await S.check_day(S.Checker(DEP, fake, ON, DAY), [wrong, replace(e, source="miner hk")], SEATS)
    assert trades[0].reason is not None and trades[1].reason is None
    # and the addition is what pays: the failed list row does not hold the trade's id
    assert swap_scores(trades, ON) == {"hk-filler": pytest.approx(trade_score(trades[1], ON))}
    assert trade_score(trades[1], ON) > 0


async def test_a_trade_the_list_misses_that_a_miner_adds() -> None:
    fake = Fake()
    missed = trade(fake)
    rows = [missed.as_dict()]
    doc = {
        "additions": [
            {"hotkey": "hk-filler", "day": DAY, "trades": rows, "time_ms": T0 * 1000 + 87_000_000, "signature": "0xok"}
        ]
    }
    cutoff = int((T0 + 86_400 + ON.swap_scored_after_hours * 3600) * 1000)  # with the next day, 25 h after
    signed = lambda message, signature, hotkey: signature == "0xok" and "kokoah-swap-add-1 day=2026-12-20" in message  # noqa: E731
    mine = {"hk-filler": h160_to_ss58(FILLER)}
    entries, dropped = S.parse_additions(doc, DAY, mine, cutoff, signed)
    assert len(entries) == 1 and not dropped and entries[0].source == "miner hk-filler"
    trades, _, _ = await S.check_day(S.Checker(DEP, fake, ON, DAY), entries, SEATS)
    assert trades[0].reason is None and trades[0].hotkey == "hk-filler"
    # unsigned, unregistered or late additions are dropped
    for bad in ({"signature": "0xno"}, {"hotkey": "hk-stranger"}, {"time_ms": cutoff + 1}, {"day": "2026-12-19"}):
        doc_bad = {"additions": [{**doc["additions"][0], **bad}]}
        assert S.parse_additions(doc_bad, DAY, mine, cutoff, signed)[0] == []
    a_day_later = {"additions": [{**doc["additions"][0], "time_ms": (T0 + 2 * 86_400) * 1000}]}
    assert len(S.parse_additions(a_day_later, DAY, mine, cutoff, signed)[0]) == 1  # still open the next day


async def test_a_miner_whose_hotkey_was_swapped_since_the_swap_day_can_still_add() -> None:
    from bittensor.keyfiles import Keypair

    fake = Fake()
    missed = trade(fake)
    new = Keypair.create_from_uri("//Alice")  # the public dev key: the hotkey the UID moved to
    rows = [missed.as_dict()]
    time_ms = (T0 + 86_400 + 3600) * 1000
    signature = "0x" + bytes(new.sign(S.addition_message(DAY, new.ss58_address, rows, time_ms).encode())).hex()
    doc = {
        "additions": [
            {"hotkey": new.ss58_address, "day": DAY, "trades": rows, "time_ms": time_ms, "signature": signature}
        ]
    }
    inputs = SwapInputs(dep=DEP, additions_doc=doc)
    seat = SEATS[0]
    now = [S.MinerSeat(seat.uid, new.ss58_address, seat.coldkey, seat.registered_block)]
    kept = await score_swap_day(inputs, DAY, SEATS, ON, reader=fake, current=now)
    assert kept.scores.get(seat.hotkey, 0) > 0  # paid to the day's seat, which the validator then moves to `new`
    reused = [S.MinerSeat(seat.uid, new.ss58_address, seat.coldkey, seat.registered_block + 1)]  # a new registration
    dropped = await score_swap_day(SwapInputs(dep=DEP, additions_doc=doc), DAY, SEATS, ON, reader=fake, current=reused)
    assert dropped.scores == {}


def test_a_seat_whose_hotkey_moved_shares_one_additions_cap() -> None:
    rows = [trade(Fake()).as_dict()]  # never checked here: only the cap is counted
    signed = lambda message, signature, hotkey: True  # noqa: E731
    adds = [
        {"hotkey": hk, "day": DAY, "trades": rows, "time_ms": T0 * 1000 + 87_000_000 + i, "signature": "0x"}
        for i, hk in enumerate(["hk-old"] * S.MAX_ADDITIONS + ["hk-new"] * S.MAX_ADDITIONS)
    ]
    mine = {"hk-old": h160_to_ss58(FILLER), "hk-new": h160_to_ss58(FILLER)}
    cutoff = int((T0 + 86_400 + ON.swap_scored_after_hours * 3600) * 1000)
    apart, _ = S.parse_additions({"additions": adds}, DAY, mine, cutoff, signed)
    shared, dropped = S.parse_additions({"additions": adds}, DAY, mine, cutoff, signed, {"hk-new": "hk-old"})
    assert len(apart) == 2 * S.MAX_ADDITIONS * len(rows)
    assert len(shared) == S.MAX_ADDITIONS * len(rows) and len(dropped) == S.MAX_ADDITIONS


@pytest.mark.parametrize("kind", ["pay_in", "cash_out"])
async def test_a_trade_with_the_fillers_own_address_or_coldkey_scores_nothing(kind: str) -> None:
    out = 4 if kind == "pay_in" else 3
    fake = Fake()
    own = (
        trade(fake, kind, out=out, customer=FILLER, delay=0),  # both of the customer's sides
        trade(fake, kind, out=out, customer=FILLER, bt_customer="0x" + "f2" * 20),  # its outside side alone
        trade(fake, kind, out=out, bt_customer=FILLER),  # its Bittensor side alone
    )
    for e in own:
        c = await check(fake, e)
        assert c.trade.reason == "the customer is the filler" and trade_score(c.trade, ON) == 0
    assert (await check(fake, trade(fake, kind, out=out))).trade.reason is None


async def test_wash_trades_with_a_second_key_score_but_always_lose_money() -> None:
    fake = Fake()
    c = await check(fake, trade(fake, customer="0x" + "f2" * 20, delay=0))
    assert c.trade.reason is None
    score = swap_scores([c.trade], ON)
    for price in (0.5, 2.0, 50.0):  # whatever the alpha price, the emission is worth less than the fee paid
        assert swap_emission_alpha(score, price, ON) * price < 1000.0 * 0.0075


async def test_a_coin_priced_by_its_feed_rounds() -> None:
    fake = Fake()
    phase = 3 << 64
    rounds = {i: (3000 + i, T0 + 3600 * (i - 1)) for i in range(1, 21)}  # one round an hour, the last at 19:00
    head = encode(["uint80", "int256", "uint256", "uint256", "uint80"], [phase | 20, 3020 * 10**8, 0, rounds[20][1], 0])
    fake.calls[("base", ETH_FEED, S.calldata("latestRoundData()", [], []), "latest")] = "0x" + head.hex()
    fake.calls[("base", ETH_FEED, S.calldata("decimals()", [], []), "latest")] = "0x" + encode(["uint8"], [8]).hex()
    for i, (answer, updated) in rounds.items():
        data = S.calldata("getRoundData(uint80)", ["uint80"], [phase | i])
        row = encode(["uint80", "int256", "uint256", "uint256", "uint80"], [phase | i, answer * 10**8, 0, updated, 0])
        fake.calls[("base", ETH_FEED, data, "latest")] = "0x" + row.hex()
    e = trade(fake, token=S.NATIVE, decimals=18, amount=10**18, coin_usd=3005.0, at=5 * 3600 - 1)
    c = await check(fake, e)
    assert c.trade.reason is None and c.detail["coin_usd"] == 3005.0 and c.trade.size_usd == pytest.approx(3005.0)
    stale = trade(fake, token=S.NATIVE, decimals=18, amount=10**18, coin_usd=3020.0, at=86_000)  # 5 h after round 20
    assert (await check(fake, stale)).trade.reason == "no fresh ETH price at the lock"


async def test_a_day_that_crosses_an_rpc_failure() -> None:
    fake = Fake()
    e = trade(fake)
    fake.down.add("base")
    checker = S.Checker(DEP, fake, ON, DAY)
    trades, _, errors = await S.check_day(checker, [e], SEATS)  # never waited for: recorded, and scores nothing
    assert trades[0].reason is not None and trades[0].reason.startswith("unreadable") and errors
    fake.down.clear()
    trades, _, errors = await S.check_day(S.Checker(DEP, fake, ON, DAY), [e], SEATS)
    assert trades[0].reason is None and not errors


async def test_a_leg_that_is_not_final_is_waited_for() -> None:
    fake = Fake()
    e = trade(fake)
    fake.finalized["base"] = 1
    with pytest.raises(ReadError):
        await check(fake, e)


def test_the_list_format() -> None:
    entry = {
        "id": h(1), "filler": FILLER, "chain": "base", "lock_tx": h(2), "claim_tx": h(3),
        "bittensor_lock_tx": h(4), "bittensor_deliver_tx": h(5),
    }  # fmt: skip
    entries, dropped = S.parse_list({"version": 1, "day": DAY, "trades": [entry, {**entry, "id": "0x12"}]}, DAY)
    assert len(entries) == 1 and len(dropped) == 1
    with pytest.raises(ValueError):
        S.parse_list({"version": 1, "day": "2026-12-19", "trades": []}, DAY)
    assert json.loads(json.dumps(entries[0].as_dict())) == {**entry, "filler": FILLER}
    # a late claim: only ever true, and only in the list
    late, dropped = S.parse_list(
        {"version": 1, "day": DAY, "trades": [{**entry, "late_claim": v} for v in (True, False, "yes", 1, None)]}, DAY
    )
    assert [e.late_claim for e in late] == [True] and len(dropped) == 4
    assert late[0].as_dict()["late_claim"] == "true" and not entries[0].late_claim
    with pytest.raises(ValueError, match="late_claim"):
        S.parse_entry({**entry, "late_claim": True}, "miner hk")


async def test_a_late_claim_scores_nothing_whoever_names_it() -> None:
    fake = Fake()
    e, other = trade(fake), trade(fake)
    listed_late = replace(e, late_claim=True)
    added = replace(e, source="miner hk-filler")  # the same trade, as its filler adds it
    checker = S.Checker(DEP, fake, ON, DAY)
    reads: list[str] = []
    check_one = checker.check

    async def counted(e: S.Entry, seats: Sequence[S.MinerSeat]) -> S.Checked:
        reads.append(e.trade_id)
        return await check_one(e, seats)

    checker.check = counted  # type: ignore[method-assign]
    trades, details, errors = await S.check_day(checker, [listed_late, other, added, listed_late], SEATS)
    assert [t.reason for t in trades] == [S.LATE_CLAIM_REASON, None, S.LATE_CLAIM_REASON, S.LATE_CLAIM_REASON]
    assert reads == [other.trade_id] and not errors and details[0]["late_claim"] == "true"
    assert swap_scores(trades, ON) == {"hk-filler": pytest.approx(trade_score(trades[1], ON))}
    # without the mark the same trade scores
    trades, _, _ = await S.check_day(S.Checker(DEP, fake, ON, DAY), [e, added], SEATS)
    assert [t.reason for t in trades] == [None, "already counted"]


# a chain whose trades also pay their filler a network fee, as Tron's do (its energy): the same chain, with the most
# added back per kind of trade
WITH_FEE = replace(
    DEP, chains={"base": replace(DEP.chains["base"], network_fee_max_usd={"pay_in": 0.6, "cash_out": 1.2})}
)


async def check_with_fee(fake: Fake, e: S.Entry) -> S.Checked:
    return await S.Checker(WITH_FEE, fake, ON, DAY).check(e, SEATS)


@pytest.mark.parametrize(("kind", "fee"), [("pay_in", 500_000), ("cash_out", 1_000_000)])
async def test_a_fill_on_a_chain_with_a_network_fee_is_judged_with_the_fee_it_was_paid(kind: str, fee: int) -> None:
    fake = Fake()
    # 5 USDC with Tron's network fee priced in: 10% of a pay-in, 20% of a sale
    e = trade(fake, kind=kind, out=4 if kind == "pay_in" else 3, amount=5 * 10**6, network_fee=fee)
    c = await check_with_fee(fake, e)
    assert c.trade.reason is None and c.trade.improvement == pytest.approx(0.0, abs=1e-4)
    assert c.detail["network_fee_usd"] == pytest.approx(fee / 1e6) and trade_score(c.trade, ON) > 0
    assert c.trade.size_usd == pytest.approx(5.0)  # the size is the coin locked, network fee and all
    # without the fee recorded the trade is not scored; on a chain without one, the fill is judged without it
    unrecorded = await check_with_fee(fake, replace(e, network_fee=None))
    assert unrecorded.trade.reason == "no network fee recorded for this base trade"
    plain = await check(fake, e)
    assert plain.trade.improvement < -0.02 and trade_score(plain.trade, ON) == 0.0


async def test_a_network_fee_is_never_added_back_above_the_deployments_most() -> None:
    fake = Fake()
    # a pay-in whose filler kept half the money and claims it as its network fee: only $0.60 is added back
    e = trade(fake, out=4, amount=5 * 10**6, network_fee=2_500_000)
    c = await check_with_fee(fake, e)
    assert c.detail["network_fee_usd"] == pytest.approx(0.6)
    assert c.trade.improvement < -0.3 and trade_score(c.trade, ON) == 0.0
    # a sale's payout gets at most its own most added back
    sale = await check_with_fee(fake, trade(fake, kind="cash_out", out=3, amount=5 * 10**6, network_fee=3_000_000))
    assert sale.detail["network_fee_usd"] == pytest.approx(1.2) and trade_score(sale.trade, ON) == 0.0
    # a fee as large as the whole trade leaves nothing to judge
    whole = await check_with_fee(fake, replace(trade(fake, out=4, amount=500_000), network_fee=500_000))
    assert whole.trade.reason == "the network fee is the whole trade"


async def test_the_lists_network_fee_holds_against_a_larger_one_in_an_addition() -> None:
    fake = Fake()
    priced = trade(fake, out=4, amount=5 * 10**6, network_fee=500_000)  # the fill kept $0.50
    listed = replace(priced, network_fee=100_000)  # the list recorded $0.10: the fill is 8% worse than the pool
    added = replace(priced, source="miner hk-filler")  # the filler's addition claims the $0.50
    trades, details, _ = await S.check_day(S.Checker(WITH_FEE, fake, ON, DAY), [listed, added], SEATS)
    assert trades[0].reason is None and trades[0].improvement < -0.02
    assert trades[1].reason == "already counted" and swap_scores(trades, ON) == {}


def test_a_network_fee_in_the_list_and_the_deployment() -> None:
    entry = {
        "id": h(1), "filler": FILLER, "chain": "tron", "lock_tx": h(2), "claim_tx": h(3),
        "bittensor_lock_tx": h(4), "bittensor_deliver_tx": h(5),
    }  # fmt: skip
    rows = [{**entry, "network_fee": "500000"}, {**entry, "network_fee": 1_000_000}, entry]
    bad = [{**entry, "network_fee": v} for v in ("-1", "0.5", True, "1" * 31, "", "500000\n", 0.5)]
    entries, dropped = S.parse_list({"version": 1, "day": DAY, "trades": rows + bad}, DAY)
    assert [x.network_fee for x in entries] == [500_000, 1_000_000, None] and len(dropped) == len(bad)
    assert entries[0].as_dict() == {**entry, "filler": FILLER, "network_fee": "500000"}
    assert "network_fee" not in entries[2].as_dict()

    def deployment(fee_max: Any) -> S.SwapDeployment:
        return S.parse_deployment(
            {
                "list_url": "https://swap.example/{day}.json",
                "bittensor": {"rpc": ["https://bt.example"], "pay_in": PAY_IN},
                "chains": {"tron": {**_base_raw(), "network_fee_max_usd": fee_max}},
            }
        )

    for fee_max in ({"swap": 1}, {"pay_in": 1}, {"pay_in": True, "cash_out": 1}, {"pay_in": -1, "cash_out": 1}, [1]):
        with pytest.raises(ValueError, match="network_fee_max_usd"):
            deployment(fee_max)
    assert deployment(None).chains["tron"].network_fee_max_usd == {}
    assert deployment({"pay_in": 4, "cash_out": 15.5}).chains["tron"].network_fee_max_usd == {
        "pay_in": 4.0,
        "cash_out": 15.5,
    }


def _base_raw() -> dict[str, Any]:
    return {"chain_id": 3448148188, "rpc": ["https://tron.example"], "escrow": ESCROW, "tokens": {}}


def test_the_deployments_ship_empty_for_mainnet() -> None:
    assert S.deployment_for("finney") is None


@pytest.mark.parametrize("seconds_per_block", [12, 1, 0.25])
async def test_the_bittensor_block_at_a_time_whatever_the_block_time(seconds_per_block: float) -> None:
    class Blocks(Fake):
        async def block(self, chain: str, number: int | str) -> dict[str, Any]:
            assert isinstance(number, int)
            return {"number": hex(number), "timestamp": hex(T0 + int((number - BT0) * seconds_per_block))}

    reader = Blocks()
    for back in (0, 1, 11, 12, 13, 600, 7_200):
        near = BT0 + 10_000
        near_ts = T0 + int(10_000 * seconds_per_block)
        n = await S.bittensor_block_at(reader, near_ts - back, near, near_ts)
        stamp = T0 + int((n - BT0) * seconds_per_block)
        after = T0 + int((n + 1 - BT0) * seconds_per_block)
        assert stamp <= near_ts - back < after


# --- review round 1: one fee one day, failures that are answers, endpoints, the day's inputs -------------------------

NEXT_DAY = "2026-12-21"


@pytest.mark.parametrize("kind", ["pay_in", "cash_out"])
async def test_a_trade_across_midnight_counts_once_on_its_outside_locks_day(kind: str) -> None:
    """A trade belongs to the day of its outside lock (the lock that pays the fee), wherever its Bittensor lock is."""
    fake = Fake()
    # the customer's lock 6 s before midnight, the filler's after it
    e = trade(fake, kind=kind, out=3, at=86_400 - 6, delay=30)
    first = await check(fake, e)
    second = await S.Checker(DEP, fake, ON, NEXT_DAY).check(e, SEATS)
    outside_day_is_first = kind == "pay_in"  # the customer's lock is the outside one in a pay-in
    scored, other = (first, second) if outside_day_is_first else (second, first)
    assert scored.trade.reason is None and trade_score(scored.trade, ON) > 0
    assert other.trade.reason == "the outside lock is not in this day"


async def test_one_outside_lock_with_bittensor_locks_on_two_days_counts_once() -> None:
    """One outside lock and its one fee, paired with a second Bittensor lock under the same hash after midnight: both
    pairings belong to the outside lock's day, where the lock counts once, and to no other day."""
    fake = Fake()
    e = trade(fake, out=3, at=86_400 - 30, delay=12)  # a pay-in: the customer's outside lock 30 s before midnight
    late = trade(fake, out=3, at=86_400, delay=5)  # another Bittensor lock, 5 s after midnight
    lock_r = fake.receipts[("base", e.lock_tx)]
    late_lock = fake.receipts[(S.BITTENSOR, late.bittensor_lock_tx)]
    # the second Bittensor lock under the first trade's hash
    data = bytes.fromhex(late_lock["logs"][0]["data"][2:])
    late_lock["logs"][0]["data"] = "0x" + (data[:64] + bytes.fromhex(e.trade_id[2:]) + data[96:]).hex()
    reused = replace(e, bittensor_lock_tx=late.bittensor_lock_tx, bittensor_deliver_tx=late.bittensor_deliver_tx)
    assert lock_r is fake.receipts[("base", reused.lock_tx)]
    day_trades, _, _ = await S.check_day(S.Checker(DEP, fake, ON, DAY), [e, reused], SEATS)
    next_trades, _, _ = await S.check_day(S.Checker(DEP, fake, ON, NEXT_DAY), [e, reused], SEATS)
    paid = [t for t in day_trades + next_trades if t.reason is None]
    alone = await S.Checker(DEP, fake, ON, DAY).check(reused, SEATS)
    assert alone.trade.reason is None  # the second pairing is a complete trade on its own
    assert len(paid) == 1 and day_trades[0].reason is None and day_trades[1].reason == "already counted"
    assert {t.reason for t in next_trades} == {"the outside lock is not in this day"}


async def test_one_bittensor_lock_with_outside_locks_on_two_days_counts_on_each_with_its_own_fee() -> None:
    """A cash-out's Bittensor lock paired with two outside locks under its hash, one before midnight and one after:
    each outside lock paid its own fee, so each pairing counts once, on its own outside lock's day."""
    fake = Fake()
    e = trade(fake, kind="cash_out", out=3, at=86_400 - 60, delay=30)  # the outside lock 30 s before midnight
    late = trade(fake, kind="cash_out", out=3, at=86_400 - 60, delay=90)  # another, 30 s after midnight
    late_lock = fake.receipts[("base", late.lock_tx)]["logs"][0]
    data = bytes.fromhex(late_lock["data"][2:])
    late_lock["data"] = "0x" + (data[:96] + bytes.fromhex(e.trade_id[2:])).hex()  # under the first trade's hash
    reused = replace(
        late, trade_id=e.trade_id, bittensor_lock_tx=e.bittensor_lock_tx, bittensor_deliver_tx=e.bittensor_deliver_tx
    )
    day_trades, _, _ = await S.check_day(S.Checker(DEP, fake, ON, DAY), [e, reused], SEATS)
    next_trades, _, _ = await S.check_day(S.Checker(DEP, fake, ON, NEXT_DAY), [e, reused], SEATS)
    assert [t.reason for t in day_trades] == [None, "the outside lock is not in this day"]
    assert [t.reason for t in next_trades] == ["the outside lock is not in this day", None]


@pytest.mark.parametrize("kind", ["pay_in", "cash_out"])
async def test_across_midnight_a_seat_counts_from_the_bittensor_lock_and_only_as_it_stood_at_the_days_end(
    kind: str,
) -> None:
    """A cash-out's seat must be registered by the customer's Bittensor lock, which may fall on the day before; a
    pay-in's seat is read at the swap day's last block, so a UID taken after midnight is not paid even when it was
    registered before the filler's Bittensor lock."""
    fake = Fake()
    if kind == "cash_out":  # the customer's Bittensor lock 30 s before the day, the filler's outside lock in it
        e = trade(fake, kind="cash_out", out=3, at=-30, delay=60)
        bt_block = BT0 - 3
        on_time = [replace(SEATS[0], registered_block=bt_block)]
        late = [replace(SEATS[0], registered_block=bt_block + 1)]
    else:  # the customer's outside lock 10 s before midnight, the filler's Bittensor lock after it
        e = trade(fake, out=3, at=86_400 - 10, delay=20)
        on_time = SEATS
        late = [replace(SEATS[0], coldkey=h160_to_ss58(CUSTOMER))]  # the day's end: the UID was another coldkey's
    paid = await S.Checker(DEP, fake, ON, DAY).check(e, on_time)
    refused = await S.Checker(DEP, fake, ON, DAY).check(e, late)
    assert paid.trade.reason is None and paid.trade.hotkey == "hk-filler"
    assert refused.trade.hotkey is None and refused.detail["reason"] == "the filler is not a miner"


async def test_a_call_the_chain_refuses_or_cannot_decode_scores_nothing_and_never_holds_the_day() -> None:
    fake = Fake()
    refused, empty = trade(fake, out=3, at=3600), trade(fake, out=3, at=7200)
    for e, answer in ((refused, Reverted('evm error: Other("gamma off")')), (empty, "0x")):
        lock_block = int(fake.receipts[("base", e.lock_tx)]["blockNumber"], 16)
        ref_block = BT0 + (fake.blocks["base"][lock_block] - T0) // 12
        key = next(k for k in fake.calls if k[1] == S.ALPHA_PRECOMPILE and k[3] == ref_block)
        fake.calls[key] = answer
    trades, _, errors = await S.check_day(S.Checker(DEP, fake, ON, DAY), [refused, empty], SEATS)
    assert trades[0].reason is not None and trades[0].reason.startswith("Reverted")
    assert trades[1].reason is not None and not errors and all(trade_score(t, ON) == 0 for t in trades)


async def test_a_receipt_not_in_the_final_block_scores_nothing() -> None:
    fake = Fake()
    e = trade(fake)
    fake.receipts[("base", e.lock_tx)]["blockHash"] = "0x" + "66" * 32  # another block's (a lying endpoint)
    c = await check(fake, e)
    assert c.trade.reason is not None and c.trade.reason.startswith("outside lock: not in the final block")


async def test_gamma_locks_are_measured_against_minting() -> None:
    fake = Fake()
    minted = await check(fake, trade(fake, out=1))
    plain = await check(fake, trade(fake, out=1, plain=True))
    plain_alpha = await check(fake, trade(fake, out=2, plain=True))  # alpha-to-Gamma delivered as alpha: the pool
    short = await check(fake, trade(fake, out=2, worse=0.05))
    assert minted.trade.reason is None and minted.detail["improvement"] == pytest.approx(0.0)
    assert plain.trade.reason is None and short.trade.reason is None
    assert plain_alpha.trade.reason is None and plain_alpha.detail["improvement"] == pytest.approx(0.0)
    assert trade_score(short.trade, ON) == 0.0  # 5% less Gamma than minting gives


@pytest.mark.parametrize("kind", ["pay_in", "cash_out"])
async def test_alpha_paid_in_tao_because_its_subnet_is_gone(kind: str) -> None:
    """HashPayIn pays an alpha lock in TAO once its subnet is gone (`PaidInTao`, the delivered amount then TAO): a
    pay-in's customer did not get the alpha it bought, so it scores nothing; a cash-out's customer was paid the coin
    at the price checked at its lock, so it stands."""
    fake = Fake()
    e = trade(fake, kind=kind, out=3)
    dl = fake.receipts[(S.BITTENSOR, e.bittensor_deliver_tx)]
    bt_id = dl["logs"][0]["topics"][1]
    dl["logs"].append({"address": PAY_IN, "topics": [S.PAYIN_PAID_IN_TAO, bt_id], "data": "0x"})
    c = await check(fake, e)
    if kind == "pay_in":
        assert c.trade.reason == "the customer was paid TAO for alpha: its subnet is gone"
    else:
        assert c.trade.reason is None
    other = trade(fake, kind=kind, out=3)  # another lock's PaidInTao changes nothing
    fake.receipts[(S.BITTENSOR, other.bittensor_deliver_tx)]["logs"].append(
        {"address": PAY_IN, "topics": [S.PAYIN_PAID_IN_TAO, h(1)], "data": "0x"}
    )
    assert (await check(fake, other)).trade.reason is None


async def test_a_stale_tao_price_on_bittensor_scores_nothing() -> None:
    fake = Fake()
    e = trade(fake)
    lock_block = int(fake.receipts[("base", e.lock_tx)]["blockNumber"], 16)
    ref_block = BT0 + (fake.blocks["base"][lock_block] - T0) // 12
    fake.tao[ref_block] = (int(TAO_USD * 1e9), ref_block - DEP.tao_price_max_age_blocks - 1)
    c = await check(fake, e)
    assert c.trade.reason == "no fresh TAO/USD on Bittensor at the customer's lock"


async def test_an_unreadable_addition_scores_nothing_at_once() -> None:
    fake = Fake()
    listed, added = trade(fake), replace(trade(fake), source="miner hk-filler")

    async def receipt(chain: str, tx: str) -> dict[str, Any] | None:
        if tx == added.claim_tx:
            raise ReadError("every endpoint timed out")
        return await Fake.receipt(fake, chain, tx)

    fake.receipt = receipt  # type: ignore[method-assign]
    trades, _, errors = await S.check_day(S.Checker(DEP, fake, ON, DAY), [listed, added], SEATS)
    assert trades[0].reason is None and trades[1].reason is not None and trades[1].reason.startswith("unreadable")
    assert len(errors) == 1


async def test_the_seats_are_read_once_and_only_for_a_day_with_entries() -> None:
    fake = Fake()
    asked: list[int] = []

    async def seats_at_day_end() -> list[S.MinerSeat]:
        asked.append(1)
        return SEATS

    empty = await score_swap_day(SwapInputs(dep=DEP), DAY, seats_at_day_end, ON, reader=fake)
    assert empty.scores == {} and not asked
    inputs = SwapInputs(dep=DEP, entries=[trade(fake)])
    result = await score_swap_day(inputs, DAY, seats_at_day_end, ON, reader=fake)
    assert asked == [1] and set(result.scores) == {"hk-filler"} and result.scores["hk-filler"] > 0


async def test_an_unreachable_bittensor_endpoint_never_holds_the_day() -> None:
    fake = Fake()
    entries = [trade(fake)]
    fake.down.add(S.BITTENSOR)
    down = await score_swap_day(SwapInputs(dep=DEP, entries=entries), DAY, SEATS, ON, reader=fake)
    assert down.scores == {} and len(down.errors) == 1
    nothing = await score_swap_day(SwapInputs(dep=DEP), DAY, SEATS, ON, reader=fake)
    assert nothing.scores == {} and not nothing.errors


def _rpc_with(answers: dict[str, Any], chain_id: int | None = None) -> tuple[Rpc, list[str]]:
    """Two endpoints, each answering by method from `answers[url]` (a dict method -> result, or an HTTP status)."""
    asked: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        url, body = str(request.url), json.loads(request.content)
        asked.append(f"{url} {body['method']}")
        got = answers[url]
        if isinstance(got, int):
            return httpx.Response(got)
        out = got[body["method"]]
        if isinstance(out, dict) and "error" in out:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": out["error"]})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": out})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    rpc = Rpc("base", list(answers), http, min_interval_s=0, attempts=1, backoff_s=0, chain_id=chain_id)
    return rpc, asked


async def test_an_endpoints_nothing_counts_only_when_every_endpoint_says_so() -> None:
    a, b = "https://a.example/", "https://b.example/"
    rpc, _ = _rpc_with({a: 429, b: {"eth_getTransactionReceipt": None}})
    with pytest.raises(ReadError):  # one failed, one said nothing: not a fact yet
        await rpc.call("eth_getTransactionReceipt", [h(1)], confirm_null=True)
    rpc, _ = _rpc_with({a: {"eth_getTransactionReceipt": None}, b: {"eth_getTransactionReceipt": None}})
    assert await rpc.call("eth_getTransactionReceipt", [h(1)], confirm_null=True) is None
    rpc, _ = _rpc_with({a: {"eth_getTransactionReceipt": None}, b: {"eth_getTransactionReceipt": {"x": 1}}})
    assert await rpc.call("eth_getTransactionReceipt", [h(1)], confirm_null=True) == {"x": 1}


async def test_an_evm_failure_is_an_answer_and_a_wrong_chain_is_not_used() -> None:
    a, b = "https://a.example/", "https://b.example/"
    failed = {"error": {"code": -32603, "message": 'evm error: Other("SubnetNotExists")'}}
    rpc, _ = _rpc_with({a: {"eth_call": failed}, b: {"eth_call": "0x01"}})
    with pytest.raises(Reverted):
        await rpc.call("eth_call", [{}, "latest"])
    rpc, asked = _rpc_with(
        {a: {"eth_chainId": "0x1", "eth_call": "0xbad"}, b: {"eth_chainId": "0x2105", "eth_call": "0x02"}}, 8453
    )
    assert await rpc.call("eth_call", [{}, "latest"]) == "0x02"
    assert f"{a} eth_call" not in asked  # the endpoint of another chain is never asked
    # an endpoint of another chain is not one of the chain's: the right chain's nothing is still a fact
    rpc, _ = _rpc_with(
        {a: {"eth_chainId": "0x1"}, b: {"eth_chainId": "0x2105", "eth_getTransactionReceipt": None}}, 8453
    )
    assert await rpc.call("eth_getTransactionReceipt", [h(1)], confirm_null=True) is None
    # a malformed answer is asked of the next endpoint
    rpc, _ = _rpc_with({a: {"eth_getBlockByNumber": {"number": "0x1"}}, b: {"eth_getBlockByNumber": {"ok": 1}}})
    assert await rpc.call("eth_getBlockByNumber", ["0x1", False], valid=lambda r: "ok" in r) == {"ok": 1}


@pytest.mark.parametrize("failure", ["silent", "limited"])
async def test_a_chain_that_stops_answering_is_not_asked_again_in_the_run(failure: str) -> None:
    """Reads that no endpoint answers at all (no connection, timeouts), a few in a row: the chain is not asked again in
    the run. A limit or an error answer is an answer: it never stops the chain's other reads."""
    asked: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if failure == "silent":
            raise httpx.ConnectError("no route", request=request)
        return httpx.Response(429)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        reader = S.ChainReader(DEP, http, min_interval_s=0)
        for r in reader.rpcs.values():
            r.attempts, r.backoff_s = 1, 0
        for i in range(S.DOWN_AFTER):
            with pytest.raises(Unreachable if failure == "silent" else ReadError):
                await reader.receipt("base", h(i + 1))
        before = len(asked)
        with pytest.raises(ReadError):
            await reader.receipt("base", h(99))
        if failure == "silent":
            assert "base" in reader.down and len(asked) == before  # not asked again
        else:
            assert "base" not in reader.down and len(asked) > before


async def test_a_dead_endpoint_is_asked_after_the_others_and_never_holds_every_read() -> None:
    """An endpoint that gave no answer at all is asked last from then on (still asked when the others fail), so its
    retries are spent once, not on every read; it moves back to its place once it answers."""
    a, b = "https://a.example/", "https://b.example/"
    asked: list[str] = []
    b_up = [True]
    a_up = [False]

    def handle(request: httpx.Request) -> httpx.Response:
        url, body = str(request.url), json.loads(request.content)
        asked.append(url)
        if (url == a and not a_up[0]) or (url == b and not b_up[0]):
            raise httpx.ConnectError("no route", request=request)
        result = None if body["method"] == "eth_getTransactionReceipt" else "0x01"  # an unknown transaction
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        rpc = Rpc("base", [a, b], http, min_interval_s=0, attempts=3, backoff_s=0)
        for _ in range(10):
            assert await rpc.call("eth_call", [{}, "latest"]) == "0x01"
        assert asked.count(a) == 3 and asked.count(b) == 10  # a's three tries, once
        asked.clear()
        for i in range(10):  # unknown transactions (as made-up entries name): b's null is not confirmed by asking a
            with pytest.raises(ReadError):
                await rpc.call("eth_getTransactionReceipt", [h(i)], confirm_null=True)
        assert asked == [b] * 10
        asked.clear()
        b_up[0], a_up[0] = False, True  # b dies, a comes back: a is still asked when b fails
        assert await rpc.call("eth_call", [{}, "latest"]) == "0x01"
        assert asked == [b] * 3 + [a]
        asked.clear()
        assert await rpc.call("eth_call", [{}, "latest"]) == "0x01" and asked == [a]


async def test_a_refused_call_is_an_answer_and_resets_the_silent_count() -> None:
    """Silent, silent, refused, silent: the chain answered in between, so it is not marked down."""
    script = ["silent", "silent", "refused", "silent"]

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if script[0] == "silent":
            raise httpx.ConnectError("no route", request=request)
        if body["method"] == "eth_chainId":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": hex(8453)})
        error = {"code": -32603, "message": 'evm error: Other("SubnetNotExists")'}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": error})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        reader = S.ChainReader(DEP, http, min_interval_s=0)
        for r in reader.rpcs.values():
            r.attempts, r.backoff_s = 1, 0
        while script:
            expected = Unreachable if script[0] == "silent" else Reverted  # the call itself refused
            with pytest.raises(expected):
                await reader._call("base", "eth_call", [{}, "latest"])
            script.pop(0)
        assert "base" not in reader.down


async def test_the_chains_tao_price_is_decoded_from_its_storage() -> None:
    import struct

    value = "0x" + (struct.pack("<QQQ", 412_500_000_000, 413_000_000_000, 6_999_990) + b"\0" * 8).hex()

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        result = {"chain_getBlockHash": "0x" + "ab" * 32, "state_getStorage": value}[body["method"]]
        if body["method"] == "state_getStorage":
            assert body["params"] == [S.TAO_USD_KEY, "0x" + "ab" * 32]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        reader = S.ChainReader(DEP, http, min_interval_s=0)
        assert await reader.tao_usd(7_000_000) == (412_500_000_000, 6_999_990)
        value = "0x0100"
        assert await reader.tao_usd(7_000_001) is None  # not three numbers: no price


async def test_the_days_list_and_additions_are_read_once_and_never_waited_for(tmp_path: Any) -> None:
    dep_file = tmp_path / "dep.json"
    raw = json.loads(json.dumps({**{"list_url": DEP.list_url, "additions_url": DEP.additions_url}}))
    raw["bittensor"] = {"rpc": ["https://bt.example"], "pay_in": PAY_IN}
    raw["chains"] = {}
    dep_file.write_text(json.dumps(raw))
    served: dict[str, int] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        status = served.get(request.url.host, 404)
        if status != 200:
            return httpx.Response(status)
        if request.url.host == "swap.example":
            return httpx.Response(200, json={"version": 1, "day": DAY, "trades": []})
        return httpx.Response(200, json={"day": DAY, "additions": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        missing = await fetch_swap_inputs("test", str(dep_file), DAY, http)
        assert not missing.errors and len(missing.notes) == 2 and not missing.entries  # not published: noted
        served.update({"swap.example": 200, "service.example": 200})
        got = await fetch_swap_inputs("test", str(dep_file), DAY, http)
        assert not got.errors and got.additions_doc == {"day": DAY, "additions": []}


# --- release review: bounded work, strict values, shipped deployments ---------------------------------------------


def test_a_value_with_a_trailing_newline_is_refused() -> None:
    row = trade(Fake()).as_dict()
    for k in ("id", "filler", "lock_tx", "chain"):
        with pytest.raises(ValueError):
            S.parse_entry({**row, k: row[k] + "\n"}, "list")
    assert S.parse_entry(row, "list").trade_id == row["id"]


def test_every_shipped_deployment_parses_with_https_templates() -> None:
    raw = json.loads(S.DEPLOYMENTS_FILE.read_text())
    assert set(raw) == {"finney", "test"}
    for entry in raw.values():
        if entry is None:
            continue
        dep = S.parse_deployment(entry)  # a broken release file fails here, not on every validator
        assert dep.list_url.startswith("https://") and dep.additions_url.startswith("https://")
        assert all(u.startswith("https://") for c in dep.chains.values() for u in c.rpc)
    good = {"list_url": "https://x.example/{day}.json", "bittensor": {"rpc": ["https://bt"], "pay_in": PAY_IN}}
    for bad in (
        "https://x/{day}/{other}.json",
        "https://x/{0}.json",
        "https://x/{day",
        "https://x/list.json",
        "x{day}",
    ):
        with pytest.raises(ValueError, match="list_url"):
            S.parse_deployment({**good, "list_url": bad, "chains": {}})
    with pytest.raises(ValueError, match="additions_url"):
        S.parse_deployment({**good, "additions_url": "https://x/{days}", "chains": {}})


async def test_a_document_is_fetched_again_after_a_failure_and_read_within_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    monkeypatch.setattr(S, "FETCH_PAUSE_S", 0.0)
    answers: list[Any] = []

    async def slow() -> Any:
        yield b"["
        await asyncio.sleep(5)
        yield b"]"

    def handle(request: httpx.Request) -> httpx.Response:
        a = answers.pop(0)
        if a == "drop":
            raise httpx.ConnectError("reset", request=request)
        if a == "slow":
            return httpx.Response(200, content=slow())
        if isinstance(a, int):
            return httpx.Response(a)
        return httpx.Response(200, content=a)

    url = "https://swap.example/days/x.json"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        answers[:] = [503, "drop", b'{"ok": 1}']
        assert (await S.fetch_json(http, url))[0] == {"ok": 1}  # two failures, then the document
        answers[:] = [503, 429, "drop"]
        with pytest.raises(ValueError, match="ConnectError"):
            await S.fetch_json(http, url)
        answers[:] = [404]
        with pytest.raises(NotPublished):
            await S.fetch_json(http, url)
        answers[:] = [b"[" * 100_000 + b"]" * 100_000]
        with pytest.raises(ValueError, match="not JSON"):
            await S.fetch_json(http, url)  # nested past Python's limit: not a document
        monkeypatch.setattr(S, "MAX_DOC_BYTES", 100)
        answers[:] = [b"[" + b"1," * 100 + b"1]"]
        with pytest.raises(ValueError, match="over 100 bytes"):
            await S.fetch_json(http, url)
        monkeypatch.setattr(S, "FETCH_TIMEOUT_S", 0.2)
        answers[:] = ["slow", "slow", "slow"]
        with pytest.raises(ValueError, match="TimeoutError"):
            await S.fetch_json(http, url)  # a server that answers a byte at a time never holds the day


async def test_an_answer_too_large_or_too_slow_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    monkeypatch.setattr(evm, "MAX_ANSWER_BYTES", 1_000)
    big = {"jsonrpc": "2.0", "id": 1, "result": "0x" + "00" * 1_000}
    small = {"jsonrpc": "2.0", "id": 1, "result": "0x01"}
    serve: dict[str, Any] = {}

    async def slow() -> Any:
        yield b'{"jsonrpc": "2.0",'
        await asyncio.sleep(5)
        yield b'"id": 1, "result": "0x01"}'

    def handle(request: httpx.Request) -> httpx.Response:
        a = serve[request.url.host]
        return httpx.Response(200, content=slow()) if a == "slow" else httpx.Response(200, json=a)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        rpc = Rpc("base", ["https://a.example", "https://b.example"], http, 0, attempts=1, backoff_s=0, timeout_s=0.2)
        serve.update({"a.example": big, "b.example": small})
        assert await rpc.call("eth_blockNumber", []) == "0x01"  # one endpoint's huge answer: the next is asked
        serve["b.example"] = big
        with pytest.raises(evm.Oversized):
            await rpc.call("eth_blockNumber", [])  # every endpoint's: an answer about the chain
        serve.update({"a.example": "slow", "b.example": "slow"})
        with pytest.raises(Unreachable):
            await rpc.call("eth_blockNumber", [])  # a byte at a time: cut off at the deadline


async def test_a_kept_receipt_has_only_the_contracts_logs_and_a_down_chain_is_asked_again() -> None:
    import time

    asked: list[str] = []
    logs = [{"address": ESCROW, "topics": ["0x01"], "data": "0x"}, {"address": JUNK, "topics": ["0x02"], "data": "0x"}]

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked.append(body["method"])
        result: Any = hex(8453)
        if body["method"] == "eth_getTransactionReceipt":
            result = {"status": "0x1", "blockNumber": "0x5", "blockHash": "0xab", "logs": logs, "from": JUNK}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        reader = S.ChainReader(DEP, http, min_interval_s=0)
        r = await reader.receipt("base", h(1))
        assert r == {"status": "0x1", "blockNumber": "0x5", "blockHash": "0xab", "logs": [logs[0]]}
        reader.down["base"], reader._down_at["base"] = "gone", time.monotonic()
        with pytest.raises(ReadError, match="unreachable"):
            await reader.receipt("base", h(2))
        reader._down_at["base"] = time.monotonic() - S.DOWN_FOR_S - 1
        again = await reader.receipt("base", h(2))
        assert again is not None and again["logs"] == [logs[0]] and "base" not in reader.down


async def test_the_days_checks_are_bounded_and_unreadable_entries_read_again_once() -> None:
    import time

    fake = Fake()
    good = trade(fake)
    junk = [replace(trade(fake), lock_tx=h(900_000 + i), source="miner hkX") for i in range(6)]
    listed_junk = [replace(trade(fake), lock_tx=h(910_000 + i)) for i in range(5)]
    trades, _, errors = await S.check_day(S.Checker(DEP, fake, ON, DAY), [good, *listed_junk, *junk], SEATS)
    reasons = [t.reason or "" for t in trades]
    assert reasons[0] == "" and all("no such transaction" in r for r in reasons[1:6])  # the list is never cut short
    assert all("no such transaction" in r for r in reasons[6:9]) and not errors
    assert all(r.startswith(f"not read: {S.MAX_FAILED_ADDED} of this miner's") for r in reasons[9:])
    # past the swap side's time: the rest is not read, and recorded once
    trades, _, errors = await S.check_day(S.Checker(DEP, fake, ON, DAY), [good], SEATS, time.monotonic() - 1)
    assert trades[0].reason == "not read: the swap side's time ran out"
    assert errors == ["the swap side's time ran out: 1 entries not read"]

    class Recovering(Fake):
        def forget_down(self) -> None:
            self.down.clear()

    fake2 = Recovering()
    e = trade(fake2)
    fake2.down.add("base")  # a short outage during the run: read again once at the end, every chain asked again
    trades, _, errors = await S.check_day(S.Checker(DEP, fake2, ON, DAY), [e, e], SEATS)
    assert trades[0].reason is None and trades[1].reason == "already counted" and not errors


async def test_a_read_that_fails_once_settles_exactly_as_one_that_never_failed() -> None:
    """Every validator whose reads all succeed gets the same result, even when one of them had to read an entry twice:
    the cap on a miner's failed additions and which entry of a trade counts are settled in order after every read."""

    class FlakyOnce(Fake):
        def __init__(self, flaky: str) -> None:
            super().__init__()
            self.flaky = {flaky}

        async def receipt(self, chain: str, tx: str) -> dict[str, Any] | None:
            if tx in self.flaky:
                self.flaky.discard(tx)
                raise ReadError(f"{chain} timed out")
            return await super().receipt(chain, tx)

        def forget_down(self) -> None:
            self.down.clear()

    def build(fake: Fake) -> list[S.Entry]:
        global _n
        _n = iter(range(500, 10**6))  # the same trades in every run
        listed = trade(fake)
        variant = replace(listed, network_fee=1, source="miner hkY")  # the same trade, added with another field
        bad = [replace(trade(fake), lock_tx=h(950_000 + i), source="miner hkX") for i in range(3)]
        real = replace(trade(fake), source="miner hkX")
        return [listed, *bad, real, variant]

    runs = []
    for flaky in ("", h(950_001), "listed"):
        fake = FlakyOnce(flaky)
        entries = build(fake)
        if flaky == "listed":
            fake.flaky = {entries[0].lock_tx}
        trades, details, errors = await S.check_day(S.Checker(DEP, fake, ON, DAY), entries, SEATS)
        runs.append(([t.reason for t in trades], [d["source"] for d in details if d.get("reason") is None], errors))
    assert runs[0] == runs[1] == runs[2]
    reasons, counted, errors = runs[0]
    assert counted == ["list"] and reasons[5] == "already counted" and not errors  # the list's entry keeps its trade
    assert reasons[4] is not None and reasons[4].startswith("not read: 3 of this miner's")


async def test_checks_read_ahead_give_the_same_day_without_reading_again(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    class Counting(Fake):
        reads = 0

        async def receipt(self, chain: str, tx: str) -> dict[str, Any] | None:
            self.reads += 1
            return await super().receipt(chain, tx)

    fake = Counting()
    good, sale = trade(fake), trade(fake, "cash_out", out=3)
    own = trade(fake, customer=FILLER)  # fails a check on every read
    missing = replace(trade(fake), lock_tx=h(920_000))  # no node has it yet
    entries = [good, sale, own, missing, replace(good, source="miner hk-filler")]
    plain = await S.check_day(S.Checker(DEP, fake, ON, DAY), entries, SEATS)
    ahead, past = S.ReadAhead(), time.monotonic() - 1

    async def day(deadline: float | None = None, seats: list[S.MinerSeat] = SEATS) -> Any:
        fake.reads = 0
        return await S.check_day(S.Checker(DEP, fake, ON, DAY), entries, seats, deadline, ahead)

    assert await day() == plain and len(ahead) == 2  # the trades that pass; a check failed once is not final
    assert await day() == plain and len(ahead) == 2  # nor one failed again at once
    late = await day(past)  # the time is out: what is kept still counts, the rest is not read
    assert [t.reason for t in late[0][:2]] == [None, None] and fake.reads == 0
    assert all("time ran out" in (t.reason or "") for t in late[0][2:4])
    monkeypatch.setattr(S, "CONFIRM_AFTER_S", 0.0)
    assert await day() == plain and len(ahead) == 4 and fake.reads > 0  # failed alike later: final
    assert await day(past) == plain and fake.reads == 0
    entries, whole = [], entries
    # nothing published could be fetched, so the seats are not read either: nothing kept is lost
    assert await day(None, []) == ([], [], []) and len(ahead) == 4
    entries = whole
    # an addition of a kept trade is recorded as its miner's, and what a pass settled never leaks into the next
    entries = [replace(good, source="miner hk-filler"), good]
    trades, details, _ = await day(past)
    assert [t.reason for t in trades] == [None, "already counted"] and details[0]["source"] == "miner hk-filler"
    # other seats, another deployment or other parameters: nothing kept is used
    other = [replace(SEATS[0], uid=9)]
    _, details, _ = await day(None, other)
    assert fake.reads > 0 and details[0]["uid"] == 9
    for changed in (
        S.Checker(replace(DEP, tao_price_max_age_blocks=299), fake, ON, DAY),
        S.Checker(DEP, fake, replace(ON, swap_settle_hours=1.5), DAY),
    ):
        fake.reads = 0
        await S.check_day(changed, entries, SEATS, None, ahead)
        assert fake.reads > 0


async def test_what_a_pass_settled_never_leaks_into_what_is_kept() -> None:
    fake, ahead = Fake(), S.ReadAhead()
    good = trade(fake)
    twin = replace(good, network_fee=5)  # the same trade in other words: read, then already counted

    async def reasons(entries: list[S.Entry], deadline: float | None = None) -> list[str | None]:
        trades, _, _ = await S.check_day(S.Checker(DEP, fake, ON, DAY), entries, SEATS, deadline, ahead)
        return [t.reason for t in trades]

    assert await reasons([good, twin]) == [None, "already counted"] and len(ahead) == 2
    assert await reasons([twin, good], 0.0) == [None, "already counted"]
    assert await reasons([twin], 0.0) == [None]


async def test_kept_failures_count_toward_a_miners_cap_as_read_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(S, "CONFIRM_AFTER_S", 0.0)
    fake, ahead = Fake(), S.ReadAhead()
    bad = [replace(trade(fake), lock_tx=h(930_000 + i), source="miner hkX") for i in range(S.MAX_FAILED_ADDED)]
    entries = [*bad, replace(trade(fake), source="miner hkX"), replace(trade(fake), source="miner hk-filler")]
    plain = await S.check_day(S.Checker(DEP, fake, ON, DAY), entries, SEATS)
    for _ in range(3):
        assert await S.check_day(S.Checker(DEP, fake, ON, DAY), entries, SEATS, None, ahead) == plain
    assert len(ahead) == S.MAX_FAILED_ADDED + 1  # the capped one is never read
    assert await S.check_day(S.Checker(DEP, fake, ON, DAY), entries, SEATS, 0.0, ahead) == plain


async def test_a_chain_that_stands_still_never_settles_a_trade_as_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(S, "CONFIRM_AFTER_S", 0.0)
    fake, ahead = Fake(), S.ReadAhead()
    e, checker = trade(fake), S.Checker(DEP, fake, ON, DAY)
    for chain, tx in (("base", e.claim_tx), (S.BITTENSOR, e.bittensor_deliver_tx)):
        kept = fake.receipts.pop((chain, tx))  # the endpoints stopped before this block
        final, fake.final_ts = fake.final_ts, checker.settle_s
        was = fake.finalized[S.BITTENSOR]
        fake.finalized[S.BITTENSOR] = BT0 + (checker.settle_s - T0) // 12
        for _ in range(3):
            trades, _, errors = await S.check_day(S.Checker(DEP, fake, ON, DAY), [e], SEATS, None, ahead)
            assert str(trades[0].reason).startswith("unreadable") and len(errors) == 1 and len(ahead) == 0
        fake.receipts[(chain, tx)], fake.final_ts, fake.finalized[S.BITTENSOR] = kept, final, was
    trades, _, _ = await S.check_day(S.Checker(DEP, fake, ON, DAY), [e], SEATS, None, ahead)
    assert trades[0].reason is None and len(ahead) == 1


async def test_a_trade_priced_under_an_earlier_phase_of_its_feed_is_read_again() -> None:
    fake, ahead = Fake(), S.ReadAhead()
    priced = replace(DEP, chains={"base": replace(DEP.chains["base"], feeds={"USDC": ETH_FEED})})
    e = trade(fake)
    lock_ts = T0 + 3600

    def serve(phase: int, price: float) -> None:
        latest = (phase << 64) | 1
        fake.calls[("base", ETH_FEED, S.calldata("decimals()", [], []), "latest")] = "0x" + encode(["uint8"], [8]).hex()
        answer = [latest, int(price * 1e8), lock_ts - 60, lock_ts - 60, latest]
        out = "0x" + encode(["uint80", "int256", "uint256", "uint256", "uint80"], answer).hex()
        fake.calls[("base", ETH_FEED, S.calldata("latestRoundData()", [], []), "latest")] = out
        fake.calls[("base", ETH_FEED, S.calldata("getRoundData(uint80)", ["uint80"], [latest]), "latest")] = out

    async def coin_usd() -> float:
        _, details, _ = await S.check_day(S.Checker(priced, fake, ON, DAY), [e], SEATS, None, ahead)
        assert details[0]["reason"] is None and len(ahead) == 1
        return float(details[0]["coin_usd"])

    serve(1, 1.0)
    assert await coin_usd() == 1.0
    serve(1, 1.01)  # (a round never changes: only to show what is kept is used)
    assert await coin_usd() == 1.0
    serve(2, 0.999)
    assert await coin_usd() == 0.999
    # the phase cannot be read, or its answer cannot be decoded: what is kept stands, and the day is settled
    head = ("base", ETH_FEED, S.calldata("latestRoundData()", [], []), "latest")
    for answer in ("0x", "0x1234", ReadError("no endpoint"), evm.Oversized("too large"), Reverted("refused")):
        fake.calls[head] = answer
        assert await coin_usd() == 0.999


async def test_a_chain_that_comes_back_during_the_run_is_read_to_its_new_final_block() -> None:
    class Halted(Fake):
        def forget_down(self) -> None:
            self.finalized["base"] = 10**9  # the chain went on while the other entries were read

    fake = Halted()
    e = trade(fake)
    fake.finalized["base"] = 1
    trades, _, errors = await S.check_day(S.Checker(DEP, fake, ON, DAY), [e], SEATS)
    assert trades[0].reason is None and not errors


async def test_a_failure_that_clears_and_an_unreadable_entry_are_never_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(S, "CONFIRM_AFTER_S", 0.0)
    fake, ahead = Fake(), S.ReadAhead()
    e = trade(fake)
    receipt_of = fake.receipts.pop(("base", e.lock_tx))  # the nodes asked do not have it yet

    async def reason() -> str | None:
        trades, _, _ = await S.check_day(S.Checker(DEP, fake, ON, DAY), [e], SEATS, None, ahead)
        return trades[0].reason

    assert "no such transaction" in str(await reason()) and len(ahead) == 0
    fake.receipts[("base", e.lock_tx)] = {**receipt_of, "status": "0x0"}
    assert "failed" in str(await reason()) and len(ahead) == 0  # another failure: not the same answer twice
    del fake.receipts[("base", e.lock_tx)]
    fake.down.add("base")
    for _ in range(3):
        assert str(await reason()).startswith("unreadable") and len(ahead) == 0
    fake.down.clear()
    fake.receipts[("base", e.lock_tx)] = receipt_of
    assert await reason() is None and len(ahead) == 1

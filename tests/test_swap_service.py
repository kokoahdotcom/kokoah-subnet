"""Swap miners' additions (specification section 17): the service takes a registered hotkey's signed trades for a day
until the day's swaps are scored, and serves them; validators keep only what the hotkey itself signed."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from bittensor.evm.addresses import h160_to_ss58
from bittensor.keyfiles import Keypair
from fastapi.testclient import TestClient

from kokoah_subnet.agent import service as service_module
from kokoah_subnet.agent.service import create_app
from kokoah_subnet.mechanism import DEFAULT
from kokoah_subnet.validator.swap import MAX_ADDITIONS, addition_message, default_verifier, parse_additions

DAY = "2026-12-20"
START = datetime(2026, 12, 20, tzinfo=UTC).timestamp()
CLOSE = START + 86_400 + 25 * 3600  # scored with the next day, at 01:00 UTC
ALICE, BOB = Keypair.create_from_uri("//Alice"), Keypair.create_from_uri("//Bob")
TRADE = {
    "id": "0x" + "11" * 32,
    "filler": "0x" + "f1" * 20,
    "chain": "base",
    "lock_tx": "0x" + "21" * 32,
    "claim_tx": "0x" + "22" * 32,
    "bittensor_lock_tx": "0x" + "23" * 32,
    "bittensor_deliver_tx": "0x" + "24" * 32,
}


MINE = {ALICE.ss58_address: h160_to_ss58(TRADE["filler"])}  # Alice's hotkey, on the filler's coldkey


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock(START + 86_400 + 600)


@pytest.fixture
def service(tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(service_module, "DEFAULT", replace(DEFAULT, swap_from="2026-12-01"))
    app = create_app(
        tmp_path / "svc",
        verify=default_verifier,
        is_registered=lambda hk: hk == ALICE.ss58_address,
        clock=clock,
        netuid=39,
    )
    return TestClient(app)


def body(clock: Clock, key: Keypair = ALICE, trades: list[dict[str, Any]] | None = None, **kw: Any) -> dict[str, Any]:
    rows = trades if trades is not None else [TRADE]
    time_ms = int(clock() * 1000)
    signature = "0x" + bytes(key.sign(addition_message(DAY, key.ss58_address, rows, time_ms).encode())).hex()
    return {"hotkey": key.ss58_address, "day": DAY, "trades": rows, "time_ms": time_ms, "signature": signature, **kw}


def test_a_signed_addition_is_kept_and_served_for_validators(service: TestClient, clock: Clock) -> None:
    r = service.post("/swap/additions", json=body(clock))
    assert r.status_code == 200 and r.json() == {"accepted": 1, "day": DAY}
    doc = service.get(f"/swap/additions/{DAY}").json()
    assert len(doc["additions"]) == 1 and doc["additions"][0]["trades"] == [TRADE]
    entries, dropped = parse_additions(doc, DAY, MINE, int(CLOSE * 1000))
    assert [e.trade_id for e in entries] == [TRADE["id"]] and not dropped
    assert entries[0].source == f"miner {ALICE.ss58_address}"


def test_a_tron_trade_is_added_with_its_network_fee(service: TestClient, clock: Clock) -> None:
    tron = {**TRADE, "chain": "tron", "network_fee": "500000"}
    assert service.post("/swap/additions", json=body(clock, trades=[tron])).status_code == 200
    doc = service.get(f"/swap/additions/{DAY}").json()
    entries, dropped = parse_additions(doc, DAY, MINE, int(CLOSE * 1000))
    assert [e.network_fee for e in entries] == [500_000] and not dropped
    for fee in ("-5", "0.5"):
        rows = [{**tron, "network_fee": fee, "id": "0x" + "12" * 32}]
        assert service.post("/swap/additions", json=body(clock, trades=rows)).status_code == 400


def test_what_the_service_refuses(service: TestClient, clock: Clock) -> None:
    unsigned = {**body(clock), "signature": "0x" + "00" * 64}
    assert service.post("/swap/additions", json=unsigned).status_code == 403
    assert service.post("/swap/additions", json=body(clock, BOB)).status_code == 403  # not registered
    bad = {**TRADE, "lock_tx": "0x12"}
    assert service.post("/swap/additions", json=body(clock, trades=[bad])).status_code == 400
    assert service.post("/swap/additions", json=body(clock, trades=[])).status_code == 400
    stale = body(clock)
    clock.t += 600
    assert service.post("/swap/additions", json=stale).status_code == 400  # signed too long ago
    padded = {**TRADE, "note": "x" * 100}
    assert service.post("/swap/additions", json=body(clock, trades=[padded])).status_code == 400  # unknown fields
    late = {**TRADE, "late_claim": True}  # only the list says a claim was late
    assert service.post("/swap/additions", json=body(clock, trades=[late])).status_code == 400
    assert service.post("/swap/additions", json=body(clock, trades=[TRADE] * 21)).status_code == 400  # too many
    big = body(clock, note="x" * 40_000)
    assert service.post("/swap/additions", json=big).status_code == 413  # capped before it is read
    clock.t = CLOSE + 1
    assert service.post("/swap/additions", json=body(clock)).status_code == 403  # the day is closed
    clock.t = START - 60
    assert service.post("/swap/additions", json=body(clock)).status_code == 403  # the day has not begun
    assert service.get(f"/swap/additions/{DAY}").json()["additions"] == []


def other(i: int) -> list[dict[str, Any]]:
    return [{**TRADE, "id": "0x" + f"{i + 1:064x}"}]


def test_one_addition_once_and_a_few_a_day(service: TestClient, clock: Clock) -> None:
    first = body(clock)
    assert service.post("/swap/additions", json=first).status_code == 200
    assert service.post("/swap/additions", json=first).status_code == 409
    clock.t += 1
    assert service.post("/swap/additions", json=body(clock)).status_code == 409  # the same trades, signed again
    for i in range(MAX_ADDITIONS - 1):
        clock.t += 1
        assert service.post("/swap/additions", json=body(clock, trades=other(i))).status_code == 200
    clock.t += 1
    assert service.post("/swap/additions", json=body(clock, trades=other(99))).status_code == 429


def test_a_signature_has_one_spelling_so_nobody_can_use_up_a_miners_additions(
    service: TestClient, clock: Clock
) -> None:
    signed = body(clock)
    sig = signed["signature"]
    for spelling in (sig[2:], "0X" + sig[2:], "0x" + sig[2:].upper(), sig[:10] + " " + sig[10:], sig + "00"):
        assert service.post("/swap/additions", json={**signed, "signature": spelling}).status_code == 400
    assert service.post("/swap/additions", json=signed).status_code == 200
    # a copy served in another spelling counts once at the validators, and never against the miner's cap
    copies = [signed, {**signed, "signature": sig[2:]}, {**signed, "signature": "0x" + sig[2:].upper()}]
    for i in range(MAX_ADDITIONS - 1):
        clock.t += 1
        copies.append(body(clock, trades=other(i)))
    entries, dropped = parse_additions({"day": DAY, "additions": copies}, DAY, MINE, int(CLOSE * 1000))
    assert len(entries) == MAX_ADDITIONS and dropped == [
        "addition 1: a repeat of an earlier addition",
        "addition 2: a repeat of an earlier addition",
    ]


def test_a_day_has_one_spelling(service: TestClient, clock: Clock) -> None:
    for day in ("2026-12-5", "2026-12-05 ", "20261220"):
        assert service.post("/swap/additions", json={**body(clock), "day": day}).status_code == 400
        assert service.get(f"/swap/additions/{day}").status_code in (400, 404)


def test_only_days_the_track_counts_take_additions_and_they_close_before_validators_read(
    service: TestClient, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.t = CLOSE - service_module.ADDITIONS_CLOSE_EARLY_S + 1  # validators read at CLOSE, by their own clocks
    assert service.post("/swap/additions", json=body(clock)).status_code == 403
    clock.t = CLOSE - service_module.ADDITIONS_CLOSE_EARLY_S - 60
    assert service.post("/swap/additions", json=body(clock)).status_code == 200
    monkeypatch.setattr(service_module, "DEFAULT", DEFAULT)  # the track off: no day counts
    clock.t -= 60
    r = service.post("/swap/additions", json=body(clock, trades=other(1)))
    assert r.status_code == 403 and "does not count" in r.json()["detail"]


def test_validators_drop_what_the_service_could_have_made_up(service: TestClient, clock: Clock) -> None:
    doc = {"day": DAY, "additions": [{**body(clock), "trades": [{**TRADE, "filler": "0x" + "ee" * 20}]}]}
    entries, dropped = parse_additions(doc, DAY, MINE, int(CLOSE * 1000))
    assert entries == [] and dropped and "not signed" in dropped[0]


def test_validators_keep_only_the_signers_own_fills(service: TestClient, clock: Clock) -> None:
    other = {**TRADE, "id": "0x" + "12" * 32, "filler": "0x" + "ee" * 20}  # someone else's fill
    doc = {"day": DAY, "additions": [body(clock, trades=[TRADE, other])]}
    entries, dropped = parse_additions(doc, DAY, MINE, int(CLOSE * 1000))
    assert [e.trade_id for e in entries] == [TRADE["id"]]
    assert len(dropped) == 1 and "the signer's own coldkey" in dropped[0]

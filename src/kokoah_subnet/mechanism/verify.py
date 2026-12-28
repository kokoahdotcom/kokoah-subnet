"""Numerical checks of the claims in the mechanism specification. Run: uv run kokoah-subnet verify

Each check prints its figures and PASS or FAIL; the exit code is non-zero if any check fails.
"""

from __future__ import annotations

import random
import sys
from collections.abc import Callable
from dataclasses import replace

from kokoah_subnet.mechanism import DEFAULT, allocate, ema
from kokoah_subnet.mechanism.skill import skill_factor, skill_raw
from kokoah_subnet.mechanism.skillpool import (
    adjusted_skill,
    passes_entry,
    record_days,
    record_factor,
    skill_weight,
    volume_factor,
)
from kokoah_subnet.mechanism.swap import SwapTrade, swap_emission_alpha, swap_scores
from kokoah_subnet.mechanism.weekly import week_score

P = DEFAULT
A = P.miner_pool_alpha
failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def pool_conservation() -> None:
    print("1. The whole miner pool is paid every day (no caps, no burn)")
    rng = random.Random(1)
    worst = 0.0
    for _ in range(2000):
        vol = {f"m{i}": rng.random() * 1000 for i in range(rng.randint(1, 30))}
        skl = {f"m{i}": max(0.0, rng.random() - 0.6) for i in range(rng.randint(0, 30))}
        alloc = allocate(vol, skl, 1.0, P)
        worst = max(worst, abs(alloc.paid_alpha - A))
    check("paid = pool on 2,000 random days", worst < 1e-6, f"worst gap {worst:.2e} alpha")
    alloc = allocate({"a": 1.0}, {"b": 1.0}, 1.0, P)
    check("80/20 split", abs(alloc.volume_pool - 0.8 * A) < 1e-9 and abs(alloc.skill_pool - 0.2 * A) < 1e-9)
    check("empty skill pool joins the volume pool", abs(allocate({"a": 1.0}, {}, 1.0, P).volume_pool - A) < 1e-9)


def volume_pool_sybil() -> None:
    print("2. The volume pool is proportional to fees: splitting or merging accounts changes nothing")
    for k in (1, 2, 5, 20):
        one = allocate({"x": 900.0, "rest": 600.0}, {}, 1.0, P).pays["x"]
        split = allocate({**{f"x{i}": 900.0 / k for i in range(k)}, "rest": 600.0}, {}, 1.0, P).pays
        total = sum(v for key, v in split.items() if key.startswith("x"))
        check(f"k = {k}", abs(total - one) < 1e-6, f"{total:.3f} vs {one:.3f} alpha")


def lottery(r: random.Random) -> float:
    """Small steady gains with a little noise, and a 5% chance a day of a 7.5% loss (a strategy that hides its risk
    until it lands)."""
    return 0.004 + r.gauss(0, 0.001) if r.random() > 0.05 else -0.075


def entry_rates() -> None:
    print("3. Entry test (PSR >= 0.95 over the record since joining, 30 to 90 days): who gets into the skill pool")
    profiles: dict[str, Callable[[random.Random], float]] = {
        "zero edge": lambda r: r.gauss(0, 0.02),
        "lottery": lottery,
        "real edge (Sharpe 1.6/yr)": lambda r: r.gauss(0.001, 0.01),
        "strong edge (Sharpe 3.2/yr)": lambda r: r.gauss(0.002, 0.01),
    }
    for days in (P.entry_min_days, P.entry_days):
        rates = {}
        for name, gen in profiles.items():
            rng = random.Random(7)
            n = 2000
            rates[name] = sum(passes_entry([gen(rng) for _ in range(days)], P) for _ in range(n)) / n
        print(f"      {days} days: " + ", ".join(f"{k} {v:.1%}" for k, v in rates.items()))
        check(f"{days} days: zero-edge accounts pass at most 5% of the time", rates["zero edge"] <= 0.05)
        if days == P.entry_days:
            check(f"{days} days: lottery accounts pass at most 2%", rates["lottery"] <= 0.02)
            check(
                f"{days} days: strong edges pass more than ten times as often as luck",
                rates["strong edge (Sharpe 3.2/yr)"] > 10 * max(rates["zero edge"], 0.001),
            )
    check(
        "a longer record weighs more, up to 90 days",
        record_factor(P.entry_min_days, P) == P.record_start_weight
        and record_factor(P.entry_min_days, P) < record_factor(60, P) < record_factor(P.entry_days, P) == 1.0
        and record_factor(400, P) == 1.0,
    )


def luck_weight() -> None:
    days = 180
    print(
        f"4. Skill weight per account over its first {days} days (record from 30 days, record weight, entry test,"
        " luck floor, full volume factor)"
    )
    profiles: dict[str, Callable[[random.Random], float]] = {
        "zero edge": lambda r: r.gauss(0, 0.02),
        "lottery": lottery,
        "strong edge (Sharpe 3.2/yr)": lambda r: r.gauss(0.002, 0.01),
    }
    means: dict[str, float] = {}
    young: dict[str, float] = {}  # per day while the record is under 90 days (a fresh account)
    grown: dict[str, float] = {}  # per day once it is 90 days or more
    for name, gen in profiles.items():
        rng = random.Random(9)
        n = 300
        by_day = [0.0] * days
        for _ in range(n):
            rets: list[float] = []
            g = 0.0
            for d in range(days):
                rets.append(gen(rng))
                g = ema(g, skill_raw(rets, P).raw, P)
                if passes_entry(rets, P):
                    w = skill_weight(skill_factor(g, P), P.skill_volume_cap_usd, False, P, days=record_days(rets, P))
                    by_day[d] += w / n
        means[name] = sum(by_day) / days
        young[name] = sum(by_day[: P.entry_days]) / P.entry_days
        grown[name] = sum(by_day[P.entry_days :]) / (days - P.entry_days)
        print(f"      {name}: {means[name]:.4f} a day (under 90 days {young[name]:.4f}, after {grown[name]:.4f})")
    strong = means["strong edge (Sharpe 3.2/yr)"]
    check("zero-edge luck takes under a tenth of a strong trader's weight", means["zero edge"] < 0.1 * strong)
    check(
        "a zero-edge account gains nothing by starting fresh",
        young["zero edge"] <= grown["zero edge"],
    )


def agent_bonus() -> None:
    print("5. Agent bonus: +10% on the skill weight only")
    agent, human = skill_weight(0.8, 2e6, True, P, days=90), skill_weight(0.8, 2e6, False, P, days=90)
    check("skill weight x 1.1", abs(agent / human - 1.1) < 1e-12)
    vol = allocate({"agent": 100.0, "human": 100.0}, {}, 1.0, P).pays
    check("no effect on the volume pool", abs(vol["agent"] - vol["human"]) < 1e-9)
    print(f"      s(0.25) = {adjusted_skill(0.25, P)}, v($500k) = {volume_factor(5e5, P)}")


def skill_week() -> None:
    print("7. The skill week (section 7b): $3M and a profit after fees in seven days; never more than the fees paid")
    rng = random.Random(8)
    paid_over_fees, over_pool = 0.0, 0.0
    for _ in range(200):  # one account over 60 days, alone in the skill pool
        days = 60
        fees = [rng.random() * 800 for _ in range(days)]
        profits = [rng.gauss(100, 900) for _ in range(days)]
        paid = 0.0
        for d in range(days):
            lo = max(0, d + 1 - P.week_days)
            f = sum(fees[lo : d + 1])
            score = week_score(profits[lo : d + 1], f / P.builder_fee_rate, f, P).score_usd
            limit = score / P.week_days
            alloc = allocate({"v": 1.0}, {"s": score}, 1.0, P, skill_limits={"s": limit})
            paid += alloc.skill_pays.get("s", 0.0)
            over_pool = max(over_pool, abs(alloc.paid_alpha - A), alloc.skill_pool - P.skill_share * A)
        paid_over_fees = max(paid_over_fees, paid / sum(fees))
    check("a skill reward never exceeds the builder fees paid", paid_over_fees <= 1, f"most {paid_over_fees:.2f}")
    check("the whole pool is paid and the skill part stays within 20%", over_pool < 1e-6)
    low = P.week_min_volume_usd - 1
    check("under $3M there is no score", week_score([100.0] * 7, low, 1350.0, P).score_usd == 0)
    check("one winning day alone gives no score", week_score([0.0] * 6 + [900.0], 3e6, 1350.0, P).score_usd == 0)


def swap_pool() -> None:
    print("6. The swap pool (section 17): first, at most what the swaps earned and 20%; nothing burned")
    on = replace(P, swap_from="2026-01-01")
    rng = random.Random(6)
    worst_paid, worst_cap = 0.0, 0.0
    for _ in range(2000):
        vol = {f"m{i}": rng.random() * 1000 for i in range(rng.randint(1, 30))}
        swaps = {f"s{i}": rng.random() * rng.choice((1, 100, 10_000)) for i in range(rng.randint(1, 10))}
        price = rng.uniform(0.2, 20)
        earned = swap_emission_alpha(swaps, price, on)
        alloc = allocate(vol, {}, price, on, None, swaps, earned)
        worst_paid = max(worst_paid, abs(alloc.paid_alpha - A))
        worst_cap = max(worst_cap, abs(alloc.swap_pool - min(0.2 * A, earned)))
    check("paid = pool on 2,000 random days with swaps", worst_paid < 1e-6, f"worst gap {worst_paid:.2e} alpha")
    check("W = min(20% of A, E)", worst_cap < 1e-6, f"worst gap {worst_cap:.2e} alpha")
    off = allocate({"a": 3.0, "b": 1.0}, {"b": 0.5}, 2.0, P)
    check("no swaps: the pools are today's", allocate({"a": 3.0, "b": 1.0}, {"b": 0.5}, 2.0, on, None, {}, 0.0) == off)
    most = on.swap_most_per_usd
    check("a trade earns at most 0.675% of its size, below its 0.75% fee", most < on.swap_fee_bps / 1e4, f"{most:.4%}")
    worst = 0.0
    for _ in range(2000):
        size, price = rng.uniform(1, 1e6), rng.uniform(0.01, 100)
        t = SwapTrade("x", "pay_in", "f", "s", size, rng.uniform(-0.02, 0.2), rng.uniform(0, 300), True)
        worst = max(worst, swap_emission_alpha(swap_scores([t], on), price, on) * price / size)
    check("trading with oneself loses money on 2,000 random trades", worst < on.swap_fee_bps / 1e4, f"most {worst:.4%}")
    one = allocate({"m": 1.0}, {}, 2.0, on, None, {"x": 90.0, "y": 10.0}, 50.0).swap_pays["x"]
    split = allocate({"m": 1.0}, {}, 2.0, on, None, {"x1": 45.0, "x2": 45.0, "y": 10.0}, 50.0).swap_pays
    check("splitting a filler across UIDs pays the same", abs(split["x1"] + split["x2"] - one) < 1e-9)
    small = swap_emission_alpha({"s": 200_000 * on.swap_reward_rate * 1.25}, 2.0, on)
    big = swap_emission_alpha({"s": 1_000_000 * on.swap_reward_rate * 1.25}, 2.0, on)
    print(
        f"      worked example: $200k of fills earn {small:.1f} alpha (under 20% = {0.2 * A:.1f}); $1M earns {big:.1f}"
    )
    check("worked example: $200k paid in full, $1M capped", small < 0.2 * A < big and abs(small - 562.5) < 1e-6)


def main() -> int:
    for f in (
        pool_conservation,
        volume_pool_sybil,
        entry_rates,
        luck_weight,
        agent_bonus,
        swap_pool,
        skill_week,
    ):
        f()
        print()
    print("All checks passed." if not failures else f"FAILED: {', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

"""The pools, the pay and the weights (specification sections 5, 6 and 17).

Once the swap track is on, the swap pool comes first: `W = min(swap_share_max × A, E)`, where `E` is what the day's
scored swaps earned, shared by swap score. The rest of the day's miner emission `A` (all of it while the track is
off) is split into a volume pool (`volume_share`, shared by the eligible volume weights) and a skill pool
(`skill_share`, shared by skill weight). Nothing is capped and nothing is burned: when nobody has a skill weight the
skill pool joins the volume pool, and only the part nobody has any weight for goes to the fallback hotkey. From
`weekly_skill_from` on (section 7b) each skill reward has a limit, and what the limits leave joins the volume pool.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from .params import Params

U16_MAX = 65535


@dataclass(frozen=True)
class Allocation:
    pool_alpha: float
    price_usd: float
    volume_pool: float
    skill_pool: float
    volume_pays: dict[str, float]  # alpha
    skill_pays: dict[str, float]  # alpha
    burn_alpha: float  # only the part no miner has any weight for
    swap_pool: float = 0.0  # W (section 17)
    swap_pays: dict[str, float] = field(default_factory=dict)  # alpha
    swap_earned: float = 0.0  # E: what the day's scored swaps earned, in alpha (section 17)

    @property
    def pays(self) -> dict[str, float]:
        keys = set(self.volume_pays) | set(self.skill_pays) | set(self.swap_pays)
        return {
            k: self.volume_pays.get(k, 0.0) + self.skill_pays.get(k, 0.0) + self.swap_pays.get(k, 0.0)
            for k in sorted(keys)
        }

    @property
    def paid_alpha(self) -> float:
        return sum(self.pays.values())


def _share(pool: float, weights: Mapping[str, float]) -> dict[str, float]:
    positive = {k: v for k, v in weights.items() if v > 0}
    total = sum(positive.values())
    return {k: pool * v / total for k, v in positive.items()} if total > 0 else {}


def _share_within(pool: float, weights: Mapping[str, float], limits: Mapping[str, float]) -> dict[str, float]:
    """`limits` in full while the pool covers them all; otherwise the pool by weight, nobody above its limit."""
    limits = {k: v for k, v in limits.items() if v > 0 and weights.get(k, 0.0) > 0}
    if sum(limits.values()) <= pool:
        return limits
    return {k: min(v, limits[k]) for k, v in _share(pool, {k: weights[k] for k in limits}).items()}


def allocate(
    volume_weights: Mapping[str, float],
    skill_weights: Mapping[str, float],
    price_usd: float,
    params: Params,
    pool_alpha: float | None = None,
    swap_scores: Mapping[str, float] | None = None,
    swap_emission_alpha: float = 0.0,
    skill_limits: Mapping[str, float] | None = None,
) -> Allocation:
    """`volume_weights`: eligible volume weights by hotkey (`day.score_day`); `skill_weights`: skill weights;
    `swap_scores`: the day's swap scores by hotkey and `swap_emission_alpha` what they earned (`E`, section 17),
    both empty while the swap track is off; `skill_limits`: the most alpha each skill reward may be (section 7b), None
    before `weekly_skill_from`."""
    whole = params.miner_pool_alpha if pool_alpha is None else pool_alpha
    swap_pool, swap_pays, earned = 0.0, {}, 0.0
    if swap_scores and swap_emission_alpha > 0 and any(v > 0 for v in swap_scores.values()):
        earned = swap_emission_alpha
        swap_pays = _share(min(params.swap_share_max * whole, swap_emission_alpha), swap_scores)
        swap_pool = sum(swap_pays.values())
    pool = whole - swap_pool  # the trading pool: split exactly as without the swap track
    if skill_limits is not None:
        skill_pays = _share_within(pool * params.skill_share, skill_weights, skill_limits)
        skill_pool = sum(skill_pays.values())
        volume_pays = _share(pool - skill_pool, volume_weights)
        volume_pool = pool - skill_pool if volume_pays else 0.0
        burn = pool - skill_pool - volume_pool
        return Allocation(
            whole, price_usd, volume_pool, skill_pool, volume_pays, skill_pays, burn, swap_pool, swap_pays, earned
        )
    has_volume = any(v > 0 for v in volume_weights.values())
    has_skill = any(v > 0 for v in skill_weights.values())
    skill_pool = pool * params.skill_share if has_skill else 0.0
    volume_pool = pool - skill_pool
    if not has_volume and has_skill:  # nobody to share the volume pool: the skill pool takes everything
        skill_pool, volume_pool = pool, 0.0
    volume_pays = _share(volume_pool, volume_weights)
    skill_pays = _share(skill_pool, skill_weights)
    burn = pool if not volume_pays and not skill_pays else 0.0
    return Allocation(
        whole, price_usd, volume_pool, skill_pool, volume_pays, skill_pays, burn, swap_pool, swap_pays, earned
    )


def weights(allocation: Allocation, fallback_hotkey: str) -> dict[str, float]:
    """Weight fractions summing to one: miners by pay, and the part no miner has any weight for to the fallback
    hotkey (the burn hotkey, or the owner hotkey when no burn hotkey is configured): everything when no miner has
    any weight; with the swap track on and swap pay but no trading weight, the trading pool (section 17)."""
    pays = {k: v for k, v in allocation.pays.items() if v > 0}
    if allocation.pool_alpha <= 0 or not pays:
        return {fallback_hotkey: 1.0}
    out = {k: v / allocation.pool_alpha for k, v in pays.items()}
    if allocation.burn_alpha > 0:
        out[fallback_hotkey] = out.get(fallback_hotkey, 0.0) + allocation.burn_alpha / allocation.pool_alpha
    return out


def to_u16(fractions: Mapping[str, float]) -> dict[str, int]:
    """Scale fractions to integers summing to exactly 65535 (largest remainder), dropping zero rows."""
    total = sum(v for v in fractions.values() if v > 0)
    if total <= 0:
        return {}
    raw = {k: v / total * U16_MAX for k, v in fractions.items() if v > 0}
    floored = {k: int(v) for k, v in raw.items()}
    short = U16_MAX - sum(floored.values())
    for k in sorted(raw, key=lambda k: raw[k] - floored[k], reverse=True)[:short]:
        floored[k] += 1
    return {k: v for k, v in floored.items() if v > 0}

# Kokoah subnet incentive mechanism: complete specification (v7.3)

Self-contained. Every symbol is defined here. The whole miner emission goes to miners every day: 80% shared by the
builder fees each eligible miner paid that day (§4, §5), and up to 20% for miners with a winning week: from
2026-12-29, at least $3M of volume and a profit after fees in the last seven days, never paid more than the builder
fees they paid, the rest joining the volume pool (§7b). Before that day the 20% is shared by skill weight among miners
who prove a trading record (§7a). Nothing is capped or burned in normal operation. The volume pool pays every miner in proportion to the
builder fees it pays, and every builder fee funds the buyback (§10, §11). Before 2026-12-29 the skill pool is protected against luck
by an entry test (a probabilistic Sharpe ratio of at least 0.95 over the record since joining, from 30 days up to
the last 90, a longer record weighing more), a luck floor and a volume participation factor capped at $1M over 30
days; each account is weighed on its own record.
A miner's agent running in a cloud confidential VM with Kokoah's harness, verified by the validators themselves,
earns 10% more skill weight (§16). Swap miners, who fill Kokoah Swap trades, are paid first from the same pool for
the swaps they fill: never more than those swaps earned, and never more than 20% of the pool (§17). Validator
emissions and outside demand are out of scope.

## 0. Purpose and intention

A Bittensor subnet whose miners are traders. A miner binds one Hyperliquid address to a subnet hotkey and trades
perpetuals through the Kokoah builder code, by hand or with an agent. Validators compute, from Hyperliquid data of
the bound addresses and chain state, each miner's share of the daily miner emission. Kokoah collects the builder fee
on every such trade and spends it buying back and burning the subnet's token (alpha). The purpose: trading agents,
and traders, whose records are verified from public data. The intention: activity rewarded in proportion to the
builder fees it pays; a separate reward for proven trading skill that chance rarely captures; more skill weight for verified agents, the subnet's main purpose; and the whole emission paid to miners
every day. Verified agents with long records are to be offered to traders on Kokoah as strategies, and that revenue
goes to the buyback too; that happens outside the mechanism and never changes a score.

## 1. Chain facts used

- Blocks 12 s; tempo 360 blocks = 72 min. Validators set weights every tempo; scores are recomputed once a day.
- Emission `E = 7,200` alpha per day, split `miner_slot = 0.41` (`A = 2,952` alpha a day), `owner_slot = 0.18`,
  `validator_slot = 0.41` (validators and their stakers; outside this mechanism). The chain allows owner ≤ 0.33, miner ≥ 0.33, validator ≤ 0.50. The owner's share is locked into
  conviction only when `owner_cut_auto_lock_enabled` is on (default off). **Policy: on**, so the owner never sells
  into its own buyback.
- Alpha pool: constant product, `price = tao_reserve / alpha_reserve` (TAO per alpha). Alpha emission to
  participants (`alpha_out`, up to 1 per block) does not depend on the subnet's TAO share; the TAO share only sets
  how much TAO (and matching alpha) is injected into the pool.
- Registration: burn plus a minimum collateral in alpha locked on the hotkey (owner-set, `SetMinCollateral`).
- **Fallback hotkey.** Nothing is burned in normal operation: the whole pool goes to miners. Only a day on
  which no miner has any weight at all (no eligible fees, no skill weight and no scored swap) goes to the **burn
  hotkey** (with swaps but no trading weight, only the trading pool goes there, §17), a hotkey
  registered by the operator on a coldkey of its own and bound to no trader, whose alpha the operator's burn
  process destroys with `burn_alpha(hotkey, amount, netuid)`; without a registered burn hotkey that day goes to the
  owner hotkey. The owner hotkey is avoided where possible because the chain records incentive directed to owner
  hotkeys as `MinerBurned` and scales the subnet's TAO emission share by that fraction next tempo.
- **Buyback.** `add_stake_burn(hotkey, netuid, amount, limit)` buys alpha with TAO and burns it in one
  transaction, emitting `TokensBurned`; every buyback is one verifiable on-chain event.

## 2. Notation

| Symbol | Meaning | Default |
|---|---|---|
| `i`, `d` | a miner (one bound Hyperliquid address with its sub-accounts, and its hotkey); a scoring day (00:00 UTC) | |
| `f` | a fill of miner `i` carrying the Kokoah builder code; `n_f` notional (USD), `t_f` 1 if taker (`crossed`), `b_f = n_f × fee` the builder fee (`builderFee`), `fee_f` the fill's total fee field (Hyperliquid's fee plus `b_f`; negative Hyperliquid part means a rebate) | |
| `fee` | builder fee rate per fill (credit is the fee each fill paid) | 0.00045 (0.045%) |
| `c_m` | maker fee credit (taker is 1.0); kept as a parameter, set to 1 since the builder fee is charged on maker fills too | 1.0 |
| `α` | daily smoothing weight of today's value, for credit (before 2026-11-30, §4), fees and skill | 0.3 |
| `E_d`, `flows_d` | end-of-day account value of the bound address: its whole value as the exchange records it, spot included, unrealized included (§9a); net money moved in that day | |
| `p_d` | conversion rate for day `d`: the mean pool rate (TAO per alpha) at 20 blocks anchored to the scored day (the day's start block snapped to a tempo boundary, then one block per 1/20 of the day; identical for every validator) times the day's mean TAO/USD, the mean close of the exchange's hourly TAO-perpetual candles | |
| `g'_i` | skill score in [0, 1] (§7) | |
| `s_i`, `v_i`, `w_i` | skill above the luck floor, volume participation, skill weight (§7a) | |
| `A_d`, `V_d`, `S_d` | the day's miner emission, volume pool, skill pool (§5) | 2,952; 80%; 20% |
| `W_d`, `E_d` | the day's swap pool, and what a day's scored swaps earned, in alpha; a day's swaps are paid from the next day's pool (§17) | `W_d` ≤ 20% of `A_d` |

## 3. What counts, and what never counts

Only the bound address's Hyperliquid data is used: fills with the Kokoah builder code (credit), the address's daily
account value and flows (skill); the hotkey's stake is recorded for information only (§8). Fills without the
builder code count for nothing. **Spot fills count from the UTC day 2026-11-27, for the volume pool only.** The app's
builder code also rides on spot orders, where the exchange charges it on sells. From that day a spot fill (pairs like
`PURR/USDC` or index names like `@107`, tokenized stocks among them) earns credit (§4) and counts toward the
qualifying trades (§9a), under the same rules as a perpetual fill, its price clipped against the pair's own minute
candles; before it, spot fills are recorded but never counted. The skill pool's volume (§7a, §7b) and
the activity gates (§9) count perpetual fills only (a spot fill's builder fee counts in the week's fees, §7b), and a spot token's price never counts as a trading
return (§7), so a spot pair whose minute candles cannot be read leaves its fills uncounted but never the day's return
unknown. From the same day a spot send between users (`spotTransfer`) links the two like any other transfer (below).
Every validator applies each day's own rule, whenever it updated. No other platform is ever read.

Data plane. Two public sources, for every bound address and day:

- **The address's own fill history** (`userFillsByTime`, paged), the primary source. Every fill carries its exact
  time, price, size, side, taker flag, its total fee (the exchange's fee plus the builder fee), the builder fee
  (`builderFee`), the trade id (`tid`, the same on both sides of a trade) and the client order id (`cloid`). It
  does not name the builder.
- **The per-builder daily file** (`builder_fills/{builder}/{YYYYMMDD}.csv.lz4`: time to the second, user, coin,
  side, px, sz, crossed, special trade type, tif, trigger flag, **counterparty**, closed PnL, TWAP id, builder fee),
  which names the builder but may not cover the whole day, so the history is the primary source. It is fetched by
  every validator, its hash is recorded and committed on chain by the owner, and it confirms fills and names their
  counterparties where it has them.

The two are merged per address on (coin, side, price, size, second), identical rows one to one. A fill in both is
taken from the history with the file's counterparty and builder fee. From the UTC day 2026-11-27, where the history
holds more fills of one such key than the file names (a twin placed without the builder, or with another builder),
which of them carried Kokoah's builder cannot be told by the key: the file's rows are kept as they are and the
history's of that key are dropped, so the fill counts once; and a spot pair the file writes otherwise than the history
(`@107` or `PURR/USDC`, a name the other source never uses) is matched without its coin, under the same rule. A fill only in the file is kept as it is (it
lies beyond the history's reach of 10,000 fills; its total fee then comes from the address's fee rates, `userFees`,
times notional). A fill only in the history is a candidate when it paid a builder fee of at most the configured
rate, and counts only once its **order is confirmed**: the address's own transactions on the exchange's explorer
(`userDetails`) list every order it signed with its builder field and client order id, and a candidate counts when
its client order id belongs to an order the address placed with Kokoah's builder (and was not modified afterwards,
a modify carries no builder field), or, for a taker fill, when the transaction that placed and filled it
(`txDetails` of the fill's hash) is such an order; such one-by-one lookups are made for at most 100 taker fills per
address a day (in the order of their transaction hashes). Builder approvals are not used: the order's own builder field
decides, and it cannot be changed after the fact. Counterparties of history fills come from trade ids: the
validator reads the day's fills of every bound address and of up to 25 linked accounts per address (its
sub-accounts first, then its transfer partners by the amount moved, largest first), and a fill whose trade id
appears among another known address's fills traded with that address. A failed read of the history, of the
explorer or of a linked account fails the day's scoring until the file deadline (12 hours after the day ends;
retried within the hour); after the deadline the day is scored, and only the fills that needed the failed read go
uncounted for that address (the failure is recorded): when its sub-accounts or transfer partners cannot be read,
every fill whose counterparty is not a bound address; when a linked account's fills cannot be read, the history
fills whose counterparty stays unnamed.

**Recorded orders (from the UTC day 2026-12-03, spec 7.2).** The builder file has come late (more than a day) or not at
all on some days, and holds only part of a day even when it comes, so from this day it is no longer read for scoring:
every day is scored from the bound addresses' own histories, one hour after the day ends (`score_after_hours`), with
every history fill that paid a builder fee of at most the configured rate a candidate. Each validator **records** every
bound address's own order transactions all day (`userDetails` on the explorer, which lists an address's latest 300:
`order`, `modify` and `batchModify`), reading an address again before it can have made 60 new ones at the pace of its
last reads (every 1 to 5 minutes), and from its first published binding on, so a new miner is recorded before its first
scored day. A candidate counts only when its order traces back to one the address signed with Kokoah's builder:

- **a taker fill**: the transaction that placed and filled it (the fill's hash) is such an order. A hash the
  recording does not hold is looked up (`txDetails`), at most 100 a day per address, in hash order;
- **a fill with a client order id**: every recorded way an order got that id up to the fill is Kokoah's: placed
  with the builder, or given by an edit (`modify`) of an order that is itself traced back the same way (an edit names
  no builder; it names the order it changes by client order id, or by order id, whose own client order id or
  placement the exchange's `orderStatus` gives). An id also used by an order without the builder proves nothing;
- **a fill without one**: its order (`orderStatus` of the fill's order id) was placed by the recorded order
  transaction of that millisecond with the same coin, side, price and size, with the builder.

A client order id that fails this (an id also used by another order) gets a second chance from the fill's own
order: the transaction of its millisecond (`orderStatus`) must be a Kokoah placement of it, or an edit traced back the
same way (a triggered order's time is its trigger's, so no triggered order is matched that way).
`orderStatus` is read for at most 200 orders a day per address, in order-id order. Where the recording has a gap (a
full list whose oldest transaction is newer than the newest one read before, as after a validator was down while an
address traded fast; the time before an address's first read; transactions forgotten after 45 days; and the rest of
a UTC day once an address placed or changed more than 30,000 orders in it, whose open orders are read when the day
is over), an order
could have been placed unseen: the address's open orders (`frontendOpenOrders`) are read at once, and from the gap on
the client order ids of all of them prove nothing alone, nor does any id for a fill between the gap and that read
(stamped when its answer came); forgotten transactions leave the ids that orders other than Kokoah placements gave in
the same state. Such fills count only by their own taker transaction or by their own order. Past the deadline a
failed read leaves unproven only the fills that needed it. TWAP fills (their orders are the exchange's slices, never the address's own
transactions) are not proven and do not count; no miner has used one. Each validator records on its own, so a
validator that was down while an address traded fast may count less of it than the others. The file is still fetched after
06:00 UTC (for the day and the two before it): its hash is recorded, and every fill it lists for a bound address
that the day did not count is recorded as an error for the operator to look into; the scored day stands.

**Earnings check.** The exchange reports what the builder has earned (`referral`: `builderRewards`). The validator
records it at every scoring run, and the health check raises an alarm when the builder fees of all counted fills
of bound addresses, over all scored days, exceed it: every credited fee must have reached the builder. (Kokoah's
other traders pay fees too, so earnings exceed the credited fees in normal operation.)

Removed before anything is computed:

1. fills whose counterparty is the same address or another address of the same cluster (bound addresses whose
   hotkeys share a coldkey, sub-accounts of the master: links only the owner can create), or of a cluster linked to
   the trader's by a transfer between the two (anyone can send a transfer, so it links only the two sides that made
   it, for their trades with each other, and never joins a third through them);
2. fills priced more than 0.5% from the mark (the close of the exchange's minute candle for the coin): valued at the
   mark (their notional counts at the mark price; their builder fee, the credit, is the fee they paid); and for skill, the money an off-market fill moves into the account (buying below the mark or
   selling above it) is removed from the day's return like a deposit, over all of the address's perpetual fills,
   builder code or not, so two accounts cannot manufacture a steady profit by trading each other at off-market prices.
   A failed read of a coin's minute candles fails the day's scoring until the file deadline; after it, the coin's
   builder fills go uncounted and the day's return of every address that traded the coin is unknown. The exchange
   keeps only its latest 5000 minute candles (about three and a half days): a day scored later, whose candles no
   longer reach back to its start, is settled at once the same way, never clipped in part. In a coin in which an
   address made more than 25% of the day's traded notional (the same minute candles' volume at their close), the
   marks are its own prices and its counterparty's, so they tell nothing about what it made there. The day stays
   known (a day left out would hide a loss): its loss counts in full, its profit counts as nothing (removed like
   money moved in), and its builder fills still count. The same for a day the exchange may have cut: it keeps an
   address's latest 10,000 fills, so when the day's fills and those since it ended reach that many in what a
   validator read, part of the day's own history (and with it what these checks look at) may be gone. Validators
   score a day within the hour after its builder file comes out, so they read alike; one that reads much later sees
   more fills since and may find such a day cut where an earlier one did not, and never counts a profit it could not
   check; nor does one that could not read the fills since the day ended;
3. **bound counterparties:** fills whose counterparty is another bound address (the builder file names the
   counterparty of every fill) are removed from credit: the subnet does not pay for volume between its own miners.
   They report no one: any miner can take another's resting orders, so who traded with whom says nothing about who
   meant to (their share of the address's notional is recorded);
4. **mirror rule (positions):** for every pair of bound addresses one owner tied together (hotkeys on one coldkey, a
   master and its sub-accounts: the links only the owner can create, §14a) and active in the same coin, the net
   position at each day's end over the last 30 days. The size is what the exchange records just before the first
   fill since the day ended (else the size the validator reads), valued at the close of the coin's last hourly
   candle of the day (the one opening at 23:00, never the next day's first), so it is the same whenever a validator
   reads it; main perpetuals only. A failed read fails the
   day until the deadline, and an address with 10,000 fills or more since the day ended (the exchange keeps no
   more, so the first may be gone) has no positions that day; correlation below
   −0.8 on at least 10 overlapping days marks the overlapping notional as mirrored. Pairs without such a link are
   not compared, since anyone can hold the opposite of another trader's position. Mirrored notional above 25% of an
   address's position notional is removed from its credit; an address with more than 50% mirrored is reported, and
   for 30 days it and the addresses its owner controls (§14a) take no part in the skill pool. These rules protect
   the leaderboard's integrity.

## 4. Daily fee credit

```
Φ_i,d  = Σ_{f on day d}  b_f × ( t_f + (1 − t_f) × c_m )          with c_m = 1: the builder fee paid, maker or taker
```

The volume weight `Φ̂_i,d`, with `D` = 2026-11-30:

```
Φ̂_i,d  = Φ_i,d + L_i,d                                      from D on: the day's credit in full, on that day only
L_i,d  = (1 − α)^(d − D + 1) × Φ̂_i,D−1   for D ≤ d < D + 14   the credit smoothed before D, fading out
L_i,d  = 0                                 from D + 14 (2026-12-14)
Φ̂_i,d  = (1 − α) × Φ̂_i,d−1 + α × Φ_i,d    before D           70/30 smoothing; Φ̂ = 0 at the binding
```

From `D` on, a day's fees count in full on that day and nothing of them is carried into later days. Before it they
were worth 30% that day, 21% the next, 15% the day after; what was still due of them on `D` is paid over the 14
days from `D`, 30% less each day (all but 0.7% of it), and is gone from 2026-12-14. Each day is scored by its own
rule, so every validator that updated before scoring `D` scores every day the same. `L` is kept in the state as `Φ̂`
from `D` on, and falls by `1 − α` for every day since the state was last advanced, counted from `D − 1` at the
earliest (a day closed by announcement included, §14). Scalpers and market makers earn credit on every fill like everyone else:
the fee is the same on every order, so a dollar of maker fees is worth exactly a dollar of taker fees to the
subnet's revenue, and the credit says so.

## 5. The pools

```
A_d   = 0.41 × 7,200 = 2,952 alpha           the day's miner emission
W_d   = min(0.20 × A_d, E_{d−1})             swap pool, first (§17): the day before's swaps; 0 when none scored
T_d   = A_d − W_d                            trading pool
S_d   = 0.20 × T_d   (590.4 alpha, no swaps) skill pool, when anyone has skill weight; otherwise 0
V_d   = T_d − S_d    (2,361.6 alpha)         volume pool
volume_pay_i = V_d × Φ̂_i / Σ_j Φ̂_j            over eligible miners (§9a)
skill_pay_i  = S_d × w_i / Σ_j w_j             over miners with skill weight (§7a)
swap_pay_i   = W_d × q_i / Σ_j q_j             over swap miners, by swap score q (§17)
pay_i        = volume_pay_i + skill_pay_i + swap_pay_i
```

The swap pool comes first and takes only what the day before's swaps earned (a swap day is paid with the next day,
§17), up to 20% of the day's pool; whatever swap
miners do not earn stays in the trading pool, which is split exactly as below. One UID can earn all three kinds of
pay.

From 2026-12-29 each skill reward has a limit and the skill pool is only what is paid within the limits (§7b): `S_d` is
their sum, at most 0.20 × T_d, and `V_d = T_d − S_d`. With nobody to share the volume pool, what the
limits leave then goes to the fallback hotkey; the second rule below holds only before that day.

Nobody with skill weight: the skill pool joins the volume pool. Nobody with eligible fees but someone with skill
weight: the skill pool takes the whole trading pool. Nobody with any weight: the trading pool goes to the fallback
hotkey (§1), and so does the whole day when no swap scored either.

**A day without trading (from 2026-11-30).** A day on which no eligible miner has any volume weight (nobody traded
and no earlier credit is left) pays the volume pool by the last day from 2026-11-30 on that had trading: each
eligible miner's weight is its credit `Φ` of that day (never the earlier credit `L`), kept in its state. A day with
trading by any eligible miner replaces these weights (a miner that has none that day, or is not scored that day, keeps none); a fresh identity (§9a) never
inherits one. Only when no such day exists either does the day go to the fallback hotkey. The
volume pool is linear in fees paid, so splitting an account or merging accounts changes nothing in it.

## 6. Pay is not capped

Pay is not capped by fees: a miner who paid one dollar of builder fees on a quiet day can take the whole volume
pool. The economics this creates are in §11. `F̂` (smoothed total fees on the builder leg) is computed and recorded
for information; it does not bound pay.

## 7. Skill factor `g'` (windows 60 and 30 days, smoothed)

Daily returns of the bound address, deposits and withdrawals removed, capped at ±10%. Each day is cut into steps
`i` at the exchange's recorded account-value and profit points inside it (the day's edges read on the straight line
between points, as in §3):

```
Δp_i = recorded profit change − offmarket_i        F_i = ΔE_i − Δp_i
B_i  = max(E_{i−1} + max(F_i, 0) if Δp_i ≥ 0, else E_{i−1};  R_min)
TWR_d = Π_i max(0, 1 + Δp_i / B_i) − 1
C_d   = max(E_{d−1} + Σ_i F_i × (part of the day after the step's start if F_i > 0, after its end if F_i < 0);  R_min)
r_d   = max(−1, min(TWR_d, (Σ_i Δp_i − held_d) / C_d))       r̃_d = max(−0.10, min(0.10, r_d))
```

The recorded profit is the perps account's (the `perpWeek` window's profit history), and the value is the account's
whole value (§9a), so every other change in value is money moved, never a return: a spot token's price as much as a
deposit. `offmarket_i` is the money moved in through off-market fills (§3, item 2) during the step, by the fills' times;
`F_i` is the money moved in or out (deposits, withdrawals, account and vault transfers, and those fills); `held_d` is
the profit of a day whose profit counts as nothing (§3). A loss is measured over the money that was there at the
start of its step: money moved in during a losing step counts from the next recorded point, so it never shrinks the
loss, and a step never loses more than everything. Every base and the day's capital are at least the day's
**return floor** `R_min`: $5,000 from 2026-11-24, $10,000 before (the eligibility floor of those days; it stays when the
eligibility floor goes, §9a), so money kept out of the account at the recorded points never makes a small balance
carry the day (an account under it has its returns measured over it). A gain is at most the day's profit over its time-weighted capital
`C_d`, so one made on a few dollars before a deposit is not counted as made on all of it. A day without money moved,
the account at `R_min` or more, has exactly `(E_d − E_{d−1}) / E_{d−1}`. A past day without
recorded points around it (stored before the validator kept them, or before it began) is read whole,
`r_d = max(−1, (E_d − E_{d−1} − F_d) / max(E_{d−1} + max(F_d, 0), R_min))` with `F_d = flows_d + offmarket_d`; one whose
off-market fills' times are not known is read the same way, but never above `(E_d − E_{d−1} − F_d) / E_{d−1}`. A day
never loses more than everything (−100%). The first day measured by the whole value (§9a) is never read whole: the day
before holds the perps account's value, so without its own points it has no return.
A day has a return only when its account value and the previous day's are both known; the windows below count known returns, so a day without one (an account value that could not be read,
or a day the exchange's record did not cover) is skipped and the window reaches one day further back.

Confidence, last 60 days: `PSR` = probabilistic Sharpe ratio of `r̃` (Bailey and López de Prado 2012; skew- and
kurtosis-adjusted) against a benchmark daily Sharpe ratio of 0.03 (about 0.5 annualized); 0.5 if fewer than 10
days; `confidence = clip((PSR − 0.5) / 0.45, 0, 1)`. Quality, last 30 days with weights `0.5^(age / 10 days)`:
`GPR = Σ w max(r̃, 0) / Σ w max(−r̃, 0)`, `quality = clip((GPR − 1) / 1.2, 0, 1)`, halved if two or more days in
the last 60 were below −10%.

```
g_raw,d = confidence × quality
g_i,d   = (1 − α) × g_i,d−1 + α × g_raw,d                 70/30 smoothing; g = 0 at the binding
g'_i,d  = min( 1 , g_i,d / 0.65 )                         0.65 is a strong trader
```

No drawdown anywhere. The scale is set so that a strong trader scores 1.

## 7a. The skill pool before 2026-12-29

```
s_i = max(0, (g'_i − 0.25) / 0.75)                         skill above the luck floor
v_i = min(1, V_i,30d / $1,000,000)                         participation: credited Kokoah perpetual notional, 30 days
L_i = 0.8 + 0.2 × clip01((n_i − 30) / 60)                  the record: 0.8 at 30 days, 1 at 90 days and more
w_i = s_i × v_i × L_i × (1.1 if a verified agent account, §16)   skill weight
```

`V_i,30d` is the credited perpetual notional (eligible trades only, §9a; spot fills never count here, §3) of the last 30 days, today included. A miner takes
part only when all of these hold: eligible today (§9a); the activity gates pass (§9); no mirror penalty (§3); and
the **entry test**: the probabilistic Sharpe ratio of the capped daily returns since the address joined (the last
90 at most) against the benchmark daily Sharpe ratio of 0.03 is at least 0.95, with at least 30 of them known (fewer:
no entry). `n_i` is the number of returns the test read (30 to 90). The address joined on the UTC day, by the
chain's own timestamp of the block, of the later of the block that accepted its binding (§14) and the hotkey's
registration block; only the returns of the days after it count, for the entry test and for the skill score (§7).
The day is published per miner (`joined_day`). Then:

- **Each account on its own record.** Accounts that trade alike, copies of one another included, are each weighed
  on their own: copy trading is never punished.
- **Why the entry test.** It asks for 95% confidence that the edge is statistically real. A record can enter from
  30 days, and the test keeps reading every day since joining until the record is 90 days long, so a strong trader
  is paid within weeks; the record weight `L_i` keeps a short record below a proven one. From 90 days on, the test
  reads the last 90 days.
- **Only days after joining.** The history from before the binding is never read by the test: otherwise an owner
  of many old accounts could bind the one with the luckiest past and be paid at once. A new link (a migration, an
  unlink and a new link, a hotkey swap's re-binding) or a new registration starts a new record; publishing the same
  link again does not. A validator that starts fresh dates an unchanged link from its latest publish (§14).
- **History.** The exchange keeps day-by-day account values for about a month (the `month` window, with the perps
  account's profit from `perpMonth`); further
  back its records are one to seven days apart. The backfill on an address's first scored day therefore covers about
  30 days: it gives the first day its return and the record page its history, not the skill test.

## 7b. The skill pool from 2026-12-29: the last seven days

Only the last seven UTC days are read, the scored day included, and of them only the days after the address joined
(§7a). No older day decides anything: the entry test, the skill score `g'`, the record's length and the activity gates
(§9) are not used. Every validator switches on that day, whenever it updated.

```
V_i     = Σ credited perpetual notional                        (eligible trades only, §9a)
F_i     = Σ credited builder fees                              (spot fills' included)
P_i     = Σ p_i,d        p_i,d: the day's profit after fees of the perps account, as §7 records it
P'_i    = max(0, min(P_i, (P_i − max_d p_i,d) / (1 − 0.5)))    the best day is at most half of what counts
score_i = min(P'_i, F_i)   when V_i ≥ $3,000,000, else 0       USD
lim_i   = score_i / 7 / p                                      alpha, p the day's average alpha price
w_i     = score_i × (1.1 if a verified agent account, §16)
skill_pay_i = lim_i                                            when Σ_j lim_j ≤ 0.20 × T_d
            = min(lim_i, 0.20 × T_d × w_i / Σ_j w_j)           otherwise
```

- **Who takes part.** A miner eligible today (§9a), without a mirror penalty (§3), with a score.
- **Never more than the fees.** A day's fees are inside seven windows and each pays at most a seventh of them, so over
  time an account's skill pay is never more than the builder fees it paid.
- **The profit** is the whole perps account's, trades outside Kokoah and their losses included, deposits and
  withdrawals removed. A day whose profit is held back (§3) counts only when it is a loss.
- **An unknown day is never estimated.** While one of the seven days has no known profit, the miner has no score.
- **Each account on its own.** Accounts that trade alike are each scored on their own: copying is never punished.
- **The rest joins the volume pool**, on the same day.

The figures are published per miner: `volume_window_usd`, `week_profit_usd`, `week_fees_usd`, `week_score_usd`, and
`skill_pool_reason` when the miner has no score. The skill score `g'` stays published for information.

## 8. Stake

Stakes are sampled and recorded for information; they do not affect pay.

## 9. Activity gates (for the skill pool before 2026-12-29, and the leaderboard)

Over the last 30 calendar days, today included: at least 10 completed round trips, at least 7 days with a
builder-code fill (perpetual fills, §3), mean account value at least $100 ($500 before 2026-11-27; over the days whose end-of-day value is the exchange's
recorded one). A miner failing a gate is not in the skill pool that day (the volume pool still pays its fees).

## 9a. Eligibility: the qualifying trades, and the account value

A miner is **eligible** on day `d` once it has made its qualifying trades; otherwise it is paid nothing that day.
**There is no equity floor from the UTC day 2026-11-27:** any balance is eligible for both pools, and the balance is
never checked for eligibility (an unknown average stops no one). Before that day a miner also needed the day's average
account value at least `E_min`: $5,000 from 2026-11-24, $10,000 before (every validator applies each day's own rule,
whenever it updated). The average is still measured and recorded every day, the same way, and the activity gates read
the account's recorded end-of-day values (§9); a day's return is still measured over at least the return floor (§7):

```
Ē_d = (1 / T) × ∫_{start of d}^{end of d} E(t) dt          T = 24 h
```

`E(t)` comes from the exchange's own recorded history of the account (the `portfolio` endpoint, window `week`: the
account's whole value, spot included, recorded about every two hours), never from a single snapshot. In a unified
account the collateral sits in spot and the perps account's value says little, so the whole value is what the
account holds. Spot tokens count at the exchange's own price: its record does not tell them apart, and pay follows the
fees paid, so a value raised with a token earns nothing more, and a token's price never counts as a return (§7). The
days before 2026-11-27 were measured on the perps account's value (window `perpWeek`); every validator measures the
whole value from that day on, whenever it updated, and that day's return starts from the whole value at its start (the
day before was measured on the perps value). A perps account that held nothing all week (its window made up by the
exchange) made no profit. Between recorded
points the value is a straight line; the day's two edges are interpolated from the points around them. The window's
live last point and the made-up point at its far edge are dropped, so every validator that asks while the day is
inside the window reads the same points, and each validator keeps the points it read (`equity_points`). The profit
history starts from zero at each window's first point, so one moment's profit reads differently from one request to the
next: a day's profit points are kept from the one request made when the day was scored (a later attempt at the day
replaces them), never mixed with another's; a day kept before that (or missed) gets them from the next request whose
week reaches past both of its edges, and one further back keeps the points it was scored with. Fewer than 4
recorded points inside the day, or a history that does not reach back to the day's start, make `Ē_d` **unknown**
(recorded as an error, raised by the health check); before 2026-11-27, unknown was ineligible. An account whose history begins during the
day had nothing before its first point: its average counts zero before it, and its day starts from a zero value and a
zero profit (the deposit is money moved in, not a return). The history begins at the all-time window's first point, or
later at the week's first recorded point when the week's far edge shows nothing held (an account funded after an empty
spell that reaches back to the week's start, however old its history). A window whose every point but the live one
shows a zero value and a zero profit is made up by the exchange (it keeps no history for an account that held nothing
and makes up evenly spaced zero points timed by the request), so none of its points is kept. When the live point is
zero too and the window covers the day, the account held nothing all week: `Ē_d = 0` and the day has no change, known
at once. When the live point shows money, the account was just funded and the exchange has not recorded it yet: the
record is waited for until the deadline. A failed read of the history does not make a trader ineligible: the day is
not scored and is retried within the hour. Before 2026-11-27, a drop below the floor cost that day only; there was no
permanent disqualification.

**Qualifying trades.** A new identity must first make `n_q = 3` qualifying trades with at least `N_q = $1,000` of
eligible notional together. A trade is one execution: the eligible fills (§3, after the exclusions and the mark
clip; perpetual, and spot from 2026-11-27) of one coin and side at one millisecond, so an order that crosses several resting orders is one trade. Trades
are walked in time order; the counts carry from day to day; there is no waiting period. The first two trades earn
no credit; the trade that completes both counts, and every later one, earn credit. Trades on a day below the
equity floor (before 2026-11-27) still count toward qualification (they earn nothing that day). Qualification is kept for as long as
the identity lasts.

**An ineligible day.**

```
Φ_i,d = 0 and Σ fee_f = 0 for the smoothing        Φ̂ (from 2026-11-30 L) and F̂ decay by 0.7, nothing is added
miner i is left out of Σ_j score_j                 it takes no share, so it dilutes nobody
pay_i,d = 0                                        the eligible miners share the pool without it
```

Volume, fills, account value and the skill smoothing are recorded as on any day. Credit from before the
ineligible days stays in `Φ̂` (decaying) because it was earned while eligible; credit is never added for
ineligible days, and nothing is paid for them later.

**Identity.** Credit (`Φ̂`, `F̂`) and qualification belong to one identity: one hotkey, one bound address, one
registration. They start from zero when the bound address changes (migration), when the hotkey is swapped on
chain, when the hotkey registers again after leaving, and naturally for a new hotkey. What a fresh identity must
not escape is kept: the pay history and any mirror penalty (which follows the address and the addresses its owner
controls, §3). The days the skill pool reads start again with a new link or a new registration (§7a, §7b).

An ineligible miner takes no part in either pool that day. Every account needs its own registration and its own
qualification.

## 10. Revenue and buyback

```
R_d = Σ_i Σ_f b_f        builder-fee revenue of the day (USD), from bound and other Kokoah traders alike
```

The owner buys back and burns alpha with the collected fees on a cadence of their choosing, each time as one
`add_stake_burn` transaction. The alpha paid is not bounded by the fees collected (§6).

## 11. The volume pool

The volume pool pays each eligible miner in proportion to the builder fees it paid that day (§4), so every fee dollar is worth the
same to every miner, and splitting or merging accounts changes nothing (the pool is linear in fees). Volume between
two bound accounts and self-matches inside a cluster never count (§3); the skill pool needs a profit after
fees and never pays more than the fees paid (§7b). Every builder fee paid funds the buyback (§10).

## 12. Parameters

| Parameter | Value |
|---|---|
| builder fee | 0.045% per fill; credit is the fee each fill paid; spot fills (charged on sells) from 2026-11-27, for the volume pool only |
| maker credit | 1.0 (the builder fee is charged on maker fills) |
| smoothing `α` | 0.3, for total fees and skill, and for credit before 2026-11-30 |
| credit from 2026-11-30 | the day's credit counts on that day only; the credit smoothed before then fades out over 14 days, gone from 2026-12-14; a day without any volume weight pays by the last day that had trading |
| pools | 80% volume (eligible builder fees of the day), up to 20% skill; what the skill pool does not pay joins the volume pool; no caps; nothing burned unless no miner has weight |
| skill score | confidence 60 days (PSR, benchmark Sharpe 0.03, ≥ 10 days), quality 30 days (gain-to-pain, half-life 10 days), blow-ups 60 days; `g'` full at g = 0.65; returns capped ±10% a day |
| skill pool from 2026-12-29 | the last 7 days since joining; ≥ $3M of credited perpetual notional; score = min(profit after fees, builder fees paid); best day at most half of the counted profit; a day pays at most a seventh of the score; verified agents ×1.1 when the pool is full |
| skill pool before 2026-12-29 | luck floor 0.25; volume factor full at $1M of credited Kokoah perpetual notional over 30 days; entry test PSR ≥ 0.95 over the returns since joining, at least 30, the last 90 at most; record weight 0.8 at 30 days rising evenly to 1 at 90; each account on its own record; verified agents ×1.1 |
| activity gates | ≥ 10 round trips, ≥ 7 active days (perpetual fills), mean equity ≥ $100 ($500 before 2026-11-27; 30 days), for the skill pool before 2026-12-29 |
| eligibility | 3 qualifying trades with ≥ $1,000 of eligible notional (spot too from 2026-11-27), the first two uncredited; no equity floor from 2026-11-27 (before: the day's average account value ≥ $5,000, $10,000 before 2026-11-24) |
| return floor | every return over at least $5,000 ($10,000 before 2026-11-24) |
| mirror rules | fills against bound counterparties never count (and report no one); a coin with > 25% of its day volume the address's own: the day's profit not counted, a loss counted; position correlation < −0.8 on ≥ 10 days at the day's end, owner-linked pairs only; exclude > 25%, out of the skill pool > 50% |
| mark clip | 0.5% |
| data plane | the address's own fill history, merged with the builder file on the second; history-only fills count when their order is confirmed as the address's own order with Kokoah's builder (explorer); no file 8 h after the day and no builder fee in the bound addresses' histories: scored at once; otherwise no file 12 h after the day: scored from the histories. From 2026-12-03 (7.2): scored 1 h after the day from the histories alone, each fill proven from the address's order transactions recorded through the day; the file only compared |
| migration | once per 60 days, signed by old address, new address and hotkey; skill smoothing, pay history and penalties carry over, credit and qualification start from zero, the days the skill pool reads start with the new address |
| agents | sealed machines on Google Cloud Confidential Space running an approved harness image; checked daily by each validator (§16) |
| swap pool | first from the day's pool: `W_d = min(20% × A_d, E_{d−1})`, the day before's swaps, shared by swap score; nothing of it burned; the first swap pool is the day after the swap track's start day (§17) |
| swap scores | size × 0.225% × speed (up to 1.5, falling to 1 over 120 s); 0 for a fill more than 2% worse than the pool after the fee, a fee under 0.75%, or a coin validators do not price; 2 USD of emission per scored USD, at the swap day's highest sampled alpha price (at most 0.675% of a trade's size, below its 0.75% fee) |
| swap window | the UTC day of the trade's outside lock (the one that pays the fee); every leg completed within 2 h after the day; scored and paid with the next day, at its hour (25 h after the swap day); nothing waited for |
| swap trades | Kokoah Swap's daily list plus miners' signed additions of their own fills (at most 5 a day per hotkey, 20 trades each), every entry checked on chain; in a day each trade and each of its two locks counted once, an outside lock and its fee on its own day only |
| buyback | the collected fees, on the owner's cadence, by `add_stake_burn` |
| owner share | `owner_cut_auto_lock_enabled` on |
| emission split | miner 41%, owner 18% (locked), validators 41% (the chain's default) |

## 13. Worked examples

**Two traders, one with a winning week (§7b).** Alpha at $1.50. Both traded $3M in seven days and paid $1,350 of
builder fees, the same each day. A made $5,000 over several days, B lost $1,000. A's score is $1,350: $192.86 a day, 128.6
alpha. The volume pool is the other 2,823.4 alpha, 1,411.7 each. A is paid 1,540.3 alpha, B 1,411.7; nothing is burned.

**Two traders, one with a proven record (before 2026-12-29).** Equal builder fees today. A has 90 days of strong returns and
passes the entry test with `s × v` = 0.8 (`r` = 1); B has none. Volume pool: 1,180.8 alpha each. Skill pool: all 590.4 alpha
to A. A is paid 1,771.2 alpha, B 1,180.8; nothing is burned.

**An agent beside a human (before 2026-12-29).** Two traders pass the entry test with the same `s × v`; one trades through a verified
sealed-machine agent. Skill weights 1.1 and 1.0: the agent takes 52.4% of the skill pool, the human 47.6%; the
volume pool is split by fees alone.

**Swap miners beside traders (§17).** Alpha at $2. Swap miners fill $200,000 of Kokoah Swap trades in a day, at an
average speed factor of 1.25: they score $562.50 and earn `E_d` = $1,125 of emission, 562.5 alpha, under the 20% ceiling
(590.4 alpha). They are paid 562.5 alpha by their scores with the next day (at the same price and pool); that day's
trading pool is 2,389.5 alpha, 80% volume and 20% skill as usual. On a day with $1,000,000 of fills they would earn
2,812.5 alpha: the swap pool stops at 590.4, and the trading pool keeps 2,361.6. On a day without swaps the trading pool
is the whole 2,952.

## 14. Account switching and migration

A miner's credit, skill and pay history belong to the binding. Migration to a new address is allowed
once per 60 days by a message signed by the old address, the new address and the hotkey; skill, pay history and
penalties carry over, while credit and qualification start from zero (§9a) and the days the skill pool reads start with
the new address (§7a). A fresh binding starts from zero. Clusters (§3) cover linked addresses. The chain keeps
only a hotkey's latest commitment, so a validator enforces the 60-day limit from the bindings it has accepted; a
validator that starts fresh accepts the current commitment on its signatures alone and converges with the others
after 60 days. For the same reason it dates the skill record of a link published again unchanged from that latest
publish, while the others keep the block they first accepted. Who holds an address after a hotkey leaves depends
only on the chain: a departed hotkey's commitment, which the chain keeps, holds no address, and a binding published
before the hotkey's current registration block never counts again.

### 14a. Leaving, returning, switching

- **Deregistered or pruned, same hotkey comes back.** Records are kept by hotkey and pause while the hotkey is
  off the subnet (nothing can be paid to it); they resume when it is registered again, as a fresh identity for
  credit and qualification (§9a): the new registration must qualify again, and the days the skill pool reads start at
  the new registration block (§7a). Its binding from the earlier registration no longer counts: it publishes its
  binding again, which is accepted if the address is still free.
- **Deregistered, a new hotkey binds the same address.** A hotkey that left the subnet releases its address; the
  new hotkey starts with no credit tail, no qualification and no smoothed skill (`g = 0`). Credit of a day not yet scored
  when the old hotkey leaves is lost to the trader, and so is what is left of its credit from before 2026-11-30 (gone
  by 2026-12-14); from 2026-11-30 a day's credit is paid when that day is scored. The activity gates read the address's own record; the entry
  test reads the days after the new binding (§7a). Penalties stay with the address.
- **Unlinking.** The linked address ends its link with one signature, without the hotkey:
  `kokoah-unlink-1 netuid=<netuid> hotkey=<ss58> address=<0x lowercase> time=<unix ms>` (EIP-191), sent to the
  subnet's service, which accepts it only within 10 minutes of its time and only for a link a binding on chain has
  named (the service remembers every link the subnet's bindings name), and publishes it (`GET /unlinks`). Every
  validator checks each signature, keeps every unlink it has seen and applies it from the first UTC day after its
  time: the link ends (credit and qualification end with the identity, as when leaving), the address is free for
  another hotkey and the hotkey for another address, and this hotkey and this address are never accepted together
  again (the old link signature cannot be republished). Penalties stay with the address.
- **A mirror report follows the address**, and the addresses its owner controls (hotkeys on the same coldkey, its
  sub-accounts), not the hotkey; a transfer someone else sends never carries it: binding a penalized address to a new
  hotkey keeps the penalty.
- **Hotkey swap on chain** (same UID, coldkey and registration block as on the previous scored day, new hotkey):
  the pay history, skill and penalties follow the new hotkey, the credit and qualification do not (the swap is
  recorded in `hotkey_swaps` and applied when the day is scored, so a re-score applies it again); the binding must
  be published again because the signed line names the hotkey, and the days the skill pool reads start at that binding. A UID registered again, even by the same coldkey,
  is a new registration, not a swap.
- **Trading before joining.** Fills of a day scored before the binding was accepted are recorded as unbound and
  never pay. The bindings are read when a day is scored and the day's file is scored as a whole, so a binding
  accepted before a day is scored covers that whole day, including its earlier fills (they also count toward
  qualification). The account's history from before joining does not count for skill: on the first day an address
  is scored, the exchange's portfolio history (the month windows, each day by its own rule: §9a) backfills daily
  account values; a day without a perps profit point (or after one) has no known money moved and no return. They give that day its
  return and the record page its history, but the skill pool and the skill score read only the days after the
  binding was accepted (§7a).

### 14b. Robustness rules

- A failed read of the account's recorded history (§9a), the fill history, the explorer, a linked account, the minute
  candles, the unlinks or a join block's time (§7a) fails the day's scoring, which is retried within the hour, until the deadline: the file
  deadline, and never sooner than `retry_grace_hours` (3) after this validator's first attempt at the day. The days of
  a backlog (days already over when the day before them was first attempted, as after an outage) share the first one's
  window, so a validator back from an outage retries for 3 hours in all, and a validator that was away from a day it
  had started (for more than twice its retry pace) starts that day's window again once on its return; after that a
  failed read is final for that day on that validator. Past the deadline the day is scored and only what depends on
  the failed read is lost: without the recorded history the day is measured from points an earlier read stored if they
  reach past the day's end, otherwise the account's average is unknown (before 2026-11-27 it was then not eligible
  that day; from then the balance is never checked); without the
  fill history its return is unknown; fills that needed a failed read go uncounted (§3); without a join block's time
  the join day is estimated at 12 seconds a block back from the current block, which is never earlier than the
  block's real time. The minute candles of a coin
  the exchange does not list are settled at once the same way, so no trader can hold everyone's day with it, and so
  are those of a day older than the exchange keeps (§3). The other
  reads (flows, positions, fee rates, stake) fall back. The account's state is waited for until the deadline too; past
  it, the day is read from the exchange's recorded points alone and only a loss counts. Every failure is recorded.
- A re-score of a day starts from the state as it was before that day (state history), never from the already
  advanced state.
- The builder file is fetched again after 06:00 UTC and its hash compared with the one scored; a change is
  recorded and flagged, the scored file stands.
- **Late or missing files.** The exchange writes a day's file usually two to three hours after the day ends, at times
  six or seven, and none when the part of the day it covers had no fills. The validator scores the days after its
  latest scored day in order. A missing file is waited for until 8 hours after the day ends (`file_quiet_hours`). Then
  the validator reads every bound address's own history from the day's start until now: if each is read in full (fewer
  than 10,000 fills, no millisecond left unread) and none shows a fill of the day that paid any builder fee (the
  history does not name the builder), a file could hold no paid fill of a bound address, and the day is scored from
  the histories (recorded as a note). A fill that paid no builder fee at all (a zero-fee promotion) appears in the
  file alone, which the exchange has written by then on every day seen so far. Otherwise it waits for the file until
  12 hours after the day ends (`file_deadline_hours`), and then scores the day from the bound addresses' histories
  alone (recorded as an error, so the health check shows it). A file published later is fetched by the re-check and
  its hash recorded; the scored day stands. `kokoah-subnet validator skip-day` remains for a day to be closed by
  announcement as a day with no fills (an outage of the exchange's history itself). From 2026-12-03 (spec 7.2) none of this applies:
  every day is scored one hour after it ends from the histories and the recorded orders (§3).
- **Day zero** is a parameter of the mechanism (`Params.day_zero`), so every validator counts penalty windows from
  the same date.

## 15. Verification

The specification's numerical claims are reproduced by `uv run kokoah-subnet verify`
(`src/kokoah_subnet/mechanism/verify.py`, part of every install) and by the test suite; `scripts/check.sh`, which CI
runs, runs both.

## 16. Sealed-machine agents

A miner can trade by agent: code that places the account's orders with no person able to trade the account.
Agents run on the miner's own Google Cloud project, in a **Confidential Space** machine (Intel TDX or AMD SEV-SNP)
started from Kokoah's published harness image. The harness (`src/kokoah_subnet/agent/`, `deploy/agent/`):

- **Creates the account's key inside the machine** and never exports it. Nobody else can sign for the account, so
  no person can trade it by hand: every action on it comes from the machine. The key lives in memory; before the
  account is used, the machine stores a copy encrypted with a secret only the miner holds (given at start) with
  the owner's service, which accepts it only with the machine's attestation. The service's address is an image
  setting (https, certificate checked), never a start setting, so whoever starts a machine cannot put a relay in
  its place and read what it stores or gets back. **Restore:** a new sealed machine
  started with the same secret gets the copy back after proving with a fresh attestation (an answer to the
  service's challenge) that it is a genuine sealed machine of an approved image; the key stays out of human hands
  and the account stays an agent account. The machine resumes the account only for the master address
  and hotkey the copy was filed for (the service returns them with the copy), so a secret alone cannot restart the
  account with its withdrawals going elsewhere. The key store accepts only tokens that carry exactly the store or
  restore digest; the machine's public `/attestation` always signs two nonces, so no answer to anyone's challenge can
  stand in for one. **Release:** the miner can take the copy themselves with a request
  signed by the machine's master address (`agent release`); the service records it publicly (`GET /key-store/released`),
  and from then on the account never earns the agent bonus again, whatever its machine says. The operator cannot
  read the copy (it lacks the secret); the miner cannot get it without a public release. **The secret** is 32 bytes
  made by `kokoah-subnet agent secret`: random, or from a password the tool accepts only when strong (at least 16
  characters, an estimated 10^18 guesses or more, the miner's own hotkey and address counting against it),
  stretched with scrypt (N = 2^17, r = 8, p = 1) and salted with the master address; the machine refuses a secret
  that is clearly not random. The service adds its own AES-256-GCM layer over every stored copy with a key kept
  out of its backups, so a stolen database or backup opens nothing by itself. The service
  (`https://api.kokoah.com/miners`) takes submissions and stored copies only from hotkeys registered on the subnet;
  restores and releases never depend on the registration. **A copy is filed only with the miner's start
  permission:** the hotkey's signature (made on the miner's computer, `agent authorize`) of the subnet, hotkey,
  master address, submission and time, at most 7 days old, used once, at most 50 kept copies per hotkey; the
  machine's attested store nonce covers the permission, so a copy can be filed under a hotkey only by its owner.
- **Runs the miner's agent code in a sandbox**: a separate user, its own view of the filesystem in which the
  launcher's folder (the attestation socket and the launcher's token) is empty, no new privileges, no core dumps,
  memory and process limits, and a seccomp filter that refuses every network socket except Unix sockets, and the
  calls an agent never needs that widen what it reaches of the kernel: other processes' memory, io_uring, new
  namespaces, mounts, kernel keyrings, BPF, performance counters, userfaultfd, modules and kexec. The sandbox itself
  starts isolated (`python -I`, a fixed environment), and the agent's environment, which puts its bundle on Python's
  import path, is set only as the agent's program starts: nothing in the bundle runs before the sandbox is in place.
  The agent's only way out is the harness's Unix socket, and it cannot ask the machine for an attestation token; the
  harness starts it only after a probe, run exactly as the agent, sees nothing there.
- **Offers the agent a narrow interface**: orders (limit and trigger), modifies of resting orders, cancels,
  leverage, isolated margin and a scheduled cancel; read-only exchange data, account queries answered for this
  account only. Kokoah's builder code is attached to every order, and a modified order keeps it (a modify names no
  builder); every order and modify carries Kokoah's agent marker in its order id (`0x6b6f0603…`). An order that
  executes now (a limit order, or a trigger order already past its trigger price) is refused when priced more than 5%
  from the mid; a trigger order that has not fired yet rests at any trigger price, and its limit price must be within
  5% of its trigger price; a modify is checked the same way. Not offered: TWAP, trailing stop orders, withdrawals,
  transfers, approvals.
- **Withdraws only to the miner's own address**, and only on a request signed by it.

**Submission.** The miner packages the code reproducibly (`kokoah-subnet agent package`, an `entry.py` and any
packages it imports inside), encrypted by default with a key only the miner holds, and submits it to the owner's
service signed by a registered hotkey with the time (`agent submit`; within 5 minutes; one submission per hotkey per
12 hours, and at most 6 uploads an hour, refused ones included). The machine fetches exactly
that submission, checks its id, decrypts it inside, and computes the **code fingerprint** (sha256 of the zip).

**Binding.** The machine signs the subnet binding line with the account's key; the miner publishes it with an
agent field (`A1`: the code fingerprint and the machine's address) as the hotkey's commitment (`agent bind`).

**Verification, by every validator, every scored day** (`src/kokoah_subnet/validator/agents.py`):

```
challenge  = 32 random bytes, as 64 hex characters (the machine accepts exactly that)
answer     = GET <machine>/attestation?challenge=<64 hex>  {token, address, netuid, hotkey, code_sha256}
binding    = sha256("kokoah-agent-1 netuid=<n> hotkey=<ss58> address=<0x..> code=<sha256>")
agent_i    = answer names this subnet, hotkey, account and the committed fingerprint
             ∧ Google's signature on the token verifies, iss/aud/exp, Confidential Space, production
               (dbgstat disabled-since-boot, STABLE), confidential hardware, secure boot
             ∧ the token's image digest is an approved harness image (src/kokoah_subnet/agent/images.py)
             ∧ the token's nonces include the challenge and the binding digest
             ∧ the account has no other trading key approved on the exchange (extraAgents empty)
             ∧ the account is not on the owner's released list (read every day; unreadable: no agent that day)
```

Only a day on which all of these hold gives the agent bonus (§7a). The validator relies on neither the operator
nor the miner for the machine itself: the token is Google's, the image digest is public, and the challenge is its
own. Only machines attested by Google are accepted.

## 17. The swap track

Kokoah Swap lets people and agents swap coins they hold on Ethereum, Base, Arbitrum, BNB Chain and Tron (USDC, USDT,
DAI, ETH, BNB; USDT on Tron) for TAO, any subnet's alpha or Gamma, and back. Every trade settles with two hash locks
under one hash: `HashEscrow` on the outside chain (`TronEscrow` on Tron, with the same events) and `HashPayIn` on
Bittensor's EVM; no key can move a customer's funds. Swap miners fill the trades: they win a sealed quote auction at
Kokoah Swap's gateway and fill with their own funds. A fee of 0.75% of every trade goes to Kokoah's treasury. The swap
track counts trades from its start day (`swap_from`, set by the release that switches it on), and each day's swaps are
paid with the next day; until the first swaps are paid, every pool and weight is exactly as without it.

**Who is a swap miner.** An EVM address whose mapped account (`blake2_256("evm:" ‖ address)`, the chain's own mirror of
the address) is the coldkey of a UID on the subnet. The subnet is read as it stands at the swap day's last block (found
on the validator's own node by the blocks' timestamps), so every validator finds the same seats whenever it scores. A
fill pays that coldkey's UID registered at or before the block of the trade's Bittensor lock (the earliest such
registration, then the lowest UID): a seat registered after the fill, a deregistered seat, or a seat reused by another
coldkey is never paid for it. Across midnight both rules hold: a pay-in's filler may lock after the day ends, but a seat
taken after the day's last block is not paid; a cash-out's seat must predate the customer's Bittensor lock, which may
fall on the day before. After a coldkey swap, the fills that count are those of the new coldkey's mapped address. A
hotkey swapped after the day ends (the same UID, coldkey and registration) keeps the day's swap pay. Swap miners need no
binding.

**The swap pool (§5).**

```
q_t   = size_t × 0.00225 × speed_t                          a settled trade's score (USD)
speed = 1 + 0.5 × max(0, 1 − s / 120)                       s: seconds from the customer's lock to the filler's
E_d   = 2 × Σ_t q_t / p_swap                                what the day's scored swaps earned (alpha)
W_d+1 = min(0.20 × A_d+1, E_d)                              paid with the next day: its swap pool, shared by Σ q per UID
```

`size_t` is the USD value of the coin locked on the outside chain (the customer's coin in a pay-in, the filler's in a
cash-out), at its lock. A trade scores 0 when: it did not pay the full 0.75% fee; what the customer got is more than 2%
worse than the pool after the fee; or its coin is not one validators price. A better price than the pool changes
nothing: the gateway gives each order to the best quote. On Tron a trade also pays its filler a network fee for Tron's
energy, on top of the fee: the customer paid it on purpose, so it is added back when the fill is judged (a pay-in's
money after the fee less it, a sale's payout with it), as the trade recorded it (`network_fee`, in the coin's base
units) and never above the release's most for that kind of trade (`network_fee_max_usd`, in USD); a Tron trade without a
recorded fee scores 0. The size is the coin locked, network fee and all. Purchases and sales score alike. `p_swap` is
the swap day's highest sampled pool rate (20 blocks spread over that day as for `p_d`, §2, chosen from the head when the
next day is scored and recorded in its artifact) times the swap day's highest hourly TAO/USD close: a price that moved
during the day never pays more than the cap. Only the swap day's own samples and candles count; without them its swaps
are paid nothing. A trade therefore earns at most `2 × 1.5 × 0.225% = 0.675%` of its size in alpha at `p_swap`, below
the 0.75% fee it paid; the parameters are refused otherwise. Trading with oneself loses money unless alpha's price rises
by more than about 10% between the swap and the sale of its pay, which comes with the next day; no one can count on
that. Whatever swap miners do not earn stays in the trading pool; nothing of the swap pool is burned.

**Pay-in and cash-out.** In a pay-in the customer's outside lock pays the filler, and the filler's Bittensor lock
delivers TAO, alpha or Gamma to the customer; in a cash-out the customer's Bittensor lock delivers TAO or alpha to the
filler's coldkey, and the filler's outside lock pays the customer. When the addresses fit both roles (one address
on both sides), whoever locked first is the customer; in the same second, the filler's lock is the one that runs
longer (a filler always locks until after the customer's deadline, which the customer checks), and equal deadlines
score nothing. What the customer got is compared with the pool at the customer's lock, after the fee:

```
pay-in    delivered  vs  simSwapTaoForAlpha / simMintGamma / TAO of (size × (1 − 0.0075) / TAO_USD)
          at the last Bittensor block at or before the customer's outside lock
cash-out  coin paid to the customer (USD)  vs  (simSwapAlphaForTao(alpha) or the TAO) × TAO_USD × (1 − 0.0075)
          at the customer's Bittensor lock
```

**The day.** A trade belongs to the UTC day of its outside lock's block, the lock that pays the fee, wherever its
Bittensor lock falls: a trade across midnight counts once, on that day, and an outside lock and the one fee it paid can
never count on two days (in a day each lock counts once). A Bittensor lock paired with outside locks on two days counts
with each, since each of those paid its own fee. It counts when both legs completed (the outside lock claimed, the
Bittensor lock delivered) in blocks stamped within 2 hours after that day ends. A swap day is scored and paid with the
next day, when that day is scored at its usual hour (one hour after it ends, §3): the traders' day keeps its hour and
never waits for the swap side, and by then the list is long published and every leg final. The swap side runs after the
traders' part of that day and can only add recorded errors: nothing on it fails or holds the traders' day, except the
validator's own node failing a read the traders' part also needs (then the day is tried again later). A chain none of
whose endpoints answers three reads in a row is not asked for 30 minutes; an entry that cannot be read is read once
more at the end, every chain asked again, and only then is the day settled, in entry order, from the final answers. The work is bounded: every read has a deadline and a size limit (an answer over
2 MB from every endpoint of a chain is an answer: the entry scores nothing), a miner's additions stop being read after
3 of their entries fail their checks, and entries left after the swap side's hour are recorded as not read. Only final
blocks are read. Every validator that can read every entry in time gets the same result whenever it runs; only reads
that still fail after the retries, or entries left unread, can differ between validators, and each is recorded.

**Finding the trades.** Validators do not scan whole chains.

- **Kokoah Swap's list.** Each UTC day's settled trades (by the outside lock's block), published at a fixed URL (in the
  release): `{"version": 1, "day": "YYYY-MM-DD", "trades": [{"id", "filler", "chain", "lock_tx", "claim_tx",
  "bittensor_lock_tx", "bittensor_deliver_tx"}]}`: the trade's hash, the filler's address, the outside chain, and the
  transactions of the outside lock and its claim and of the Bittensor lock and its delivery, published once within hours
  after the day. A Tron trade adds `network_fee` after the seven fields; a list holds at most 20,000 trades. A list
  not published when the swap day is scored (404) is noted; one that cannot be fetched after three tries is recorded
  as an error; either way the swap day is scored without it.
- **Miners' additions.** A swap miner adds trades the list misses, in the same fields, until a quarter hour before the
  swap day is scored (25 hours after it ends): `kokoah-subnet swap add` signs `kokoah-swap-add-1 day=<day>
  trades=<sha256 of the trades' JSON> hotkey=<ss58> time=<unix ms>` with its hotkey (sent as `0x` and 128 lowercase hex
  digits, the only spelling taken) and sends it to the subnet's service, which serves every addition to validators
  (`GET /swap/additions/<day>`). At most 5 additions a day per hotkey, 20 trades each, the same trades once a day, each
  trade with exactly the list's 7 fields (and `network_fee` on Tron); only days the swap track counts take additions.
  Validators keep only additions the hotkey signed while registered (at the swap day's last block, or under the hotkey
  that seat moved to since by a hotkey swap), by the time the swap day is scored, each signed addition once, and of
  them only the signer's own fills (the filler's mapped account is the hotkey's coldkey).

**The checks**, for every entry wherever it came from (`src/kokoah_subnet/validator/swap.py`): the four transactions
succeeded and are in final blocks (each receipt checked against its block's hash and transactions); they carry the
events of the configured contracts (`Locked` and `Claimed` of `HashEscrow`, `Locked` and `Delivered` of `HashPayIn`);
both locks are under the trade's hash; the claim and the delivery are of those very locks; the entry's filler is the one
paid; the full fee was paid; the coin is scored and priced; on Tron, the trade's network fee is recorded; a pay-in's
customer got the alpha it bought (`HashPayIn` pays an alpha lock in TAO once its subnet is gone, `PaidInTao`: such a
pay-in scores 0). An entry that fails any check, or whose chain answers cannot be decoded (a call the chain refuses is
an answer too), scores 0: a wrong list or a false addition can never pay a fake trade. In a day each trade (its hash,
and each of its two locks) counts once, for the first entry that passes, so one trade and one fee are never paid twice;
an exact repeat of an entry is not read again. An entry whose reads still fail after each endpoint's retries scores 0
and the gap is recorded: the swap side never holds the day.

**Prices.** TAO/USD at a Bittensor block is the chain's own accepted price (`TaoUsdPrice`), fed within 300 blocks;
otherwise the trade is not scored. A coin with a price feed is priced by the feed's round in force at its lock, no
older than an hour (or the feed's own limit in the settings), read from the feed's recorded rounds at the latest
block, in the feed's current phase or an earlier one. A stablecoin without a feed counts as
1 USD. If such a coin lost its peg, a trade in it would be counted above its worth: the margin between 0.675% and
the 0.75% fee absorbs a depeg of up to about 10%; a coin that loses more is removed from the scored coins by a
release.

**Reads.** Free public endpoints only: each chain's own endpoint and community fallbacks, paced and retried. A trade
takes a few receipt and block reads on each chain; no past-block state is read on the outside chains. Each endpoint's
chain id is checked before it is used (an endpoint of another chain is skipped), a malformed answer is asked of the next
endpoint, and "no such transaction" is taken only when every endpoint of the chain says so. Tron is read the same way,
over its JSON-RPC: its final block is the solidified one (`finalized`), and its addresses and transaction ids are
written as `0x` hex (an address is the 20 bytes of its `T…` form). The past blocks read are Bittensor's (the pool and
TAO/USD at the customer's lock), from a public archive endpoint.

**Settings, agreed by all validators (in the release):** for each chain its id and endpoints, the `HashEscrow` address
and deployment block, the scored coins (address, symbol, decimals) and their price feeds, and on a chain whose trades
pay a network fee (Tron) the most added back per kind of trade (`network_fee_max_usd`); Bittensor's endpoints and the
`HashPayIn` address; the list's URL and the additions' URL (`src/kokoah_subnet/validator/swap_deployments.json`).

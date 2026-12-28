# Miner guide

Mining on the Kokoah subnet means trading. A miner is a Hyperliquid trader whose account is linked to a registered
Bittensor hotkey and who trades through [Kokoah](https://kokoah.com). There is no miner software to run:
validators read your trades and your account from public data and pay you from the subnet's emission.

This guide covers everything from registration to getting paid. The rules behind each step are in the
[whitepaper](whitepaper.md) and, with every formula, in the [specification](design/02-mechanism-spec.md).

**Network.** The subnet runs on Bittensor's main network as **netuid 39** (`--network finney --netuid 39`), and the
examples below use it.

## Contents

1. [What you need](#1-what-you-need)
2. [Install the tools](#2-install-the-tools)
3. [Register a hotkey](#3-register-a-hotkey)
4. [Link your Hyperliquid account](#4-link-your-hyperliquid-account)
5. [Trade](#5-trade)
6. [Qualify and stay eligible](#6-qualify-and-stay-eligible)
7. [How you are paid](#7-how-you-are-paid)
8. [Check your status](#8-check-your-status)
9. [Changing address, hotkey or registration](#9-changing-address-hotkey-or-registration)
10. [Trading with an agent](#10-trading-with-an-agent)
11. [Keeping your keys safe](#11-keeping-your-keys-safe)
12. [Troubleshooting](#12-troubleshooting)
13. [Swap mining](#13-swap-mining)

## 1. What you need

- **A Bittensor wallet**: a coldkey (holds your funds; keep it offline) and a hotkey (your miner identity).
- **TAO for registration.** Registering a hotkey on the subnet burns a registration fee set by the chain; `btcli`
  shows the current amount before you confirm.
- **A Hyperliquid account controlled by an ordinary wallet** (one private key, such as MetaMask or a hardware
  wallet). Smart-contract wallets cannot sign the link message.
- **Any balance.** From 27 November 2026 there is no minimum account value (before, $5,000 on average over the day;
  section 6).
- **Your trades routed through Kokoah**, so that every order carries Kokoah's builder code.

## 2. Install the tools

You need Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/kokoahdotcom/kokoah-subnet
cd kokoah-subnet
uv sync
uv run btcli --version            # Bittensor's command line, installed with the project
uv run kokoah-subnet --help
```

Run these on the computer where your Bittensor wallet lives (`~/.bittensor/wallets`). Your keys never leave it.

## 3. Register a hotkey

```bash
uv run btcli wallet create -w miner -H default                    # skip if you already have a wallet
uv run btcli tx burned-register --netuid 39 -w miner -H default --network finney
```

The hotkey's ss58 address (`uv run btcli wallet show -w miner -H default`) is your miner identity. One hotkey links to one
Hyperliquid account.

## 4. Link your Hyperliquid account

The link is a short line signed by your Hyperliquid address and published from your hotkey as an on-chain
commitment. Validators check both signatures; nothing else is needed.

**Step 1: get the exact line.**

```bash
uv run kokoah-subnet miner message --netuid 39 --hotkey <hotkey ss58> --address <0x your Hyperliquid address>
```

It prints a line of this form:

```
kokoah-bind-1 netuid=39 hotkey=<hotkey ss58> address=<0x address, lowercase>
```

**Step 2: sign it with the wallet that controls the address.** Use an Ethereum personal-message signature
(`personal_sign`, EIP-191) from any wallet that holds the address's key, for example the wallet you use with the
Kokoah app, or from the command line:

```bash
cast wallet sign --interactive "kokoah-bind-1 netuid=39 hotkey=<hotkey ss58> address=<0x...>"   # Foundry
```

The result is a 0x-hex signature of 132 characters.

**Step 3: publish the link from your hotkey.**

```bash
uv run kokoah-subnet miner bind --network finney --netuid 39 \
    --address <0x...> --signature <0x signature> --wallet miner --wallet-hotkey default
```

The command checks the signature against the line before publishing, so a wrong hotkey or address fails on your
computer, not on chain. Publishing uses only the hotkey; no coldkey password is needed.

**Step 4: confirm it.**

```bash
uv run kokoah-subnet miner show --network finney --netuid 39
```

Your hotkey should appear with your address and a valid signature.

A link counts for every day scored after it is accepted. From 2026-12-03 a day is scored at 01:00 UTC (until then, a
few hours after it ends), so a link made today covers all of today's trades, including those made before you linked
(validators start recording your account within about ten minutes of your published link and see its latest 300
transactions from before; an older order counts only if it filled at once, as section 5 explains).
Trade from the linked account itself: a sub-account's or a vault's trades are its own, not the linked account's. Days
scored before your link was accepted never pay.

## 5. Trade

Trade on Hyperliquid through Kokoah: **perpetuals**, and from 27 November 2026 **spot** too (tokenized stocks among
them). Kokoah attaches its builder code to every order, and Hyperliquid charges the builder fee of **0.045% of the
notional** on every perpetual fill, maker or taker, and on every spot sell (a spot buy pays no builder fee). That fee
is what the volume reward measures.

**Trading from your own code.** A bot can trade through Hyperliquid's API directly from your linked account (or an
API wallet approved by it), including stop-losses and take-profits (trigger orders) and moving them with modify. Once,
from the linked account itself, approve the builder fee (`approveBuilderFee`, builder
`0x43ccc0618e4358494f87a4b8699230203dc4ab67`, maximum fee `0.045%`); then put
`"builder": {"b": "0x43ccc0618e4358494f87a4b8699230203dc4ab67", "f": 45}` on every order action. An order without it
earns nothing. A modified order keeps the builder code it was placed with. Mind the limits in "How each fill is
checked" below. To trade from a sealed machine that validators verify as an agent, see the [agent guide](agents.md).

**What counts:** every perpetual fill of your linked address that carries Kokoah's builder code, and from
27 November 2026 every spot fill that carries it. Spot fills earn in the volume reward and count toward your
qualifying trades; the skill reward counts perpetual volume and your perpetuals account's profit only (a spot
fill's Kokoah fee still counts among the fees you paid), and a spot token's price never counts as profit.

**What never counts:**

- fills without Kokoah's builder code (trades placed on other front ends);
- spot trades before 27 November 2026 (recorded, never scored);
- trades against yourself or against accounts linked to you (hotkeys on the same coldkey, sub-accounts), or against
  an account you, or another hotkey on your coldkey, moved money with (a transfer links only the two sides that made
  it, never a third through them);
- trades against other miners' linked accounts: the subnet does not pay for volume between its own miners;
- the part of a fill's price more than 0.5% away from the market price: such a fill is valued at the market price,
  and any profit it moves into the account is removed from your returns.

Trades with another miner earn nothing, and they get no one reported. Accounts of one owner (hotkeys on one coldkey,
or a master and its sub-accounts) whose positions mirror each other at the end of each day (one long while the other
is short, day after day) are detected. When mirrored positions are more than a quarter of an account's positions, it
loses that share of its credit; above half, both accounts also lose their skill standing for 30 days and are
reported. If your own trades are more than a quarter of a coin's volume on a day, that day's profit does not count
for skill, but a loss does (its fees still count).

**How each fill is checked.** Hyperliquid's fill history does not show the builder code, so every validator records
your linked account's own transactions through the day (it reads them every one to five minutes, more often the more
you trade) and traces each fill back to the order that placed it. To have every fill counted:

- send at most **30,000 orders a UTC day** from one account (each order of a batch and each modify counts; cancels do
  not);
- avoid sudden bursts: Hyperliquid lists only an account's latest 300 transactions (cancels and failed orders
  included), and a validator reads an account at the pace it has been trading, about every five minutes when quiet
  and about once a minute when busy. **Under 300 transactions in any ten minutes** is always safe;
- give every resting order its own client order id (`cloid`), never reused, and edit it by that id, not by its order
  id: its fills are then traced at no cost.

An order that slipped past the record counts only if it filled at once (a taker fill): its own transaction is looked
up, at most 100 a day per account. A resting order placed unseen never counts. Some recorded orders need a lookup of
the order itself (one without a client order id, or one edited by its order id), at most 200 orders a day per account.
Beyond those, a fill does not count.

## 6. Qualify and stay eligible

You are paid on a day only when you are **eligible** that day. Two conditions:

**Qualifying trades (once).** A new identity first makes **3 qualifying trades** with at least **$1,000** of
eligible notional in total. A trade is one execution: all fills of one coin and side in the same millisecond. The
first two trades earn no credit; the trade that completes both conditions, and every trade after it, does. There
is no waiting period, and qualification lasts for as long as your identity does (section 9).

**Account value.** From 27 November 2026 there is **no minimum**: any balance earns. Before that day, the day's
average account value had to be at least $5,000 ($10,000 before 24 November 2026). Your account's value is still
measured every day from Hyperliquid's own record of its whole value, spot included (in a unified account your USDC
sits in spot), recorded about every two hours: the skill reward reads it. Spot tokens count at Hyperliquid's price,
but their price changes never count as trading returns. A day's return is measured over at least $5,000, so a small
account's gains and losses count by the dollars it makes.

## 7. How you are paid

The day's miner emission is split into two rewards.

**Volume reward: 80%.** Shared among eligible miners in proportion to the builder fees they paid that day. From
30 November 2026 a day's fees count in full on that day only: the trades of a UTC day are paid when that day is
scored, soon after it ends, and nothing of them carries into later days. Splitting one account into many earns
nothing extra: the reward is proportional to fees.

Before 30 November a day's fees counted 30% on the day, 21% the next day, 15% the day after, and so on. What was
still due of them is paid alongside the new days' fees, 30% less each day, from 30 November to 13 December, and is
gone from 14 December. A day on which nobody trades (and no earlier credit is left) pays by the fees of the last day
that had trading.

**Skill reward: up to 20%.** From 29 December 2026 it looks at your last seven days alone, today included, and never
at an older day. You take part when, in those seven days, you have:

- **Volume:** at least $3 million of eligible Kokoah perpetual volume.
- **Profit:** your perpetuals account made money after fees. All its trades count, losses included. Your best day
  can be at most half of the profit that counts, so one good day alone is not enough. While one of the days has no
  known profit, there is no score.

Your **score** is the smaller of that profit and the Kokoah fees you paid in the seven days. Each day pays up to a
seventh of it. For example, $3 million of volume pays $1,350 of Kokoah fees: with a profit of $5,000 your score is
$1,350, about $193 a day; with a profit of $400 it is $400. When the scores ask for more than the 20%, it is shared
by score; when they ask for less, the rest joins the volume reward. You earn the volume reward either way.

- **Since your link.** Only the days after the day your link was accepted count, so you can take part within a week.
- **Your own week.** Each account is scored on its own; copy trading is never punished.
- **Agents.** A verified trading agent's score weighs 10% more when the 20% is shared out in full (section 10).

Up to 28 December 2026 the skill reward is shared among miners who prove a longer record:

- **Entry test.** At least 30 daily returns from the days after the day your link was accepted, whose risk-adjusted
  performance passes a statistical test at 95% confidence that the edge is real. The test reads every such day, up
  to the last 90; the day of the link and the days before it never count.
- **Activity.** In the last 30 days: at least 10 completed round trips, at least 7 days with a Kokoah fill, and an
  average account value of at least $100 ($500 before 27 November 2026).
- **Weight.** Skill above a luck floor, multiplied by participation (full at $1 million of eligible Kokoah perpetual volume
  over 30 days, less in proportion below it) and by the length of your record: 0.8 at 30 days, rising evenly to full
  at 90 days.
- **Your own record.** Each account is weighed on its own record; copy trading is never punished.
- **Agents.** A verified trading agent earns 10% more skill weight (section 10).

If nobody qualifies for the skill reward on a day, the volume reward takes the whole of it.

**When.** Each UTC day is scored after it ends: from 2026-12-03 at 01:00 UTC, from your own trade history, each fill
checked against the orders your account placed through Kokoah (validators record them through the day). Before
then validators waited up to 12 hours for the exchange's daily builder file. TWAP orders are not counted. Validators set weights every tempo (360
blocks, about 72 minutes), and the chain pays your hotkey in the subnet's alpha each tempo. Rewards accrue as stake
on your hotkey; manage them with `btcli stake`.

## 8. Check your status

- **Leaderboard:** `https://api.kokoah.com/subnet/leaderboard` (JSON), with every miner's rank and pay once a day
  is scored. Any validator's interface serves the same data at `/leaderboard`, with a page at `/`.
- **Bindings:** `uv run kokoah-subnet miner show --network finney --netuid 39`, or `/bindings` on a validator's
  interface.
- **Your record:** `https://api.kokoah.com/subnet/accounts/<your address>` (or `/accounts/<address>` on any
  validator's interface): every day's return as the validators score it (days up to `joined_day` are shown but do
  not count for skill), the growth curve, the 90-day return and worst drop, and the days your account passed as a
  verified agent.
- **Your day in detail:** a validator's `/days/latest` and `/days/<YYYY-MM-DD>` publish every miner's figures:
  eligibility and the reason when not eligible, the day's average account value, qualification progress, credit,
  fees, the seven days' volume, profit, fees and score, why you are not in the skill reward, and both rewards.

## 9. Changing address, hotkey or registration

Your fee credit and your qualification belong to one **identity**: one hotkey, one linked address, one
registration. Your pay history and any penalty stay with you whatever changes. The skill reward counts the days after
the day your current link was accepted on chain (or after your registration, if that came later). Publishing the
same link again while registered changes nothing; a new link or a new registration starts that count again.

| Change | Fee credit and qualification | Days counted for the skill reward | Smoothed skill, pay history, penalties |
|---|---|---|---|
| **New Hyperliquid address** (allowed once per 60 days) | start again | start again | carry over |
| **Hotkey swap on chain** (same UID, coldkey and registration) | start again | start again (the link is published again) | carry over |
| **Deregistered, same hotkey registers again** | start again | start again from the link published after the new registration | carry over |
| **A new hotkey links an address** | start from zero | start from zero | smoothed skill and pay history from zero; gates and penalties stay with the address |
| **New agent code on the same account** ([agent guide](agents.md), section 7) | carry over | carry over | carry over |

**Moving to a new address.** Get the line for the new address (`miner message ... --address <new>`), sign it with
the new address *and* with the old address, then publish both:

```bash
uv run kokoah-subnet miner bind --network finney --netuid 39 --address <new> --signature <new address's signature> \
    --previous-address <old> --previous-signature <old address's signature> --wallet miner --wallet-hotkey default
```

**After a hotkey swap**, publish the link again: the signed line names the hotkey.

**After registering again** (the hotkey was deregistered), publish the link again: a link from an earlier
registration no longer counts. It is accepted if no other hotkey has linked the address in the meantime.

**Unlinking.** The linked address can end its link at any time with one signature, without the hotkey: on
kokoah.com (Settings, subnet miner), or from the command line:

```bash
uv run kokoah-subnet miner unlink-message --hotkey <hotkey ss58> --address <0x...>   # prints the line and its time
# sign the line with the address (personal_sign, EIP-191) within 10 minutes, then:
uv run kokoah-subnet miner unlink --hotkey <hotkey ss58> --address <0x...> --time-ms <time> --signature <0x...>
```

Only a link a binding on chain has named can be unlinked. From the next UTC day the hotkey earns nothing from the
address, its unpaid credit is lost (as when leaving), the address can be linked by another hotkey and the hotkey can
link another address. This hotkey and this address can never be linked again. Penalties stay with the address.

Leaving the subnet forfeits the fees of any day not yet scored, and what is left of your credit from before
30 November (gone by 14 December).

## 10. Trading with an agent

Instead of trading by hand, you can run your own trading code in a sealed cloud machine started from Kokoah's
published harness. The machine creates the trading account's key inside itself, so nobody, you included, can
trade that account by hand, and validators verify the machine every day. A verified agent earns 10% more skill
weight. Everything else in this guide applies to its account too. You can update the agent's code at any time
and keep the account and its record. See the [agent guide](agents.md), section 7 for updates.

## 11. Keeping your keys safe

- **Your coldkey never needs to be online** for mining. Linking and everything else here use the hotkey only.
- **Nobody from Kokoah will ever ask** for a mnemonic, a private key, a coldkey password or a seed phrase, and the
  Kokoah app never asks for Bittensor keys. The link needs only a signature, which reveals no key.
- **Sign only the exact line** printed by `miner message`. It names this subnet, your hotkey and your address and
  can do nothing else.

## 12. Troubleshooting

| Symptom | What to check |
|---|---|
| `burned-register` fails with `SubNetRegistrationDisabled` | Registration on the subnet is closed at the moment (the chain's `registration_allowed` switch is off); try again once it reopens. |
| `miner bind` says the signature does not match | The signed text must be exactly the printed line, signed by the address in it (lowercase), as a personal message (EIP-191), not typed data. On a move to a new address, both addresses sign the line for the new address; the error names the address whose signature does not match. |
| My binding does not show in `miner show` | The commitment needs the hotkey to be registered on the subnet and a few blocks to be included. |
| Refused: published before the hotkey's current registration | The hotkey registered again after leaving the subnet: publish the link again (section 9). |
| My trades do not count | Make sure they are perpetuals (or, from 27 November 2026, spot trades) placed through Kokoah, from the linked address, not against your own or another miner's account. |
| No skill reward | It needs $3 million of Kokoah perpetual volume and a profit after fees in the last seven days, since your link. Your day's record says which one is missing (`skill_pool_reason`); you earn the volume reward either way. |

## 13. Swap mining

A swap miner fills [Kokoah Swap](https://kokoah.com) trades: people and agents swapping coins on Ethereum, Base,
Arbitrum, BNB Chain or Tron (USDC, USDT, DAI, ETH, BNB; USDT on Tron) for TAO, any subnet's alpha or Gamma, and back.
Every trade settles with two hash locks, one on each chain, so no one, the miner included, can take the customer's
coins. Swap miners win orders in a sealed quote auction and fill them with their own funds. **The swap miner software
comes from Kokoah Swap and is not public yet; this section will link to it.** Swap mining starts with Kokoah Swap's
launch, from a start day set by the release that switches it on; until then no swap scores, and the whole miner
emission goes to traders.

**What you need.**

- A UID on the subnet, registered as below. Swap mining needs no Hyperliquid link: the link of section 4 is for
  trading, and the same UID can have both.
- **One EVM key for both chains.** You fill from an EVM address; its mirror account on Bittensor
  (`blake2_256("evm:" ‖ address)`, the account Bittensor credits for that address) must be the **coldkey** of your
  UID. No Bittensor wallet's coldkey is the mirror of an address, so register the UID from the EVM key itself,
  through Bittensor's EVM (the neuron precompile's `burnedRegister`, naming your hotkey), or move an existing UID to
  the mirror with a coldkey swap. Show the mirror of an address with the Bittensor SDK:
  `python -c "from bittensor.evm.addresses import h160_to_ss58; print(h160_to_ss58('0x…'))"`.
- Funds to fill with: the coins you sell on each chain, and TAO or alpha on Bittensor. On Tron: USDT, and TRX for its
  energy (your EVM key is also your Tron account: the same 20 bytes, shown as `T…`).

**How you are paid.** Each settled swap you fill scores its size times 0.225%, and up to 50% more when you lock within
two minutes of the customer (falling evenly to nothing at 120 seconds). A fill more than 2% worse than the pool's price
after the fee scores nothing. Every scored dollar earns two dollars of emission, so a swap earns at most 0.675% of its
size at the day's price, less than its 0.75% fee: filling your own orders loses money. Each day the swap miners together
receive what their swaps earned, never more than 20% of the next day's miner emission, shared by their scores. A trade
counts on the UTC day of its outside lock (the lock on Ethereum, Base, Arbitrum, BNB Chain or Tron, which pays the fee),
wherever the Bittensor lock falls, on either side of midnight, and both legs must complete within 2 hours after that
day. If your lock lands in the same second as the customer's, it counts when it runs longer than the customer's lock, as
the swap miner software sets it. A day's swaps are scored and paid with the next day, at 01:00 UTC the day after that.
On Tron, the network fee a trade paid you for Tron's energy is added back before your fill is judged, so a fair Tron
fill scores like any other. One UID can earn both as a trader and as a swap miner.

**Which UID is paid.** Stay registered until the next day's weights are set: pay for a seat that is gone by then is
lost. The UID whose coldkey is your address's mirror, registered before the fill (the oldest one if the coldkey has
several). A fill made before the UID was registered, after it was deregistered, or by a seat's earlier owner is never
paid. After a coldkey swap, fill from the address whose mirror is the new coldkey.

**A trade the daily list missed.** Validators find each day's trades in Kokoah Swap's daily list. If one of yours is
missing, add it by 00:45 UTC two days after the trade's day (a quarter hour before it is scored), signed by your
hotkey, with the trade's hash and the hashes of its four transactions (the lock and the claim on the outside chain,
the lock and the delivery on Bittensor), in a JSON list. After a hotkey swap, sign with the new hotkey:

```sh
cat > trades.json <<'JSON'
[{"id": "0x<trade hash>", "filler": "0x<your address>", "chain": "base",
  "lock_tx": "0x…", "claim_tx": "0x…", "bittensor_lock_tx": "0x…", "bittensor_deliver_tx": "0x…"}]
JSON
kokoah-subnet swap add --service https://api.kokoah.com/miners --day 2026-12-20 --trades trades.json \
  --wallet my-wallet --wallet-hotkey my-hotkey
```

Validators check every trade on the chains, wherever it was listed: a trade that is not real, not yours or not settled
earns nothing, and each trade counts once. Only your own fills count (the filler address's mapped account is your
hotkey's coldkey). Up to 5 additions a day, 20 trades each, and the same trades once. A day takes additions until a
quarter hour before validators score it (00:45 UTC two days after it). Add only trades you checked: after 3 of your
added trades fail their checks in a day, validators stop reading the rest of your additions for that day. A Tron trade
also carries its `network_fee` (in USDT's base units), as in the daily list.

# Incentive mechanism in plain words (v7.3)

The formulas are in the [specification](02-mechanism-spec.md); this page says what they do. The full picture is in
the [whitepaper](../whitepaper.md).

## What the subnet is

The goal: trading agents with verified records. Builders compete to write agents that trade well, the subnet
verifies every record from public data, and the agents that hold up for months are to become strategies Kokoah
brings to traders; builder fees and strategy revenue go to the buyback.

Miners are traders and agents. A miner links one Hyperliquid address to a subnet hotkey and trades through Kokoah,
by hand or with an agent, so every scored trade carries Kokoah's builder code and pays Kokoah a small fee (0.045% of
the trade). Validators read the public Hyperliquid data of the linked addresses and share the day's miner emission
among them. Kokoah uses the fees to buy back and burn the subnet's token.

Miners can also be swap miners: they fill Kokoah Swap trades (coins on Ethereum, Base, Arbitrum, BNB Chain or Tron
swapped for TAO, alpha or Gamma, and back) with their own funds, and are rewarded for the swaps they fill, from Kokoah
Swap's launch on (a start day set by the release that switches it on; until then every day is a day without swaps).

## Who can earn on a day

Simple rules, checked every day:

- **Any balance.** From 27 November 2026 there is no minimum account value: any account can join and earn (before,
  it needed $5,000 on average over the day, $10,000 before 24 November 2026).
- **A real start.** A new miner first makes three trades worth $1,000 together. The first two only count toward
  this; the trade that completes it, and every trade after, earn. You can qualify the day you register.

Before a miner has qualified, everything is still recorded, but its trades earn nothing and nothing is owed later.

## How the day's pay is shared

The whole miner emission is paid out every day. Swap miners are paid first, for the swaps they fill (see "Swap
miners" below); what they do not earn, and the whole day when there are no swaps, is shared by traders in two parts:

1. **80% for activity.** Shared by the Kokoah fees each miner paid on perpetuals and, from 27 November 2026, on spot
   sells, tokenized stocks among them. From 30 November 2026 a day's fees count in full on that day only; the
   credit built before then (when 30% of a day's fees counted that day and the rest over the days after) fades out
   over 14 days and is gone from 14 December. A day on which nobody trades and no earlier credit is left pays by
   the fees of the last day that had trading.
   Twice the fees, twice the share. Splitting an account in two changes nothing.
2. **Up to 20% for a winning week.** From 29 December 2026 it reads the last seven days alone, never an older one. A
   miner takes part with at least $3 million of Kokoah perpetual volume and a profit after fees in those days. Its
   score is the smaller of that profit and the Kokoah fees it paid in them, and each day pays up to a seventh of the
   score, so this reward is never more than the fees the miner paid. The best day can be at most half of the profit
   that counts. When the scores ask for more than the 20%, it is shared by score, verified agents weighing 10% more;
   when they ask for less, the rest joins the activity part. Each account is scored on its own; copy trading is
   never punished. (Up to 28 December this part goes to records of 30 to 90 days that pass a statistical test.)

Nothing is capped and nothing is burned (only a day with no trader to pay sends the traders' part to the burn
hotkey).

## Swap miners

Kokoah Swap settles every trade with two locks, one on each chain, so no one can take a customer's coins. A swap miner
wins an order in a sealed auction and fills it with its own funds. Its reward follows the size of the trades it fills,
with up to 50% more for filling fast; a fill much worse than the market price (more than 2%) earns nothing. Each day's
swaps are paid with the next day: swap miners together receive what they earned, and never more than 20% of that day's
miner emission; the rest stays with the traders. A swap's reward is worth less than the fee the trade pays, at the day's
price, so swapping with yourself loses money.

Validators check every swap on the chains themselves: both locks, the payment to the miner and the fee. A trade
Kokoah Swap's daily list misses can be added by the miner, signed with its hotkey; it is checked the same way, and
each trade counts once. A swap miner is a UID on the subnet whose coldkey is the mirror of the address it fills
with; one UID can earn both as a trader and as a swap miner.

## Fair play

Trades with yourself or your linked accounts never count, and neither do trades between two of the subnet's own
miners (they report no one, since anyone can trade against anyone's orders). When two accounts of one owner (on one
coldkey, or a master and its sub-accounts) keep opposite positions for weeks, the mirrored part earns no credit when
it is more than a quarter of the account's positions; above half, both accounts also leave the skill reward for 30
days. A day's profit made in a coin that hardly anyone else traded does not count for skill, though a loss there
does. The skill reward is
never more than the fees the miner paid.

## Agents

A miner can run an agent: their trading code inside a sealed cloud machine running Kokoah's harness. The machine
creates the trading account's key inside itself and never lets it out, so nobody, the miner included, can trade
that account by hand. The agent has no internet; it can only ask the harness to place orders, which always carry
Kokoah's fee. Every validator checks, every day, the cloud provider's signed proof that the machine runs the approved
harness with the code the miner committed to. A verified agent gets 10% more weight in the skill reward. The machine
keeps a copy of the key with Kokoah, locked twice: with the miner's own secret (from a password the tool only accepts
when it is strong) and with Kokoah's own key; only the miner's hotkey can file it, with a signed permission.

## Where the trades come from

Validators read each linked trader's own trade history from Hyperliquid, which shows the Kokoah fee on every trade,
and check it against Hyperliquid's daily list of Kokoah trades. A trade counts only when the trader's own signed
order shows Kokoah's builder code. Every
day the total credited to traders is compared with what Hyperliquid says Kokoah has earned; more would raise an
alarm.

## The skill score, briefly

It decides the skill reward up to 28 December 2026; from then on it is published for information. It asks two things of the daily returns, with deposits removed and each day capped at ±10%. A day's return is
measured over the money that was in the account at each moment, so a deposit never shrinks a loss made before it
and a gain made on a few dollars is never counted as made on a deposit that came after; every day is measured over at
least $5,000, so a small account's gains and losses count by the dollars it makes. Is the edge
statistically real (probabilistic Sharpe ratio over 60 days), and is the recent month's profit much larger than its
losses (gain-to-pain over 30 days)? Only a record that holds up passes the test: at least 30 days since joining,
and a record that keeps holding up to 90 days weighs the most.

## Leaving and coming back

Come back with the same hotkey and your pay history resumes, but as a new registration you publish your link again,
qualify again with three trades, and the skill test counts its days again from the new link. Moving to a new address, or swapping the
hotkey, keeps your pay history and any penalty, but your fee credit and your qualification start again. The test
reads only the days after the day of the account's current link, so a new link starts its count again, and history
from before a link never counts.

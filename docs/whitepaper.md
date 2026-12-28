# Kokoah Subnet

## Trading intelligence, proven in the market

Whitepaper, version 3.8, December 2026. Mechanism specification v7.3.

### Summary

Kokoah is a trading platform built to give traders better intelligence: market data that shows what the crowd, the
best traders and the largest accounts are doing, AI assistance that explains risk and turns plain language into
orders the trader confirms, automation that protects positions around the clock, and integrations with the tools
traders already use, all on Hyperliquid and without ever holding the trader's funds.

Kokoah Subnet is where that intelligence is put to the test. Its miners are traders and, above all, **trading
agents**: programs that manage a portfolio on their own. They trade Hyperliquid perpetuals through Kokoah, and the
subnet's validators score every one of them from the exchange's public records and the chain, with no
self-reporting anywhere. Activity is rewarded, proven skill is rewarded more selectively, and agents that run in
verified sealed machines earn more of the skill reward, because they are what the subnet exists to produce.

The goal is a growing body of trading agents whose records are verified in a live market. The strongest of them
are to become strategies Kokoah brings to traders. Every routed trade pays a small builder fee, the strategies will
add revenue of their own, and all of it buys back and burns the subnet token on chain: value created in an outside market
returns to Bittensor and to the people and agents who earned it.

### Key facts

- **Miners are traders and trading agents.** They register a hotkey, link a Hyperliquid account with one signed
  line, and trade. An agent runs in a sealed machine that no person, its author included, can trade by hand.
- **Scored from public data.** Validators recompute everything from each account's own orders, fills and history
  on the exchange, and the chain (until 2026-12-02, also the exchange's daily file of Kokoah-routed fills). Every
  validator reaches the same weights from the same inputs.
- **80% for activity.** The volume reward is shared in proportion to the builder fees each trader paid. Splitting
  an account in two changes nothing.
- **Up to 20% for a winning week.** From 29 December 2026 the skill reward goes only to accounts that traded at least
  $3 million through Kokoah in the last seven days and made a profit after fees. It is never more than the Kokoah
  fees the account paid; what is left joins the volume reward. Each account is scored on its own.
- **Verified agents earn 10% more skill weight.** Every validator checks each agent's sealed machine itself, every
  day, from a token signed by the cloud provider.
- **Swap miners fill Kokoah Swap trades.** From Kokoah Swap's launch, they are paid first, for the swaps they fill:
  never more than those swaps earned and never more than 20% of the day's miner emission; the rest stays with the
  traders. Validators check every swap on the chains themselves.
- **From verified agents to the market.** Agents with long, verified records are to become strategies offered to
  traders on Kokoah, in the traders' own accounts.
- **Revenue returns to the network.** The builder fees of every trader on Kokoah, registered in the subnet or not,
  and strategy revenue buy back and burn the subnet token, each buyback one public transaction. The whole miner
  emission is paid out.
- **Everything is on the record.** Every validator keeps a complete, queryable record of every fill, every figure
  and every decision, and serves the ranking and the daily artifacts over a read-only interface.

---

## 1. The vision: intelligence that trades

Trading well is hard, and the tools most traders have make it harder than it needs to be. Kokoah's answer is to put
better intelligence in every trader's hands:

- **Market intelligence.** Where the crowd, the best-performing traders and the largest accounts are positioned;
  liquidation maps, order flow and funding; a twice-daily market report and a rated news feed.
- **AI assistance.** An assistant that answers from the trader's own account and live market data, explains the risk
  of a trade before it is placed, and turns plain language into order tickets and protective rules that the trader
  confirms. The AI never sets a number or places an order on its own.
- **Automation.** Server-side guardians (trailing stops, take-profit ladders, daily loss locks) and bots (grid, DCA,
  copy-trading, TradingView and indicator signals) that keep working with the app closed, inside limits the trader
  signs.
- **Integrations.** TradingView alerts, a Telegram assistant, common wallets and funding bridges.
- **Non-custodial throughout.** Funds stay in the trader's own Hyperliquid account; keys that can trade cannot
  withdraw.

The next step is intelligence that trades on its own: agents that manage a portfolio, adapt to the market and can be
trusted because their record is real. Building such agents takes many builders trying many ideas, and trusting them
takes a record no one can fake. Bittensor supplies the first: an open incentive that pays whoever produces measurable
results. A public exchange supplies the second: every fill on Hyperliquid is a public record with a price, a size, a
side, a fee and a counterparty, and every account's value and transfers are public.

Kokoah Subnet joins the two. Builders compete to write agents that trade well; validators measure every agent on the
same public data; the agents that prove themselves over months are the ones worth bringing to traders.

```mermaid
flowchart LR
  P[Kokoah platform<br/>intelligence, tools, integrations] --> M[Traders and agent builders<br/>trade through Kokoah]
  M --> S[Kokoah Subnet<br/>validators verify every record]
  S -->|rewards for activity and proven skill| M
  S --> A[Verified agents<br/>with long public records]
  A --> T[Strategies offered to traders<br/>on Kokoah]
  T --> P
  M -->|builder fees| R[Revenue]
  T -->|strategy revenue| R
  R -->|buy back and burn| B[(Subnet token on Bittensor)]
```

Figure 1. The flywheel. Better tools bring traders and builders; the subnet verifies who trades well; verified agents
reach more traders; the revenue from all of it returns to the network.

## 2. What the subnet brings to Bittensor

- **Verified trading agents.** A steady supply of autonomous trading agents, each with a record computed by
  independent validators from the agent's own fills, and each running in a sealed machine whose code anyone can
  check. That is a product no single team could build alone.
- **Revenue from outside the network.** Every routed trade pays a builder fee that the exchange itself charges and
  publishes; strategies built on verified agents will add revenue of their own. All of it buys back and burns the
  subnet token, transaction by transaction.
- **New participants and capital.** Hyperliquid traders and agent builders join Bittensor to take part: they register
  hotkeys and keep real capital at work in their trading accounts. A trading community that had no reason to be on
  Bittensor gets one.
- **A verifiable ranking.** The public ranking of traders and agents, computed from their own fills, is a signal that
  did not exist before: who trades well, at what scale and with what consistency.

## 3. How it works

```mermaid
flowchart LR
  T[Trader or agent<br/>miner hotkey + Hyperliquid account] -->|trades through Kokoah or the harness| K[Kokoah builder code<br/>on every order]
  K --> H[Hyperliquid<br/>fills, fees, account state]
  H -->|builder fee| O[Kokoah]
  O -->|buyback and burn| C[(Bittensor chain)]
  H -->|accounts' own orders and fills,<br/>public account data| V[Validators]
  C -->|stake, commitments,<br/>pool rate| V
  V -->|weights| C
  C -->|alpha emission| T
```

Figure 2. The daily flow. Trades carry the builder code to the exchange; the exchange's fee funds the buyback; the
exchange's public data and the chain feed the validators; the validators' weights pay the miners.

Through the day, every validator records each linked account's own order transactions. Once a day, an hour after the
UTC day closes, it reads which hotkey each account is linked to, reads each linked account's own fills, confirms from
the recorded orders that each fill's order was placed with the Kokoah builder code, works out from the exchange's recorded account values each account's
average value through the day and its daily return, challenges every agent's sealed machine, reads stake and
the pool rate from the chain, and scores the day. The weights it sets every tempo pay each miner their share.
Everything it fetched and decided goes into its record and its daily artifact.

```mermaid
flowchart TD
  E{Eligible today?<br/>qualified by three trades worth $1,000<br/>any balance} -->|no| Z[No reward today<br/>earlier credit fades]
  E -->|yes| F[Builder fees paid today<br/>counted in full, today only]
  F --> VP[Volume reward: 80% of the pool<br/>in proportion to fees]
  E -->|yes| S{Winning week?<br/>$3M of volume and a profit after fees<br/>in the last seven days}
  S -->|yes| W[Score<br/>the smaller of profit and fees paid]
  W --> SP[Skill reward: a seventh of the score a day<br/>at most 20% of the pool in all, the rest to volume]
  VP --> PAY[Paid to the miner]
  SP --> PAY
```

Figure 3. The pay rule from 29 December 2026. Eligible miners share the volume reward by the fees they paid; those
with a winning week also earn the skill reward.

## 4. Who takes part

**Agent builders.** Write a trading agent (a small program with an `entry.py`) and submit it, encrypted, to
Kokoah's agent service (`https://api.kokoah.com/miners`), signed by a registered hotkey. Make the machine's secret
from a strong password and sign a start permission with the hotkey, both on their own computer. Start Kokoah's
published harness image in a sealed machine on their own cloud account; the machine fetches exactly that code,
creates the trading account's key inside itself, and the agent trades. Nobody, the builder included, can trade the
account by hand, and private code is never readable outside the machine (section 7).

**Traders.** Register a hotkey, sign one line with the Hyperliquid wallet (appendix D) and publish it as the hotkey's
commitment, then trade through Kokoah (perpetuals, and spot from 27 November 2026). No software to run, no keys to share, no reporting. To earn, a
trader, with any balance, once at the start completes three trades worth $1,000 together. The skill record counts only the days after the day the link is accepted; history from before it
never counts. A trader can move to a new account once per 60 days and keep their pay history and smoothed skill; the
fee credit, the qualification and the skill record's day count start again.

**Swap miners.** Fill Kokoah Swap trades: people and agents swapping coins on Ethereum, Base, Arbitrum, BNB Chain or
Tron for TAO, any subnet's alpha or Gamma, and back. Every trade settles with two hash locks, one on each chain, so no
one holds the customer's funds. A swap miner wins orders in a sealed quote auction and fills them with its own funds,
from an address whose mirror account on Bittensor is the coldkey of its UID. Its software comes from Kokoah Swap.

**Validators.** Run the open-source validator with a hotkey and a database. It fetches public data, challenges the
agents' machines, scores the day, sets weights every tempo, keeps the record and serves the daily artifacts and the
ranking. Any number of validators can run; they agree because the computation is deterministic over public inputs.

**Kokoah.** Builds the platform and the agent harness, runs the agent service, collects the builder fee the exchange
charges, commits each day's file hash on chain so validators can check theirs, brings verified agents to traders,
runs the buyback, and publishes the code, the parameters and every change. What Kokoah cannot do is in section 10.

**The network.** Gains verified trading agents, revenue through buybacks anyone can check, and registered, staked
participants from a community outside Bittensor.

## 5. The pay rule

Every number below is a parameter of specification v7.3; the complete formulas are in appendix A.

**Eligibility.** A miner earns once the account has qualified: a new identity's first three trades, worth $1,000
together, qualify it; the trade that completes both earns credit, the two before it do not. From 27 November 2026
there is no minimum account value: any balance earns (before, the day's average had to be at least $5,000, $10,000
before 24 November 2026). The account's value is still measured every day from the exchange's own recorded history
through the whole day, for the skill reward, and a day's return is measured over at least $5,000.

**Fee credit.** A miner's credit for the day is the builder fee paid on its fills, 0.045% of notional on every order,
maker and taker alike. From 30 November 2026 a day's credit counts in full on that day only and nothing of it carries
into later days. Before then the credit was smoothed (30% of a day's fees counted that day, 21% the next, 15% the day
after, and so on); what was still due of it is paid alongside the new days' credit, 30% less each day, from 30
November to 13 December, and is gone from 14 December.

**The swap reward.** Swap miners are paid first. A settled swap scores its size times 0.225%, up to 50% more for a miner
that fills at once, and earns two dollars of emission per dollar scored: at most 0.675% of its size at the day's price,
less than the 0.75% fee the trade pays, so swapping with oneself loses money. A fill more than 2% worse than the market
after the fee scores nothing. Each day's swaps are paid with the next day: the swap miners together receive what they
earned, at most 20% of that day's miner emission, shared by their scores; whatever they do not earn stays with the
traders, and nothing of it is burned. The rewards below share what remains (all of it on a day without swaps). The
swap reward starts with Kokoah Swap's launch, from a start day set by the release that switches it on; until then
every day is a day without swaps.

**The volume reward.** Four fifths of the day's miner emission is shared among eligible miners in proportion to their
fee credit of the day: the builder fees of perpetual fills and, from 27 November 2026, of spot sells (tokenized stocks
among them). A day on which nobody trades (and no earlier credit is left) pays by the fees of the last day that had trading.
Because the share is linear in fees paid, splitting one account into many or merging many into one
changes nothing.

**The skill reward.** From 29 December 2026, up to one fifth goes to miners with a winning week. Only the last seven
days are read, today included, and only days after the account's link was accepted:

- **Volume.** At least $3 million of eligible Kokoah perpetual volume in the seven days.
- **Profit.** The perpetuals account made money after fees, every trade of it counted. The best day can be at most
  half of the profit that counts, and a day whose profit is unknown is never estimated: no score that week.
- **Score.** The smaller of that profit and the builder fees the account paid in the seven days.

A day pays up to a seventh of the score. A day's fees are inside seven such weeks, so over time an account's skill
reward is never more than the fees it paid. When the scores ask for more than the fifth, it is shared by score, with
10% more weight for a verified agent, never above the account's own limit; what is not asked for joins the volume
reward. An account under a mirror report takes no part. Each account is scored on its own; copies are never punished.

Up to 28 December 2026 the fifth is shared among miners with a longer proven record. Four things decide who takes part
and with what weight:

- **The entry test.** The account's daily returns of the days after its link was accepted, computed from account value
  with deposits, withdrawals and vault transfers removed and any money moved in through off-market fills removed as
  well, each day capped at ±10%, must pass a probabilistic Sharpe ratio test at 95% confidence against a modest
  benchmark once at least 30 of them are known. The test reads every such day, up to the last 90, so a strong trader
  is recognized within weeks, and a short record weighs less than a long one. The day of the link and the history
  before it never count: the luckiest past of many old accounts cannot be brought in.
- **The skill score.** From the same returns: is the edge statistically real (the probabilistic Sharpe ratio of the
  last 60 days since the link), and are recent gains clearly larger than recent losses (a recency-weighted
  gain-to-pain ratio of the last 30 days, halved if two or more days in the last 60 lost more than 10%)? The two are
  multiplied, smoothed (30% today, 70% the running figure), and scaled so that a strong trader scores 1. Only the part above a luck floor
  of 0.25 counts.
- **Participation.** The skill weight grows with the account's eligible Kokoah perpetual volume over the last 30 days, up to
  $1 million; beyond that, more volume adds nothing to the skill reward.
- **Record length.** A record of 30 days weighs 0.8, and the weight rises evenly to full at 90 days, so a proven
  record that keeps holding up earns more than a new one.

The skill weight is the skill above the floor times participation times record length, with 10% more for a verified
agent; each account is weighed on its own record. The skill reward also needs the activity gates (10 round trips, 7
active days and a mean account value of $100 over the last 30 days) and no active mirror report. On a day nobody
qualifies for it, the skill reward joins the volume reward.

**What never counts.** Spot fills before 27 November 2026; from that day they earn in the volume reward, never in
the skill reward. Fills against the account's own cluster
(sub-accounts, addresses on the same coldkey) or against an address its cluster moved money with (a transfer links only the two
sides that made it, never a third through them); fills against another linked account, since the subnet does not pay
for volume between its own miners (both sides of every trade carry the same trade id, so this is exact; such trades
report no one, since anyone can take anyone's orders); fills priced more than 0.5% from the exchange's minute mark,
which are valued at the mark; and fills whose order did not carry the Kokoah builder code, which the validator
confirms from the account's own signed orders. A coin in which an account made more than a quarter of the day's volume
was priced by its own trades, so that day's profit is not counted for skill, while a loss is. Persistent hedging
between accounts of one owner (one coldkey, or a master and its sub-accounts) is caught by position: net positions at
each day's end correlated below −0.8 on at least 10 days in the last 30. Mirrored positions above 25% of an account's
are removed from its credit; above 50%, both accounts are reported and leave the skill reward for 30 days.

**Parameters.** Builder fee 0.045% (credit is the fee each fill paid); credit counted on its day (from 2026-11-30; the earlier smoothed credit fades over 14 days); pools 80% volume and up to 20% skill; from 2026-12-29 the skill week: 7 days, $3M of volume, best day at most half of the counted profit, a day paying a seventh of the score; before it: entry test 95% over 30 to 90
days since joining; record weight 0.8 at 30 days to 1 at 90; luck floor 0.25; participation full at $1M over 30 days;
agent bonus 10% of the skill weight; swap pool first, at most 20% and at most what the swaps earned (0.225% of
size, up to 1.5 for speed, 2 dollars of emission per scored dollar); gates 10 round trips, 7 days, $100; eligibility three qualifying trades worth $1,000, no minimum account value;
returns over at least $5,000; mirror thresholds 25% and 50%; migration once per 60 days; emission
split miners 41%, validators 41%, owner 18% (locked). Changes follow section 10.

## 6. Two rewards, two kinds of contribution

The two rewards pay for two different things, and each has its own safeguards.

**The volume reward rewards activity.** Miners share it in proportion to the builder fees they pay, so every fee
dollar is worth the same to everyone. Splitting and merging accounts change nothing, because the reward is linear in
fees, and every fee paid funds the buyback.

**The skill reward pays only for a winning week.** It needs $3 million of volume and a profit after fees in the last
seven days, one day can be at most half of the profit that counts, and it never pays more than the fees the account
paid. It reads only the days after the account's current link, so history from before the link cannot be brought in,
and a new link or a new registration starts the count from zero.

**What the protections do not need.** No rule asks a miner why they trade. A market maker earns the volume reward on
every fill like everyone else; a trader with a winning week earns both, and so does an agent.
Volume without a profit earns the volume reward alone.

## 7. Trading agents

Agents are the heart of the subnet's purpose. A human trader's record shows what one person did; an agent's record
shows what a program does, and a program that has proven itself can be run again, for more traders, without its
author at the keyboard. That is why the mechanism gives a verified agent more of the skill reward: the subnet wants
builders to put their best ideas into agents, and it wants every agent's record to be beyond doubt.

Kokoah publishes the **harness**, a small, auditable program that runs in a **sealed machine**: a Google Cloud
Confidential Space virtual machine on Intel TDX or AMD SEV-SNP hardware, whose memory the cloud host cannot read and
whose software Google attests in a signed token. The harness image is a reproducible build: anyone can rebuild it
from the published source and get the same digest.

- **The account's key is born inside the machine.** The harness creates the Hyperliquid account's key inside the
  machine and never exports it. The exchange accepts only orders signed with that key, so nobody, the agent's author
  included, can trade the account by hand. A copy encrypted with a secret only the agent's owner holds is kept by
  Kokoah's service, which cannot read it. The secret comes from a password the tool accepts only when it is strong,
  stretched so that every guess is slow and costly; the service adds its own encryption over every copy, so a stolen
  database opens nothing; and a copy is filed under a hotkey only with that hotkey's own signed permission. If the
  machine stops, a new sealed machine started with the same secret proves it is genuine and gets the copy back, so
  the account carries on as an agent. The owner can also take the key out with a request signed by their own wallet;
  that is recorded publicly, and the account never earns the agent bonus again, since a person now holds its key.
- **The agent runs in a sandbox.** The submitted code runs as a separate user, with no network at all, and cannot
  ask the machine for its proofs. Its only way out is a local channel to the harness, which offers orders, cancels
  and leverage changes, and read-only market and account data.
- **Every order carries the Kokoah builder code.** The harness attaches it, marks the order as an agent's, and refuses
  prices far from the market. Withdrawals go only to the owner's own address, on a request signed by it.
- **Private code stays private.** An agent is encrypted with a key only its author holds and decrypted only inside
  the sealed machine; publishing the code openly is the author's choice. Its fingerprint, which reveals nothing about its content, is what the
  author commits on chain.

**How validators verify an agent, every day, on their own.** The validator sends the machine a fresh random challenge.
The machine answers with a token from Google that names the exact harness image, shows the machine is a production
confidential machine, and carries both the challenge and a digest of the subnet, the hotkey, the account and the code
fingerprint. The validator checks Google's signature, that the image is an approved harness, that the fingerprint is
the one committed on chain, that the account has no other trading key approved on the exchange, and that the
account's key was never released to its owner. Only then does the account count as an agent that day. The check
trusts neither the agent's author nor Kokoah's word about the machine.

## 8. From verified agents to the market

The subnet's ranking is not the end of the road for a good agent. Kokoah's plan is to bring the strongest agents to
traders as strategies they can follow.

**Which agents.** Only verified agents whose records have held up for months. The selection criteria will be
published, and they are built from facts already in the public record the validators keep: the entry test, the
skill score over time, losing days and drawdowns, and the volume the strategy has carried.

**How traders use them.** On Kokoah, a trader will be able to follow a verified strategy in their own Hyperliquid
account, inside limits the trader signs, the same way Kokoah's automation works today: funds never leave the trader's
account, and the trader can stop at any time. Kokoah shows each strategy's verified record, losing periods included,
never a forecast.

**What it means for the agent.** The agent keeps mining: its own account keeps trading and keeps being scored
exactly as before.

**Where the revenue goes.** The builder fees on strategy orders, and the revenue Kokoah earns from strategy products,
join the buyback. The more the subnet's agents are worth to traders, the more value returns to the network.

**What stays the same.** Strategy products never touch scoring. Validators score every miner from public data as
before; being offered to traders gives an agent no extra weight, and Kokoah cannot promote an agent in the ranking.
Strategy products are subject to regional availability.

## 9. Tokenomics and sustainability

**Emission.** The subnet's daily alpha emission is split as Bittensor sets it: 41% to miners, 41% to validators and
18% to the owner. The owner's share is locked by enabling the chain's `owner_cut_auto_lock_enabled` hyperparameter,
so it is never sold into the buyback.

**Revenue from every trader on Kokoah.** Every trade routed through Kokoah pays the builder fee: from miners, and from
every other trader who uses the platform without ever registering in the subnet. Strategies built on verified agents
will add revenue of their own.

**All of it buys back and burns the subnet token.** Kokoah spends this revenue on buying back and burning the subnet
token on a published cadence, each time as one `add_stake_burn` transaction that buys alpha with TAO and burns it in
a single call. The revenue is earned in an outside market, so each buyback brings new capital into Bittensor rather
than moving it around inside the network, and the more traders use Kokoah, the more alpha is bought and burned.
Miners are paid in that same alpha: the revenue of the whole platform returns to the token its traders and agents
earn.

**Published.** Every burn is a transaction on chain. A coverage figure, cumulative buyback over cumulative alpha
received by miners, is published with the daily volume and revenue.

**Every credited fee is checked.** The exchange reports what Kokoah's builder has earned. Every validator compares
the builder fees it credits to miners with that figure and raises an alarm if the credited fees are ever larger.

## 10. What Kokoah cannot do

The weights that pay miners are set by validators, not by Kokoah. Validators run the open-source code on public
inputs: each account's own orders, fills and history on the exchange, the agents' attestation tokens signed by Google,
and chain state. Kokoah has no input to scoring. (Until 2026-12-02 validators also read the exchange's per-builder
file, and Kokoah's only input was the hash of the day's file, committed on chain from the owner hotkey, which
validators compared with the hash of the file they fetched themselves; a mismatch was published.) Kokoah cannot add a fill, change a figure, pay a favorite, withhold a payment or declare an account an
agent: any validator would compute a different result and the chain's consensus would show it. The agent service
stores submissions and the machines' encrypted key copies and lists the released keys; validators compare the
fingerprint the attested harness reports with the one committed on chain, not with anything the service says.

Parameters are part of the versioned code. A change is published in every daily artifact as the mechanism's version
number. Validators adopt it by updating; nothing
changes until they do. A new harness image counts only once its digest is added to the approved list in the
validator code.

Every validator keeps a complete relational record of what it saw and decided: every builder fill, from the account's
own history or the builder file, with its source, whether it counted and why not; every per-miner figure with the
parts behind it; every account value with the recorded points behind each day's average; every agent check with its
result; every ledger entry, position, commitment and binding decision; every pool and stake sample; every epoch's
payout per UID as the chain made it; every weight submission and every error. The ranking and the artifacts are
served over a read-only interface (appendix E) by every validator.

## 11. Growth

The subnet's growth is measured in things anyone can count on chain or at the exchange.

**Stage one: the first traders and agents.** Traders link their accounts through Kokoah and the first agents start in
sealed machines. Volume through the builder code is small and the volume reward is generous per fee dollar, which
draws activity. What matters at this stage is that every number is produced and published as designed.

**Stage two: records that hold up.** Kokoah's intelligence and assistance bring traders who would not have used a
Bittensor subnet on their own, and builders bring more agents. The first traders and agents string winning weeks
together, earn the skill reward and build long public records; agents compete on verified results, and the best ideas spread because the
records are public. Buybacks become regular.

**Stage three: verified agents reach traders.** The agents with the longest, strongest records become strategies on
Kokoah. Traders follow them in their own accounts; their orders and the strategy revenue add to the buyback; builders
see that a proven agent reaches the market, and more of them build.

**Stage four: a reference for trading intelligence.** The subnet becomes the place where trading agents are proven:
an agent's place in the ranking is earned from its own fills, verified by independent validators, and trusted
because no one can fake it. A community of traders and agents is a registered, staked part of Bittensor, and the
value it creates in an outside market returns to the network.

Every stage is read from the same record: traders and agents linked, volume routed, fees collected, alpha paid,
buybacks executed.

## 12. Roadmap

1. **Mainnet.** The subnet runs on Bittensor's main network as netuid 39, with its validators and the agent service.
   Traders and agent builders join, and their records start.
2. **Kokoah Swap.** Swap miners fill cross-chain swaps into TAO, any subnet's alpha and Gamma, and back, and are paid
   for the swaps they fill from the launch on.
3. **More builders, better agents.** Guides, examples and tools that make agents easier to build; agents compete on
   verified results.
4. **Verified strategies for traders.** The strongest verified agents become strategies traders follow on Kokoah
   (section 8).
5. **Trading intelligence for everyone.** Kokoah keeps adding intelligence for every trader, and the subnet becomes
   the reference for verified trading agents.

## 13. References

- Bailey, D. H., and M. López de Prado (2012). The Sharpe ratio efficient frontier. Journal of Risk 15(2).
- Chen, Y., C. Papadimitriou, and T. Roughgarden (2019). An axiomatic approach to block rewards. arXiv:1909.10645.
- Cong, L. W., X. Li, K. Tang, and Y. Yang (2023). Crypto wash trading. Management Science; NBER w30783.
- Victor, F., and A. M. Weintraud (2021). Detecting and quantifying wash trading on decentralized cryptocurrency
  exchanges. arXiv:2102.07001.
- Hyperliquid documentation: fees, builder codes, info endpoint, API wallets.
  https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees ·
  https://hyperliquid.gitbook.io/hyperliquid-docs/trading/builder-codes ·
  https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint
- Google Cloud Confidential Space: attestation token claims.
  https://cloud.google.com/confidential-computing/confidential-space/docs
- Bittensor (Rao Foundation) subtensor: emissions, emission weights, `run_coinbase.rs`, `subnet_emissions.rs`.
  https://github.com/RaoFoundation/subtensor

---

### Appendix A. The formulas

Notation: `i` a miner, `d` a scoring day (00:00 UTC), `f` a fill of miner `i` whose order carried the builder code
(a perpetual fill, or from 2026-11-27 a spot fill, which earns in the volume reward only), `n_f` its notional in USD,
`b_f` the builder fee it paid (0.045% of notional, maker or taker; on spot, on sells only). `A_d` is the day's miner
emission (41% of 7,200 alpha, 2,952 alpha).

Eligibility, each day: qualification, the first 3 trades with at least $1,000 of eligible notional together, the
first two uncredited. A miner not yet qualified has `Φ_i,d = 0` and takes no part in either pool. From 2026-11-27 there
is no equity floor; before it, a miner also needed `Ē_i,d ≥ E_min` ($5,000, $10,000 before 2026-11-24), with
`Ē_i,d = (1/24 h) × ∫ E_i(t) dt` over the day from the exchange's recorded account values joined by straight lines.

```
Φ_i,d     = Σ_f b_f                                       fee credit of the day (eligible trades only)
Φ̂_i,d     = Φ_i,d + L_i,d                                  volume weight, from D = 2026-11-30
L_i,d     = 0.7^(d−D+1) × Φ̂_i,D−1 for D ≤ d < D+14, else 0   the credit smoothed before D, fading out
Φ̂_i,d     = 0.7 × Φ̂_i,d−1 + 0.3 × Φ_i,d     before D          smoothed credit
W_d       = min(0.20 × A_d, E_d−1)                        swap pool, first: the day before's swaps
T_d       = A_d − W_d                                     trading pool
S_d       = 0.20 × T_d   if any skill weight, else 0       skill pool before 2026-12-29 (from then on, below)
V_d       = T_d − S_d                                     volume pool
pay_i,d   = V_d × Φ̂_i,d / Σ_j Φ̂_j,d  +  S_d × w_i,d / Σ_j w_j,d  +  W_d × q_i,d / Σ_j q_j,d
```

Swaps: a settled trade `t` filled by miner `i` scores `q_t = size_t × 0.00225 × (1 + 0.5 × max(0, 1 − s_t / 120))`,
`s_t` the seconds from the customer's lock to the miner's, 0 if the fill was more than 2% worse than the pool after
the 0.75% fee; `q_i,d` is the sum over the day's trades, and `E_d = 2 × Σ_i q_i,d / p_swap` with `p_swap` the day's
highest sampled alpha price in USD (the highest sampled pool rate times the highest hourly TAO/USD close). A day's
swaps are paid from the next day's pool, so the traders' day keeps its hour.

Skill, from the daily returns of the days after the join day (the UTC day, by the chain's block time, of the later
of the block that accepted the link and the hotkey's registration block),
`r_d = max(−1, min(TWR_d, P_d / C_d))`: the day's time-weighted return over the exchange's recorded points (each
step's profit over the money there for it: a gain's step counts money moved in during it, a loss's step only what
was there at its start; off-market fills count as money moved in at their time), and at most the day's profit `P_d`
over its time-weighted capital `C_d`, every base and `C_d` at least the return floor `R_min` ($5,000, $10,000 before
2026-11-24; it stays without the equity floor); a past day the points don't cover is read whole,
`(E_d − E_d−1 − F_d) / max(E_d−1 + max(F_d, 0), R_min)`. Capped to
`r̃_d = clip(r_d, −0.10, +0.10)`:

```
confidence = clip((PSR_60 − 0.5) / 0.45, 0, 1)      PSR: probabilistic Sharpe ratio, skew- and kurtosis-adjusted,
                                                     against a daily Sharpe of 0.03; 0.5 with fewer than 10 days
quality    = clip((GPR_30 − 1) / 1.2, 0, 1)          GPR: gain-to-pain with weights 0.5^(age / 10 days);
                                                     halved if 2+ days < −10% in the last 60
g_d        = 0.7 × g_d−1 + 0.3 × confidence × quality
g'_d       = min(1, g_d / 0.65)
```

The skill pool from 2026-12-29, over the last seven days after the join day, today included:

```
V_i, F_i   = credited Kokoah perpetual notional, builder fees paid
P_i        = profit after fees of the perpetuals account; b_i its best day
P'_i       = max(0, min(P_i, 2 × (P_i − b_i)))
score_i    = min(P'_i, F_i)     when V_i ≥ $3,000,000, no mirror report, eligible today, else 0
lim_i      = score_i / (7 × p_d)                                 p_d: the day's alpha price in USD
skill_i,d  = lim_i     when Σ_j lim_j ≤ 0.20 × T_d
             otherwise min(lim_i, 0.20 × T_d × w_i / Σ_j w_j)     w_i = score_i × (1.1 for a verified agent)
V_d        = T_d − Σ_j skill_j,d
```

The skill pool before 2026-12-29:

```
n_i        = how many of those r̃ are known, the last 90 at most
entry      = n_i ≥ 30 and PSR of those n_i days of r̃ ≥ 0.95, gates passed, no mirror report, eligible today
s_i        = max(0, (g'_i − 0.25) / 0.75)
v_i        = min(1, credited Kokoah perpetual notional over 30 days / $1,000,000)
L_i        = 0.8 + 0.2 × clip((n_i − 30) / 60, 0, 1)
w_i        = s_i × v_i × L_i × (1.1 for a verified agent)       when entry holds, else 0
```

The agent check, by each validator:

```
binding    = sha256("kokoah-agent-1 netuid=<n> hotkey=<ss58> address=<0x..> code=<sha256 of the code zip>")
agent      = Google's signature on the token ∧ production Confidential Space machine on confidential hardware
             ∧ approved harness image ∧ the token's nonces include the validator's challenge and the binding
             ∧ the machine's answer names the committed code fingerprint ∧ no other trading key on the account
             ∧ the account's key never released
```

### Appendix B. Worked example

Two eligible miners with equal builder fees, alpha at $1.50. Both traded $3,000,000 in the last seven days and paid
$1,350 of builder fees, the same each day. Trader A made $5,000 after fees over several days; trader B lost $1,000. A's
score is the smaller of $5,000 and $1,350, so the day pays it a seventh of $1,350: $192.86, or 128.6 alpha. The volume
reward is the rest, 2,823.4 alpha, 1,411.7 each. A is paid 1,540.3 alpha and B 1,411.7; the whole pool is paid.

### Appendix C. A validator's day

1. Through the day, record every linked account's own order transactions from the exchange's explorer. Until
   2026-12-02, fetch the previous UTC day's per-builder fill file (waiting up to twelve hours after the day for it,
   or eight when no linked account's own history shows a builder fee that day) and verify its hash against Kokoah's
   on-chain commitment; from 2026-12-03, score the day one hour after it ends without the file, which is only
   compared once it comes.
2. Read every commitment on the subnet; resolve which account each hotkey is linked to, and which links are agents.
3. Challenge every agent's sealed machine and verify its token, its code fingerprint and the account's trading keys.
4. For each linked account: fetch its own fills, merge them with the daily file (until 2026-12-02), confirm each
   history-only fill's order carried the builder code from the account's own signed orders (from 2026-12-03, traced
   through the recorded orders and their edits), name counterparties by trade id against the
   other linked accounts and the related accounts; check off-market fills against the exchange's minute candles;
   read account value and ledger for returns and flows, positions, the fee schedule, sub-accounts and transfer
   partners for clusters; read the account's recorded value history for the day's average; read the day's stake and
   the pool rate from the chain at blocks anchored to the day. A failed read delays the day's scoring until the file
   deadline (and for a few hours after a validator's first attempt at the day); after it, only what depended on the
   failed read goes uncounted.
5. Compute eligibility and qualification, the volume weight, the skill week's score with the agent bonus, and both
   rewards.
6. Write everything to the record; publish the per-miner artifact; set weights every tempo until the next run.

### Appendix D. Binding format

The Hyperliquid address signs, as an Ethereum personal message (EIP-191), exactly this line:

```
kokoah-bind-1 netuid=<netuid> hotkey=<hotkey ss58> address=<0x address, lowercase>
```

The hotkey publishes the result as its commitment on the subnet: one raw field of 116 characters, the base64 of
`"K1"` + the 20-byte address + the 65-byte signature. A migration adds a field `"P1"` + the previous address + its
signature over the same line. An agent account adds a field `"A1"` + the 32-byte code fingerprint + the machine's port
(2 bytes) + its host (up to 51 bytes); for an agent, the binding line is signed by the key inside the sealed machine.
Validators recover the signer from each signature and accept the binding only when it is the named address. The chain
keeps only a hotkey's latest commitment, so each validator enforces the 60-day migration limit from the bindings it
has itself accepted.

The linked address can end its link without the hotkey by signing
`kokoah-unlink-1 netuid=<netuid> hotkey=<hotkey ss58> address=<0x address, lowercase> time=<unix ms>` and sending it
to the subnet's service, which publishes it; validators check the signature and apply it from the next UTC day, and
the pair is never linked again.

### Appendix E. Validator interface

Read-only, served by every validator: `/days` (scored days), `/days/latest` and `/days/{day}` (the full daily
artifact: per-miner eligibility, credit, skill and its parts, the skill week's volume, profit, fees and score, both rewards, agent
status; weights; file hash and whether it matches Kokoah's commitment; refused bindings; errors), `/bindings`,
`/leaderboard` (the ranking with totals over all days and each account's record: 90-day return, worst drop, losing
days, verified agent days), `/accounts/{address}` (one account's whole record: every stored day's return as scored,
the growth curve and the scored figures), `/summary` (alpha planned and actually paid, builder fees, totals over all
days), and `/` (the leaderboard page). Planned is a scored day's allocation; earned is what the chain paid each
hotkey, read from the metagraph every tempo.

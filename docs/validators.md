# Validator guide

A Kokoah subnet validator scores every miner once a day from public data and sets weights on chain. It reads each
linked account's own orders, fills and account history on Hyperliquid (until 2026-12-02, also the exchange's daily
file of Kokoah builder fills), and the chain; it holds no Hyperliquid keys and never trades. Every validator running the same code on the same
public data computes the same scores.

This guide covers setup, configuration, operation and monitoring. What the validator computes is described in the
[whitepaper](whitepaper.md) and, formula by formula, in the [specification](design/02-mechanism-spec.md).

**Network.** The subnet runs on Bittensor's main network as **netuid 39** (`--network finney --netuid 39`), and the
examples below use it.

## Contents

1. [Requirements](#1-requirements)
2. [Install](#2-install)
3. [Wallet and registration](#3-wallet-and-registration)
4. [The record (database)](#4-the-record-database)
5. [Configuration](#5-configuration)
6. [Run](#6-run)
7. [What a validator does each day](#7-what-a-validator-does-each-day)
8. [The public interface](#8-the-public-interface)
9. [Monitoring, alerts and backups](#9-monitoring-alerts-and-backups)
10. [Choosing the start day](#10-choosing-the-start-day)
11. [Upgrades](#11-upgrades)
12. [Security](#12-security)
13. [Troubleshooting](#13-troubleshooting)

## 1. Requirements

- **A hotkey registered on the subnet with a validator permit.** The chain grants permits to the subnet's top
  validators by stake; weights from a hotkey without one are not accepted.
- **A small Linux server.** Two CPU cores, 4 GB of memory and 20 GB of disk are plenty. Outbound only: HTTPS to
  Hyperliquid's public API, its explorer and data files and the subnet's service, a websocket to a Bittensor
  endpoint, and plain HTTP to each agent machine at the host and port its binding publishes (the agent check). No
  inbound port has to be open unless you publish the interface (section 8).
- **Docker** (Engine 25 or newer, Compose 2.24 or newer) for the PostgreSQL record, the setup with automatic updates
  (section 6) and the optional dashboards; **Python 3.12 and [uv](https://docs.astral.sh/uv/)** for the tools and the
  systemd setup.
- **A reliable clock** (NTP): days are UTC days.

## 2. Install

```bash
git clone https://github.com/kokoahdotcom/kokoah-subnet
cd kokoah-subnet
uv sync                         # installs the exact versions from uv.lock
scripts/check.sh                # optional: lint, types, the offline tests and the checks below, as CI runs them
uv run kokoah-subnet verify     # optional: the specification's numerical checks
```

## 3. Wallet and registration

```bash
uv run btcli wallet create -w validator -H default                      # on a secure machine
uv run btcli tx burned-register --netuid 39 -w validator -H default --network finney
uv run btcli stake add --help                                           # stake to reach a validator permit
```

The server needs **only the hotkey**: copy `~/.bittensor/wallets/validator/hotkeys/default` (and the coldkey's
*public* file, `coldkeypub.txt`) to the server, and keep the coldkey itself offline. Setting weights and reading the
chain use the hotkey alone.

## 4. The record (database)

Every validator keeps a complete record of what it read and decided: every fill and why it counted or not, every
miner's figures with the parts behind them, every account value point, every agent check, every weight submission.
The tables are described in the [record guide](database.md).

```bash
scripts/db.sh start      # PostgreSQL in Docker on 127.0.0.1:48110; writes the URLs to ~/.local/share/kokoah/subnet-db.env
set -a; . ~/.local/share/kokoah/subnet-db.env; set +a     # exports KOKOAH_SUBNET_DB_URL for the commands below
```

The env file holds two connections: `KOKOAH_SUBNET_DB_URL` for the validator, which writes the record, and
`KOKOAH_SUBNET_DB_READER_URL`, a read-only role for the interface, the health check and the dashboards, which only
read it. Without a database URL the validator uses a SQLite file in its data directory, which is fine for trials.

## 5. Configuration

`kokoah-subnet validator run` takes its settings as options:

| Option | Value | Notes |
|---|---|---|
| `--network` | `finney` | The Bittensor network. |
| `--netuid` | `39` | The subnet. |
| `--builder` | `0x43ccc0618e4358494f87a4b8699230203dc4ab67` | Kokoah's builder address: whose builder fills are scored. |
| `--burn-hotkey` | optional, unset by default | The subnet's burn hotkey. A day on which no trader has any weight sends the traders' part to it (all of it when no swap miner earned either); unset, to the owner hotkey. Every validator uses the same setting. |
| `--agent-service` | `https://api.kokoah.com/miners` | The subnet's service: the released agent keys and the unlinks signed by linked addresses. Without it, no account counts as a verified agent and no unlink is applied. |
| `--data-dir` | a directory | Cached builder files and local state. |
| `--db-url` | default `$KOKOAH_SUBNET_DB_URL` | The record; SQLite in `--data-dir` when unset. A record serves one subnet: the validator refuses one made on another network or netuid. |
| `--wallet`, `--wallet-hotkey`, `--wallet-path` | your wallet | The validator's hotkey. |
| `--start-day` | `YYYY-MM-DD` | The first day this validator scores (section 10); default: the one its record remembers, else yesterday. |
| `--hl-info-url` | default Hyperliquid's public API | Point it at your own Hyperliquid node or endpoint to avoid public rate limits. |
| `--hl-budget` | default `1000` | Request weight a minute the validator uses on Hyperliquid (it allows 1,200 per IP address), counted as the exchange counts it, including the extra weight for the fills and candles a response returns. Lower it when other validators or services share the address, so that each stays inside the limit. |
| `--tao-usd-fallback` | a price | TAO/USD used only if the exchange lists no TAO perpetual. |
| `--poll-seconds` | default `60` | How often the loop wakes up. |
| `--watch` | | Score and record every day, never submit weights: to follow the subnet before or without a permit. |
| `--swap-deployment` | default `$KOKOAH_SWAP_DEPLOYMENT`, unset | Test networks only: a Kokoah Swap deployment file to read instead of the release's (spec §17); refused on `finney`, where the release carries the deployment every validator uses. |
| `--swap-from` | test networks only | Switch the swap track on from this day, to test it; refused on `finney`, where a release switches it on. |

## 6. Run

**One pass**, to check the configuration: score the oldest pending day, submit weights, exit.

```bash
uv run kokoah-subnet validator run --network finney --netuid 39 \
    --builder 0x43ccc0618e4358494f87a4b8699230203dc4ab67 \
    --agent-service https://api.kokoah.com/miners \
    --data-dir ~/kokoah-subnet-data --wallet validator --wallet-hotkey default \
    --start-day <YYYY-MM-DD> --once
```

**As a service.** On a server, the validator, its interface and its health check run as a dedicated user, either
in Docker with **automatic updates** (recommended: every validator then runs the newest release within minutes of it
being published) or with systemd, updated by hand. Both use the same files: settings in `/etc/kokoah-subnet`, data
and the hotkey in `/var/lib/kokoah-subnet`, and the record of section 4.

**In one command, with automatic updates.** Stop a validator you started by hand, then, from the repository:

```bash
sudo deploy/validator/setup.sh --wallet validator --hotkey default    # your wallet's and hotkey's names
```

It does all of the steps below for the Docker setup: it makes the `kokoah-subnet` user, copies the hotkey and the
coldkey's public file (never the coldkey) from `~/.bittensor/wallets` of the user running sudo (`--wallet-path` for
another folder), starts the record of section 4 (keeping one that `scripts/db.sh` made before, as you or with sudo,
with its passwords, and checking that both logins work as the validator makes them), writes the settings and `/opt/kokoah-subnet/docker/.env`, installs the daily backup
(section 9, with systemd), then runs `install.sh`. `--interface` also starts the public interface (section 8). Run
again, it keeps what is there and adds `--interface` if asked; it refuses another wallet or hotkey than the kept
settings run (change `/etc/kokoah-subnet/validator-main.env` for that). On a host of the systemd setup it uses that
setup's hotkey copy, settings file and record. The record's URLs are then in `/etc/kokoah-subnet/db.env`: give that
file to `scripts/db.sh` and `scripts/dashboard.sh` (`sudo KOKOAH_SUBNET_DB_ENV=/etc/kokoah-subnet/db.env
scripts/db.sh psql`; `scripts/db.sh check` tests both logins). `db.sh` never makes new passwords for a record that
exists, nor while Docker refuses the user: it stops and says so, and a passwords file that does not log in changes
nothing.

Step by step, first the user, the hotkey and the settings (both ways):

```bash
sudo useradd --system --home-dir /var/lib/kokoah-subnet --create-home --shell /usr/sbin/nologin kokoah-subnet

# data and the hotkey only (never the coldkey): the wallet's hotkey file and its coldkeypub.txt
sudo install -d -o kokoah-subnet -g kokoah-subnet -m 700 /var/lib/kokoah-subnet/data \
    /var/lib/kokoah-subnet/wallets/validator/hotkeys
sudo install -o kokoah-subnet -g kokoah-subnet -m 600 ~/.bittensor/wallets/validator/hotkeys/default \
    /var/lib/kokoah-subnet/wallets/validator/hotkeys/default
sudo install -o kokoah-subnet -g kokoah-subnet -m 600 ~/.bittensor/wallets/validator/coldkeypub.txt \
    /var/lib/kokoah-subnet/wallets/validator/coldkeypub.txt

# settings (readable by the service's group only) and logs
sudo install -d -m 755 /etc/kokoah-subnet && sudo install -d -g kokoah-subnet -m 775 /var/log/kokoah-subnet
sudo install -g kokoah-subnet -m 640 ~/.local/share/kokoah/subnet-db.env /etc/kokoah-subnet/db.env
grep '^KOKOAH_SUBNET_DB_READER_URL=' ~/.local/share/kokoah/subnet-db.env \
    | sudo install -g kokoah-subnet -m 640 /dev/stdin /etc/kokoah-subnet/db-reader.env
echo 'KOKOAH_SUBNET_ARGS=--network finney --netuid 39 --builder 0x43ccc0618e4358494f87a4b8699230203dc4ab67 --agent-service https://api.kokoah.com/miners --data-dir /var/lib/kokoah-subnet/data --wallet validator --wallet-hotkey default --wallet-path /var/lib/kokoah-subnet/wallets --start-day <YYYY-MM-DD>' \
    | sudo install -g kokoah-subnet -m 640 /dev/stdin /etc/kokoah-subnet/validator-main.env

# the daily backup of the record (section 9), the same both ways
sudo install -d -m 755 /opt/kokoah-subnet/scripts && sudo install -m 755 scripts/db.sh scripts/backup.sh /opt/kokoah-subnet/scripts/
sudo cp deploy/systemd/kokoah-subnet-backup.* /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now kokoah-subnet-backup.timer
```

**With automatic updates (Docker).** The image `kokoahdotcom/kokoah-subnet` holds the validator, its interface, its
health check and an updater (`deploy/validator/`). The host's settings go in `/opt/kokoah-subnet/docker/.env`
(`KOKOAH_VALIDATOR_ENV` names the settings file above: `validator-<name>.env`); then `install.sh`, run from the
repository, checks the published image's signature and starts everything:

```bash
sudo install -d -m 755 /opt/kokoah-subnet/docker
printf 'KOKOAH_UID=%s\nKOKOAH_GID=%s\nKOKOAH_VALIDATOR_ENV=validator-main.env\n' \
    "$(id -u kokoah-subnet)" "$(id -g kokoah-subnet)" | sudo install -m 644 /dev/stdin /opt/kokoah-subnet/docker/.env
echo 'COMPOSE_PROFILES=interface' | sudo tee -a /opt/kokoah-subnet/docker/.env    # optional: the interface (section 8)
sudo deploy/validator/install.sh
```

The containers are `kokoah-subnet-validator`, `kokoah-subnet-check`, `kokoah-subnet-api` (with the interface) and
`kokoah-subnet-updater`; `docker logs -f kokoah-subnet-validator` follows the validator. Each runs as the
`kokoah-subnet` user (the updater as root, for Docker's socket) on a read-only system with no extra privileges and
a memory cap, and sees only the files it needs: the hotkey reaches the validator alone, read-only. The compose file
and the settings are read by root (`sudo docker compose --project-directory /opt/kokoah-subnet/docker ps`). Section
11 says how the updates work.

**With systemd, updated by hand.** The unit files in `deploy/systemd/` (described in its README) run the release
installed in `/opt` with systemd's sandboxing; section 11 has the update steps.

```bash
# in the repository; Python goes under /opt too, so the service user can run it
sudo UV_PYTHON_INSTALL_DIR=/opt/kokoah-subnet/python UV_PROJECT_ENVIRONMENT=/opt/kokoah-subnet/venv \
    uv sync --frozen --no-dev --no-editable --reinstall-package kokoah-subnet --python 3.12 --python-preference only-managed
sudo chmod -R a+rX /opt/kokoah-subnet

sudo cp deploy/systemd/kokoah-subnet-validator@.service deploy/systemd/kokoah-subnet-api.service \
        deploy/systemd/kokoah-subnet-check.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kokoah-subnet-validator@main kokoah-subnet-api kokoah-subnet-check.timer
```

Logs go to `/var/log/kokoah-subnet/validator-main.log`. Run one of the two, never both: one validator writes the
record. Restarts are safe at any time: scoring resumes with the oldest unscored day, and a re-scored day starts from
the state as it was before that day.

## 7. What a validator does each day

All times are UTC.

1. **After midnight**, the previous day becomes pending.
2. **The exchange's daily builder file** (fills carrying Kokoah's builder code) is published within hours. The
   validator fetches it, records its hash and compares it with the hash the operator commits on chain. The exchange
   writes no file for a day without Kokoah fills: when the file is still missing 8 hours after the day and no miner's
   own history shows a builder fee that day, the day is scored then (a note in the record). Otherwise the validator
   waits up to 12 hours; after that it scores the day from the miners' own histories alone and records why (an
   error, shown by `validator check`). **From 2026-12-03 (spec 7.2)** the file is not waited for: every day is
   scored at 01:00 UTC from the miners' own histories, each fill proven from the account's order transactions the
   validator recorded through the day (below). The file is still fetched after 06:00 for the day and the two before
   it, and each of its fills of a linked account that the day did not count is recorded as an error
   (`file check`), for the operator to look into; the scored day stands.
3. **The data plane.** For every linked account: its own fill history (the primary source, merged with the file;
   a fill seen only in the history counts once its order is confirmed as a Kokoah order from the account's own
   signed transactions), its recorded account values (the daily average, recorded; no floor from 2026-11-27), flows and positions, and the
   accounts linked to it (to name counterparties and detect self-dealing). Every bound account's link and every
   agent machine are checked, and the unlinks the addresses signed are read from the subnet's service (each
   signature is checked; every unlink seen is kept).
   **The recorder** (all day, from spec 7.2): the validator reads every linked account's latest transactions on the
   exchange's explorer (it lists the latest 300) every 1 to 5 minutes, faster the busier the account, and keeps its
   order transactions (`explorer_txs`: only what the proof reads of each, up to 30,000 orders per account and UTC
   day), so a day's fills can be traced back to orders placed with Kokoah's builder.
   An account that made more transactions between two reads than the explorer lists leaves a gap
   (`recording_gaps`, and an error in the log), and so does an account past the daily 30,000 for the rest of that
   day; the validator then reads the account's open orders, and the orders
   that were open by then need a stricter proof. The recorder runs beside the loop and never holds up the weights,
   and forgets what is older than 45 days. A validator records from the moment it runs, so keep it running: a
   validator down for a while during heavy trading may count less of a busy account's day than the others.
4. **Scoring.** Eligibility, fee credit, skill, the entry test, agent verification, the swap pool and the two
   trading rewards, exactly as the specification states. The day's artifact (every miner's figures) is stored.

   **The swap track** (spec §17, from the day after its start day). Each day also pays the day before's swaps, at the
   day's usual hour. The validator fetches Kokoah Swap's list of that swap day's trades and the miners' signed
   additions from the subnet's service, and checks every entry on the chains: receipts and blocks from each chain's
   free public endpoints (Ethereum, Base, Arbitrum, BNB Chain, Tron and Bittensor's EVM, with fallbacks, paced and
   retried), the feeds' recorded rounds for coin prices, and, on Bittensor only, the pool and the chain's TAO/USD at
   past blocks (an archive endpoint). The endpoints, contracts, scored coins and feeds are in the release
   (`src/kokoah_subnet/validator/swap_deployments.json`), the same for every validator. It starts these checks 3
   hours after the swap day ends and goes over them every half hour (`swaps read ahead` in the log: the day's
   entries, how many are kept and how many could not be read), kept in memory: at scoring only the rest is read, and
   after a restart they are simply made again. Nothing of it is waited for long: a list or additions not published
   yet are noted; an unreachable list or service (after three tries), an entry that cannot be read (after one more
   try at the end), entries left after the swap side's hour, anything else that fails on the swap side, or the swap
   day's own alpha price samples (tried three times) and TAO candles missing (then the swap pool pays nothing) are
   recorded as `swap` errors, and the day is scored with what could be read. The subnet's seats at the swap day's
   last block are read from the validator's own node; if that read fails the day waits, as for the traders' reads.
   The swap day's alpha price is sampled from that node up to 49 hours back: a node that keeps less state pays no
   swap pool that day (recorded), so give the validator a node that keeps at least two days of state, or an archive
   node. A validator whose `--network` is an endpoint URL finds its network (and so the release's deployment) by the
   node's genesis block. The day's artifact has a `swap` section: the swap day, every entry, its checks and score,
   and the swap pool.
5. **Weights.** Submitted every tempo (360 blocks, about 72 minutes) from the latest scored day, also while a long
   scoring pass runs: scoring runs beside the loop, on a connection of its own. The SDK follows the subnet's
   settings, including commit-reveal.

A failed read of a miner's recorded account values, a fill history, the explorer, a linked account, the minute
candles, the unlinks or the time of a link's join block fails that day's scoring, and the validator retries within the
hour, until 12 hours after the day ends, and never sooner than 3 hours after its first attempt at the day; the days of
a backlog share the first one's window, so a validator back from an outage retries for 3 hours in all (a day it had
already started gets a new window once on its return). After that the day is scored and only what needed the failed
read is lost: without the recorded account values the account's average and return are unknown that day (unless
points an earlier read stored cover the whole day; before 2026-11-27 it was then not eligible), and fills that needed a failed read go uncounted (without a coin's candles or the fill
history, also the day's return); without a join block's time, the join day is estimated at 12 seconds a block, which
is never earlier than the real one. The candles of a coin the exchange does not list, or of a day older than the
exchange keeps (about three and a half days), are settled at once the same way. Other reads (positions, fee rates,
stake) fall back. Every failure is recorded.

## 8. The public interface

`kokoah-subnet validator serve` (the `kokoah-subnet-api` container with `COMPOSE_PROFILES=interface`, or unit)
serves the record read-only on `127.0.0.1:48100` (`KOKOAH_API_PORT` in Docker's `.env` changes the port):

| Path | Content |
|---|---|
| `/` | The leaderboard page |
| `/summary` | Headline figures: the scored days' planned allocations (`planned_alpha`, `planned_usd`; also `paid_alpha`, `paid_usd`) and what the chain actually paid the miners (`earned_alpha`, `earned_usd`) |
| `/health` | Liveness and the latest scored day |
| `/days`, `/days/latest`, `/days/<YYYY-MM-DD>` | The daily artifacts: every miner's figures |
| `/bindings` | The accepted links between hotkeys and accounts |
| `/leaderboard` | Ranks and pay, with each account's record (90-day return, worst drop, losing days, verified agent days): the latest scored day's planned allocation (`planned_alpha`, also `pay_alpha`) and what the chain paid the hotkey that UTC day (`earned_alpha`), and both over all days (`total_planned_alpha`, also `total_pay_alpha`; `total_earned_alpha`) |
| `/accounts/<0x address>` | One account's whole record: every stored day with its return, the growth curve and the scored figures, each day's planned and earned alpha, and both in total |

Earned is what the chain actually paid, from the metagraph this validator records once per epoch of the chain (when
the chain's last epoch block changes): each epoch's emission of the hotkey, summed by the UTC day of that block (at
12 s a block) in `earned_days`. A scored day's planned allocation is paid over the following tempos, and only in
proportion to the stake of the validators that set those weights, so the two differ; epochs this validator did not
record (while it was down) are missing from earned. Epochs recorded before earned was kept per epoch count as
they were read: once per tempo window, by the UTC day of the read.

To publish it, put it behind a reverse proxy with TLS; `deploy/nginx/kokoah-subnet.conf` is a template with a
request limit. Publishing lets miners and other validators compare figures with yours.

## 9. Monitoring, alerts and backups

- **Health check.** `uv run kokoah-subnet validator check` prints the latest scored day, the last weights, the last
  epoch, errors in the last 24 hours (routine notes are counted apart and are no problem) and the builder-earnings
  check, and exits 1 on a problem. The
  `kokoah-subnet-check` container (or `kokoah-subnet-check.timer`) runs it hourly and posts to a webhook only when
  something is wrong: put
  `KOKOAH_SUBNET_ALERT_WEBHOOK=<Discord or Slack webhook URL>` in `/etc/kokoah-subnet/alert.env`. A run that finds a
  problem also leaves the unit failed, so `systemctl --failed` and any monitor of systemd units show it; a webhook
  that refuses the report is noted in `/var/log/kokoah-subnet/check.log` (in Docker, `docker logs kokoah-subnet-check`;
  a check by hand there: `sudo docker exec kokoah-subnet-check kokoah-subnet validator check`).
- **The earnings check.** The builder fees credited to miners must never exceed what Hyperliquid reports the builder
  has earned; the health check alarms if they do.
- **Dashboards.** `scripts/dashboard.sh start` runs Grafana on `127.0.0.1:48120` with the record as its data source
  (through the read-only role) and the dashboards in `dashboards/`.
- **Backups.** `kokoah-subnet-backup.timer` dumps the record daily (14 kept) to `/var/backups/kokoah-subnet/`;
  `scripts/db.sh backup <file>` does it by hand. On a host that also runs the agent service, put
  `KOKOAH_SUBNET_AGENT_DATA=<its data directory>` in `/etc/kokoah-subnet/backup.env`: its database and the stored
  agent code are then backed up too, and a wrong path fails the backup instead of skipping them.

## 10. Choosing the start day

Set `--start-day` to a day within the last three days: the exchange keeps minute prices for about three and a half
days, and on a day scored later this validator's record counts none of the builder fills (perpetual, and spot from
2026-11-27) and knows no
day's return (no skill credit that day). The same holds after an outage, so keep the validator running and let it
catch up within three days. From the start day on, the validator scores every day in order and builds its record
day by day; each account's earlier daily values are backfilled from the exchange when the account is first scored
(they show on the account's record; the skill test reads only the days after its link).

## 11. Upgrades

**Automatic (Docker).** Every change to main that reaches the validator is checked, built and signed by the
repository's release workflow (`.github/workflows/release.yml`) and published as `kokoahdotcom/kokoah-subnet:latest`,
also tagged with its commit and its mechanism version (`spec-<version>`). The updater looks at that tag every five
minutes (a request Docker Hub does not count as a pull). For a new image it:

1. checks the signature: made by exactly that workflow on `main`, as GitHub certifies through Sigstore (cosign), and
   for this image. A leaked Docker Hub login can publish an image, but no updater installs it. An image whose build
   number (the workflow run, inside the signature) is below the installed one's is refused too, so an older release
   cannot be put back;
2. downloads it by its digest and checks it on this host: its compose file must work here (`docker compose config`),
   it must say which schema version it brings the record to and whether it can be rolled back (below), and its own
   updater must run here (a dry run, as the updater service runs, that reads the host, checks the compose file with
   its own compose and the release's signature, and changes nothing). If any of this fails, nothing changes and the
   release waits an hour;
3. tags it `kokoah-subnet:current` (the release running well until then stays as `kokoah-subnet:previous`), installs
   its compose file, and starts the new validator, which must bring the record to the release's schema version (it
   migrates it) within two hours and then run two minutes without a restart. A validator that stops or restarts
   fails at once, without waiting out the two hours;
4. records the release in `release.json` (with its schema version and rollback floor, so the release before's image
   is never needed again), starts the health check and the interface, removes older images (keeping `current` and
   `previous`) and restarts itself with the new release.

A validator of a new release that fails at step 3 is **rolled back**: the release before comes back with its own
compose file and everything restarts. If the release before then runs, the new one is held back from this host in
`refused.json`, for six hours and twice as long at each new failure, up to a week (a passing problem of the host would
otherwise keep a good release out for good); if neither runs, the host is the problem and the new one is tried again
an hour later. The record stays as the new release left it. Releases only add to it, so the release before reads it;
a release whose migration does more says so (`ROLLBACK_FLOOR` in `src/kokoah_subnet/validator/migrations.py`), and
once its validator has run and the record has gone through that step, it is never rolled back onto older code: it
stays, its validator running, until a fixed release follows. A record still below that step is read again with the
new validator stopped, so it cannot cross it meanwhile; a record that cannot be read (its database not up yet) never
decides: the choice waits for a later look. A validator that was never created never ran, so its release goes back
without a look at the record.

Every look first makes sure the host runs the release in `release.json`: an install or a rollback cut short (a
reboot, Docker restarting) is put right at the next look, and so is an updater that did not restart itself. An install
cut short is noted in `installing.json` while it lasts, so the same rule holds there: a release whose record moved
past what the release before reads is kept, not rolled back. A repair that fails, or cannot even be tried, is tried
again an hour later, and meanwhile the look goes on to the published release, so a fixed release still installs.
Docker not answering is never taken as a verdict on a release.

The updater's log says what it installed, held back or rolled back: `sudo docker logs kokoah-subnet-updater`. To try
a held-back release again sooner, remove its entry from `/opt/kokoah-subnet/docker/refused.json`. To hold updates,
stop the updater (`sudo docker stop kokoah-subnet-updater`; it stays stopped until `sudo docker start
kokoah-subnet-updater` or `install.sh`, which first put the recorded release back and then install the newest). A
release that needs a step on the host as well (such as a new database role) says so in its announcement, and its
compose file check keeps it from installing until the step is done when the file depends on it.

**By hand (systemd).**

```bash
git pull
scripts/db.sh start      # already running: only makes sure the read-only role and its URL exist
grep '^KOKOAH_SUBNET_DB_READER_URL=' ~/.local/share/kokoah/subnet-db.env \
    | sudo install -g kokoah-subnet -m 640 /dev/stdin /etc/kokoah-subnet/db-reader.env
sudo UV_PYTHON_INSTALL_DIR=/opt/kokoah-subnet/python UV_PROJECT_ENVIRONMENT=/opt/kokoah-subnet/venv \
    uv sync --frozen --no-dev --no-editable --reinstall-package kokoah-subnet --python 3.12 --python-preference only-managed
sudo install -m 755 scripts/db.sh scripts/backup.sh /opt/kokoah-subnet/scripts/
sudo chmod -R a+rX /opt/kokoah-subnet
sudo cp deploy/systemd/kokoah-subnet-validator@.service deploy/systemd/kokoah-subnet-api.service \
        deploy/systemd/kokoah-subnet-check.* deploy/systemd/kokoah-subnet-backup.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart 'kokoah-subnet-validator@*' kokoah-subnet-api
```

`--reinstall-package` makes the sync install the pulled code even when the package's version number is unchanged.
The scripts and unit files are copied again, so changes to them take effect too.

**Moving from systemd to Docker.** Stop and disable the systemd services (your instance's name in place of `main`):
`sudo systemctl disable --now kokoah-subnet-validator@main kokoah-subnet-api kokoah-subnet-check.timer`. Then run
`sudo deploy/validator/setup.sh` from the repository, or the Docker part of section 6 by hand (the `.env` file, then
`install.sh`): the settings, the data and the record stay as they are. `install.sh` refuses to start while a systemd validator, interface or check runs, restarts
or is enabled, and prints the command that stops them. Run again later, it never installs a release older than the
one recorded unless given `--allow-older`, and never one whose code cannot work with the record as it is now.

- **Parameter changes** are versioned in the code and published in every daily artifact as the mechanism's version.
  Such a change reaches main by the day it takes effect, so every updater installs it in time; with systemd, nothing
  changes until you update.
- **New agent harness images** become valid only when their digest is added to the approved list in the code
  (`src/kokoah_subnet/agent/images.py`), so they arrive with an update. Each approved image is a reproducible build:
  `deploy/agent/build.sh <commit>` rebuilds it and prints the same digest.

## 12. Security

- The server holds **only the hotkey**; keep the coldkey offline.
- The services run as their own user, in Docker on a read-only system without privileges (`deploy/validator/`)
  or in systemd's sandbox (`deploy/systemd/`), with a memory cap.
- The updater holds Docker's socket, which is root's, and reads `/etc/kokoah-subnet`; it installs only images signed
  by the release workflow on main (section 11). Keep keys other than the validator's hotkey off a host that runs it.
- The validator **never holds Hyperliquid keys** and never writes to the exchange.
- The record and the interface are local by default; publish the interface only through a reverse proxy.
- Keep the server patched. With systemd, keep the repository on a commit you have reviewed.

## 13. Troubleshooting

| Symptom | What to check |
|---|---|
| Weights are not accepted | The hotkey needs a validator permit (enough stake); the chain also limits how often weights can be set. |
| A day stays pending | Before 2026-12-03: the builder file is late, for 8 hours on any day, and up to 12 when a miner's history shows builder fees; then the day is scored from the histories. From 2026-12-03 a day is scored at 01:00 UTC; a failed read retries within the hour. Check the log and `validator check`. |
| `recorder` or `file check` errors | A recording gap (the validator was down or slow while an account traded fast) or a file fill the day did not count: compare the day with another validator's `/days/<day>`. |
| Errors about the exchange's API | Public rate limits or an outage; the day is retried within the hour. A dedicated endpoint (`--hl-info-url`) avoids rate limits. |
| "no TAO perpetual" | Pass `--tao-usd-fallback <price>`. |
| No verified agents | `--agent-service https://api.kokoah.com/miners` must be set and reachable. |
| Different figures from another validator | Compare the `/days/<day>` artifacts, and check that both run the same release. |
| The updater says `no signature of the release workflow` or `refused` | The published tag names an image the release workflow did not sign, or an older one; nothing was installed and the validator keeps running. Tell the subnet team. |
| The exchange's history itself was unavailable for a whole day | The operator announces it; close the day with `uv run kokoah-subnet validator skip-day --day YYYY-MM-DD --burn-hotkey <ss58>`, passing the hotkey the announcement names (the owner hotkey when no burn hotkey is published). Days are scored and closed in order only: the day must be the one after the latest scored day. Skipping a day also drops the swap pay of the day before it, which that day would have paid (spec §17). |

"""`kokoah-subnet`: the project's command line."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from kokoah_subnet import __version__
from kokoah_subnet.chain import NETWORKS, chain_info


def _address(value: str) -> str:
    """An address option: 0x and 40 hex characters, its checksum right when written in mixed case; lowercase."""
    from kokoah_subnet.agent.keystore import checked_address

    try:
        return checked_address(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kokoah-subnet", description="Kokoah's Bittensor subnet tools.")
    parser.add_argument("--version", action="version", version=f"kokoah-subnet {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    info = sub.add_parser("info", help="read block height, block mode, subnet count and the registration cost")
    info.add_argument("--network", default="local", help=f"one of {', '.join(NETWORKS)} or a ws:// endpoint")
    info.add_argument("--json", action="store_true", help="print JSON")

    score = sub.add_parser("score-day", help="score one day offline from a builder fills file and miner inputs")
    score.add_argument("--fills", required=True, type=Path, help="builder fills file (.csv or .csv.lz4)")
    score.add_argument("--miners", required=True, type=Path, help="JSON list of miner inputs")
    score.add_argument("--state", type=Path, help="per-miner state JSON (read, then written back)")
    score.add_argument("--price-usd", required=True, type=float, help="the day's mean alpha price in USD")
    score.add_argument("--day-index", required=True, type=int, help="scoring day index (days since the subnet start)")
    score.add_argument(
        "--burn-hotkey", default="burn", help="hotkey that receives a day on which no miner has any weight"
    )
    score.add_argument("--out", type=Path, help="write the day's result JSON here (default: stdout)")

    verify = sub.add_parser("verify", help="run the mechanism's numerical verification")
    verify.set_defaults(command="verify")

    miner = sub.add_parser("miner", help="bind a Hyperliquid address to a hotkey, or show the bindings")
    msub = miner.add_subparsers(dest="miner_command", required=True)
    message = msub.add_parser("message", help="print the exact text the Hyperliquid address must sign")
    message.add_argument("--netuid", required=True, type=int)
    message.add_argument("--hotkey", required=True, help="the hotkey's ss58 address")
    message.add_argument("--address", required=True, type=_address, help="the Hyperliquid (EVM) address")
    bind = msub.add_parser("bind", help="publish the binding as the hotkey's on-chain commitment")
    bind.add_argument("--netuid", required=True, type=int)
    bind.add_argument("--address", required=True, type=_address)
    bind.add_argument("--signature", required=True, help="0x-hex EIP-191 signature of the message by the address")
    bind.add_argument("--previous-address", type=_address, help="on a migration: the address the records come from")
    bind.add_argument("--previous-signature", help="its signature of the same message")
    bind.add_argument("--network", default="local")
    bind.add_argument("--wallet", required=True, help="wallet name")
    bind.add_argument("--wallet-hotkey", default="default")
    bind.add_argument("--wallet-path", default=None)
    show = msub.add_parser("show", help="list the bindings published on a subnet and whether they verify")
    show.add_argument("--netuid", required=True, type=int)
    show.add_argument("--network", default="local")
    for name, text in (
        ("unlink-message", "print the text a linked address signs to end its link (from the subnet's service)"),
        ("unlink", "send the address's signed unlink to the subnet's service"),
    ):
        u = msub.add_parser(name, help=text)
        u.add_argument("--service", default="https://api.kokoah.com/miners", help="the subnet's service")
        u.add_argument("--hotkey", required=True, help="the linked hotkey's ss58 address")
        u.add_argument("--address", required=True, type=_address, help="the linked Hyperliquid address")
        if name == "unlink":
            u.add_argument("--time-ms", required=True, type=int, help="the time printed with the message")
            u.add_argument("--signature", required=True, help="0x-hex EIP-191 signature of the message by the address")

    agent = sub.add_parser("agent", help="sealed-machine agents: package, submit, bind, sign, run the owner service")
    asub = agent.add_subparsers(dest="agent_command", required=True)
    apack = asub.add_parser(
        "package", help="zip an agent directory (needs entry.py), encrypted so only your sealed machine can read it"
    )
    apack.add_argument("directory", type=Path)
    apack.add_argument("--out", type=Path, required=True)
    apack.add_argument(
        "--public", action="store_true", help="publish the code unencrypted: anyone can download and copy it"
    )
    asubmit = asub.add_parser("submit", help="submit a bundle to the owner's agent service, signed by the hotkey")
    asubmit.add_argument("--service", required=True)
    asubmit.add_argument("--bundle", type=Path, required=True)
    asubmit.add_argument("--wallet", required=True)
    asubmit.add_argument("--wallet-hotkey", default="default")
    asubmit.add_argument("--wallet-path", default=None)
    abind = asub.add_parser("bind", help="publish the sealed machine's account and code fingerprint as the binding")
    abind.add_argument("--netuid", required=True, type=int)
    abind.add_argument("--endpoint", required=True, help="the machine's public address, http://host:port")
    abind.add_argument("--network", default="local")
    abind.add_argument("--wallet", required=True)
    abind.add_argument("--wallet-hotkey", default="default")
    abind.add_argument("--wallet-path", default=None)
    amsg = asub.add_parser("message", help="print the text the miner's own address signs (withdraw, stop, release)")
    amsg.add_argument("kind", choices=["withdraw", "stop", "release"])
    amsg.add_argument("--account", required=True, type=_address, help="the agent account address")
    amsg.add_argument("--amount", default="", help="withdraw (required): the USDC amount, for example 100 or 25.5")
    arel = asub.add_parser(
        "release", help="take the account key out of the service (ends the agent bonus for the account, for good)"
    )
    arel.add_argument("--service", required=True)
    arel.add_argument("--account", required=True, type=_address)
    arel.add_argument("--time-ms", required=True, type=int, help="from `agent message release`")
    arel.add_argument("--signature", required=True, help="the master address's signature of that message")
    arel_secret = arel.add_mutually_exclusive_group(required=True)
    arel_secret.add_argument(
        "--secret-file", type=Path, help="the file `agent secret` wrote (the secret given at start)"
    )
    arel_secret.add_argument(
        "--master",
        type=_address,
        help="your master address: asks for the password the secret was made from (`agent secret`)",
    )
    arel.add_argument("--out", required=True, type=Path, help="where to write the private key (created, mode 600)")
    asec = asub.add_parser(
        "secret",
        help="make the secret for a sealed machine: from a strong password (checked) or at random (--generate)",
    )
    asec.add_argument(
        "--master", required=True, type=_address, help="your own Hyperliquid address (the machine's master)"
    )
    asec.add_argument("--out", required=True, type=Path, help="where to write the secret (created, mode 600)")
    asec.add_argument("--generate", action="store_true", help="a random secret instead of one made from a password")
    asec.add_argument("--hotkey", default="", help="your hotkey, so the password check refuses passwords built on it")
    asec.add_argument("--password-stdin", action="store_true", help="read the password from stdin (scripts)")
    aauth = asub.add_parser(
        "authorize", help="sign the start permission for one sealed machine with your hotkey (one per machine start)"
    )
    aauth.add_argument("--netuid", required=True, type=int)
    aauth.add_argument(
        "--master", required=True, type=_address, help="your own Hyperliquid address (the machine's master)"
    )
    aauth.add_argument("--submission", required=True, help="the submission id the machine runs")
    aauth.add_argument("--out", required=True, type=Path, help="where to write the permission (created)")
    aauth.add_argument("--wallet", required=True)
    aauth.add_argument("--wallet-hotkey", default="default")
    aauth.add_argument("--wallet-path", default=None)
    akey = asub.add_parser("service-key", help="owner: create the agent service's own encryption key (once)")
    akey.add_argument("--out", required=True, type=Path, help="the key file (created, mode 600); keep a copy offline")
    aserv = asub.add_parser("service", help="run the owner's agent service")
    aserv.add_argument("--data-dir", type=Path, required=True)
    aserv.add_argument(
        "--db-url",
        default=os.environ.get("KOKOAH_SUBNET_AGENT_DB_URL", ""),
        help="the service's database (SQLAlchemy URL); default $KOKOAH_SUBNET_AGENT_DB_URL, else SQLite in --data-dir",
    )
    aserv.add_argument("--host", default="127.0.0.1")
    aserv.add_argument("--port", type=int, default=48130)
    aserv.add_argument(
        "--netuid", type=int, required=True, help="accept submissions and keys only from hotkeys registered here"
    )
    aserv.add_argument("--network", default="finney", help="the chain to read registrations from")
    aserv.add_argument(
        "--wrap-key-file",
        type=Path,
        default=None,
        help="the service's own key (`agent service-key`): a second encryption over every stored key copy",
    )
    aserv.add_argument(
        "--dev-accept-any-machine",
        action="store_true",
        help="local development only: accept keys from machines without checking their attestation",
    )
    aserv.add_argument(
        "--image",
        action="append",
        default=[],
        help="also accept this harness image digest (sha256:...), to test a build before its release; repeatable",
    )

    validator = sub.add_parser("validator", help="run the validator loop or serve its published results")
    vsub = validator.add_subparsers(dest="validator_command", required=True)
    vrun = vsub.add_parser("run", help="score completed days and keep the weights set (Ctrl-C to stop)")
    vrun.add_argument("--network", default="local")
    vrun.add_argument("--netuid", required=True, type=int)
    vrun.add_argument("--builder", required=True, help="the builder address whose daily fill file is scored")
    vrun.add_argument(
        "--burn-hotkey",
        default="",
        help="registered hotkey (own coldkey) that receives a day on which no miner has any weight; without one, "
        "such a day goes to the owner hotkey",
    )
    vrun.add_argument("--data-dir", required=True, type=Path)
    vrun.add_argument(
        "--db-url",
        default=None,
        help="the record (SQLAlchemy URL); default $KOKOAH_SUBNET_DB_URL, else SQLite in --data-dir",
    )
    vrun.add_argument("--wallet", default="validator")
    vrun.add_argument("--wallet-hotkey", default="default")
    vrun.add_argument("--wallet-path", default=None)
    vrun.add_argument(
        "--start-day",
        default="",
        help="the first day scored, YYYY-MM-DD; default: the one the record remembers, else yesterday (UTC)",
    )
    vrun.add_argument("--hl-info-url", default=None)
    vrun.add_argument(
        "--hl-budget",
        type=int,
        default=1000,
        help="Hyperliquid request weight a minute this validator uses (the exchange allows 1,200 per IP address: "
        "lower it when other validators or services share the address)",
    )
    vrun.add_argument("--builder-base-url", default=None)
    vrun.add_argument("--tao-usd-fallback", type=float, default=0.0, help="TAO/USD when no TAO perp is listed")
    vrun.add_argument("--poll-seconds", type=int, default=60)
    vrun.add_argument("--once", action="store_true", help="one pass, then exit")
    vrun.add_argument("--watch", action="store_true", help="score and record every day, never submit weights")
    vrun.add_argument("--day", default=None, help="score this day (YYYY-MM-DD; only the oldest pending day)")
    vrun.add_argument(
        "--agent-service",
        default=os.environ.get("KOKOAH_AGENT_SERVICE", ""),
        help="the owner's agent service URL (its released list); without it no account counts as an agent",
    )
    vrun.add_argument(
        "--swap-deployment",
        default=os.environ.get("KOKOAH_SWAP_DEPLOYMENT", ""),
        help="test networks only: a Kokoah Swap deployment file to read instead of the release's",
    )
    vrun.add_argument(
        "--swap-from",
        default="",
        help="test networks only: switch the swap track on from this day (YYYY-MM-DD); a release does it on mainnet",
    )
    swap = sub.add_parser("swap", help="swap miners: add Kokoah Swap trades a day's list missed")
    swsub = swap.add_subparsers(dest="swap_command", required=True)
    sadd = swsub.add_parser("add", help="send trades the day's list missed, signed by the hotkey (section 17)")
    sadd.add_argument("--service", required=True, help="the subnet's service, e.g. https://api.kokoah.com/miners")
    sadd.add_argument(
        "--day", required=True, help="the UTC day of the trades' outside locks, the ones that paid the fee (YYYY-MM-DD)"
    )
    sadd.add_argument("--trades", type=Path, required=True, help="a JSON list of trades in the daily list's format")
    sadd.add_argument("--wallet", required=True)
    sadd.add_argument("--wallet-hotkey", default="default")
    sadd.add_argument("--wallet-path", default=None)
    owner = sub.add_parser("owner", help="operator tools")
    osub = owner.add_subparsers(dest="owner_command", required=True)
    ocommit = osub.add_parser("commit-file", help="commit the day's builder file hash from the owner hotkey")
    ocommit.add_argument("--netuid", required=True, type=int)
    ocommit.add_argument("--day", required=True, help="YYYY-MM-DD")
    ocommit.add_argument("--file", type=Path, default=None, help="the builder file (.csv.lz4) as downloaded")
    ocommit.add_argument(
        "--builder", default=None, help="download the day's file for this builder address instead of --file"
    )
    ocommit.add_argument("--network", default="local")
    ocommit.add_argument("--wallet", default="owner")
    ocommit.add_argument("--wallet-hotkey", default="default")
    ocommit.add_argument("--wallet-path", default=None)
    oburn = osub.add_parser("burn", help="burn the alpha that the burn hotkey received (signed by its coldkey)")
    oburn.add_argument("--netuid", required=True, type=int)
    oburn.add_argument("--network", default="local")
    oburn.add_argument("--wallet", default="burn", help="the burn hotkey's wallet (its own coldkey)")
    oburn.add_argument("--wallet-hotkey", default="default")
    oburn.add_argument("--wallet-path", default=None)
    oburn.add_argument("--keep-alpha", type=float, default=0.01, help="alpha left on the hotkey (dust)")
    oburn.add_argument("--min-alpha", type=float, default=1.0, help="do nothing below this amount")
    oburn.add_argument("--password-stdin", action="store_true", help="read the coldkey password from stdin")
    oburn.add_argument("--dry-run", action="store_true", help="show what would be burned, submit nothing")
    oburn.add_argument("--db-url", default=None, help="record the burn in the database (default $KOKOAH_SUBNET_DB_URL)")
    vcheck = vsub.add_parser("check", help="health check over the record (exit 1 on a problem)")
    vcheck.add_argument("--data-dir", type=Path, default=None)
    vcheck.add_argument(
        "--db-url", default=None, help="the record; default $KOKOAH_SUBNET_DB_READER_URL, else $KOKOAH_SUBNET_DB_URL"
    )
    vcheck.add_argument(
        "--webhook", default=None, help="post the report to this JSON webhook (default $KOKOAH_SUBNET_ALERT_WEBHOOK)"
    )
    vcheck.add_argument("--only-problems", action="store_true", help="post only when there is a problem")
    vskip = vsub.add_parser(
        "skip-day", help="close a day the exchange never published (announced; every validator must do the same)"
    )
    vskip.add_argument("--day", required=True)
    vskip.add_argument("--data-dir", type=Path, default=None)
    vskip.add_argument("--db-url", default=None)
    vskip.add_argument("--burn-hotkey", required=True)
    vskip.add_argument("--reason", default="builder file never published")
    vserve = vsub.add_parser("serve", help="serve the store over HTTP (read-only)")
    vserve.add_argument("--data-dir", required=True, type=Path)
    vserve.add_argument(
        "--db-url",
        default=None,
        help="the record (SQLAlchemy URL); default $KOKOAH_SUBNET_DB_READER_URL, else $KOKOAH_SUBNET_DB_URL, "
        "else SQLite in --data-dir",
    )
    vserve.add_argument("--host", default="127.0.0.1")
    vserve.add_argument("--port", type=int, default=48100)
    vready = vsub.add_parser(
        "ready", help="exit 0 once the record is at this release's schema version (the container's health check)"
    )
    vready.add_argument("--data-dir", type=Path, default=None, help="the record's SQLite file when no URL is set")
    vready.add_argument(
        "--db-url", default=None, help="the record; default $KOKOAH_SUBNET_DB_URL, else $KOKOAH_SUBNET_DB_READER_URL"
    )
    vupdate = vsub.add_parser("update", help="Docker setup: keep the validator on the newest signed release")
    usub = vupdate.add_subparsers(dest="update_command", required=True)
    for name, text in (
        ("watch", "check for a new signed release every few minutes and install it (the updater service)"),
        ("once", "check once and install a new signed release"),
        ("setup", "first start: install the release this image is (deploy/validator/install.sh)"),
        ("hop", "recreate the updater with the installed release (run by the updater's helper container)"),
        ("probe", "a dry run of this release's updater on the host, before the host switches to it"),
    ):
        u = usub.add_parser(name, help=text)
        u.add_argument("--project-dir", type=Path, default=Path("/opt/kokoah-subnet/docker"))
        if name == "watch":
            u.add_argument("--interval", type=float, default=300, help="seconds between looks at the published tag")
        if name == "setup":
            u.add_argument("--digest", required=True, help="the verified digest install.sh pulled")
            u.add_argument("--allow-older", action="store_true", help="install it even if older than the installed")
        if name == "probe":
            u.add_argument("--digest", default=None, help="the release to check (default: the published one)")
    return parser


def _agent_secret(args: argparse.Namespace) -> int:
    """`agent secret`: the machine secret, from a password that passes the strength check, or at random."""
    from kokoah_subnet.miner_secret import derive_secret, password_problems, random_secret

    if args.generate:
        secret = random_secret()
        how = "random: it exists only in this file, so keep a copy offline"
    else:
        if args.password_stdin:
            password = sys.stdin.readline().rstrip("\n")
        else:
            password = getpass.getpass("password for the agent's key copy: ")
            if getpass.getpass("the same password again: ") != password:
                print("the two passwords differ")
                return 1
        context = tuple(x for x in (args.hotkey, args.master, args.master.lower().removeprefix("0x")) if x)
        problems = password_problems(password, context)
        if problems:
            print("this password is too weak to protect the account's money:")
            for p in problems:
                print(f"  - {p}")
            return 1
        secret = derive_secret(password, args.master)
        how = "made from your password and your master address: the same password makes it again any time"
    fd = _new_file(args.out, "choose another --out (an existing secret is never overwritten)")
    if fd is None:
        return 1
    with os.fdopen(fd, "w") as f:
        f.write(secret.hex())  # no newline: the file is passed as is to the machine's start settings
    print(f"the secret is in {args.out} (mode 600), {how}.")
    print(f"start the machine with --metadata-from-file=tee-env-KOKOAH_AGENT_SECRET={args.out}")
    print("anyone with this secret and the stored copy could take the account: never share it or commit it")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "info":
        result = asyncio.run(chain_info(args.network))
        if args.json:
            print(json.dumps(asdict(result)))
        else:
            print(f"network {result.network}: block {result.block}, fast blocks {result.fast_blocks}")
            print(f"subnets {result.subnet_count}, subnet registration cost {result.subnet_registration_cost_tao}")
        return 0
    if args.command == "score-day":
        from kokoah_subnet.mechanism import DEFAULT
        from kokoah_subnet.validator.builder_feed import load_file
        from kokoah_subnet.validator.run import dump_states, load_miners, load_states, result_json, run_day

        fills = load_file(args.fills)
        states = load_states(args.state)
        miners = load_miners(args.miners)
        day = run_day(args.day_index, args.price_usd, fills, miners, states, DEFAULT)
        text = result_json(day, args.burn_hotkey)
        if args.out:
            args.out.write_text(text)
        else:
            print(text)
        if args.state:
            args.state.write_text(dump_states(day.states))
        return 0
    if args.command == "miner":
        return _miner(args)
    if args.command == "agent":
        return _agent(args)
    if args.command == "validator":
        return _validator(args)
    if args.command == "owner":
        return _owner(args)
    if args.command == "swap":
        return _swap(args)
    if args.command == "verify":
        from kokoah_subnet.mechanism import verify

        return verify.main()
    return 2


def _validator(args: argparse.Namespace) -> int:
    from dataclasses import replace

    from kokoah_subnet.mechanism import DEFAULT
    from kokoah_subnet.validator.collect import ValidatorConfig

    if args.validator_command == "run":
        from kokoah_subnet.validator.builder_feed import BASE_URL
        from kokoah_subnet.validator.hyperliquid import MAINNET_INFO
        from kokoah_subnet.validator.loop import run

        cfg = ValidatorConfig(
            network=args.network,
            netuid=args.netuid,
            builder=args.builder,
            data_dir=args.data_dir,
            burn_hotkey=args.burn_hotkey,
            wallet_name=args.wallet,
            wallet_hotkey=args.wallet_hotkey,
            wallet_path=args.wallet_path,
            start_day=args.start_day,
            hl_info_url=args.hl_info_url or MAINNET_INFO,
            hl_budget=args.hl_budget,
            builder_base_url=args.builder_base_url or BASE_URL,
            tao_usd_fallback=args.tao_usd_fallback,
            poll_s=args.poll_seconds,
            db_url=args.db_url or os.environ.get("KOKOAH_SUBNET_DB_URL", ""),
            agent_service=args.agent_service,
            swap_deployment=args.swap_deployment,
            watch=args.watch,
        )
        params = DEFAULT
        if args.swap_deployment and args.network == "finney":
            print("--swap-deployment (or KOKOAH_SWAP_DEPLOYMENT) is for test networks: mainnet uses the release's")
            return 2
        if args.swap_from:
            if args.network == "finney":
                print("--swap-from is for test networks: on mainnet the swap track starts with a release")
                return 2
            params = replace(DEFAULT, swap_from=args.swap_from)
        asyncio.run(run(cfg, params, once=args.once, day=args.day))
        return 0
    if args.validator_command == "skip-day":
        from kokoah_subnet.mechanism import DEFAULT
        from kokoah_subnet.validator.collect import day_index
        from kokoah_subnet.validator.skip import skip_day
        from kokoah_subnet.validator.store import Store

        url = args.db_url or os.environ.get("KOKOAH_SUBNET_DB_URL", "")
        if not url and args.data_dir is None:
            print("give --db-url or --data-dir")
            return 2
        store = Store(url or (args.data_dir / "validator.sqlite"))
        cfg = ValidatorConfig(
            network="", netuid=0, builder="", data_dir=args.data_dir or Path("."), burn_hotkey=args.burn_hotkey
        )
        try:
            print(skip_day(store, args.day, day_index(cfg, args.day, DEFAULT), args.burn_hotkey, args.reason, DEFAULT))
        except ValueError as exc:
            print(exc)
            return 1
        return 0
    if args.validator_command == "check":
        from kokoah_subnet.validator.health import main_report
        from kokoah_subnet.validator.store import Store

        url = args.db_url or _reader_url()
        if not url and args.data_dir is None:
            print("give --db-url or --data-dir")
            return 2
        store = Store(url or (args.data_dir / "validator.sqlite"), create=False)
        return main_report(store, args.webhook or os.environ.get("KOKOAH_SUBNET_ALERT_WEBHOOK"), args.only_problems)
    if args.validator_command == "serve":
        import uvicorn

        from kokoah_subnet.validator.serve import create_app
        from kokoah_subnet.validator.store import Store

        url = args.db_url or _reader_url()
        app = create_app(Store(url or (args.data_dir / "validator.sqlite"), create=False))
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
        return 0
    if args.validator_command == "ready":
        from kokoah_subnet.validator.store import Store

        url = args.db_url or os.environ.get("KOKOAH_SUBNET_DB_URL") or _reader_url()
        if not url and args.data_dir is None:
            print("give --db-url or --data-dir")
            return 2
        try:
            Store(url or (args.data_dir / "validator.sqlite"), create=False).close()
        except RuntimeError as exc:
            print(exc)
            return 1
        return 0
    if args.validator_command == "update":
        return _update(args)
    return 2


def _update(args: argparse.Namespace) -> int:
    from kokoah_subnet.validator.update import UpdateError, Updater

    updater = Updater(args.project_dir)
    try:
        if args.update_command == "watch":
            updater.watch(args.interval)
        elif args.update_command == "once":
            print(updater.check())
        elif args.update_command == "setup":
            print(updater.setup(args.digest, args.allow_older))
        elif args.update_command == "hop":
            updater.hop()
        elif args.update_command == "probe":
            print(updater.probe(args.digest))
    except UpdateError as exc:
        print(f"update: {exc}", file=sys.stderr)
        return 1
    return 0


def _reader_url() -> str:
    """The record's read-only connection (`scripts/db.sh` makes the role), else the validator's own."""
    return os.environ.get("KOKOAH_SUBNET_DB_READER_URL") or os.environ.get("KOKOAH_SUBNET_DB_URL", "")


def _owner(args: argparse.Namespace) -> int:
    import bittensor as bt

    from kokoah_subnet.binding import file_commitment_text, publish_text
    from kokoah_subnet.validator.builder_feed import sha256

    if args.owner_command == "commit-file":
        if args.file is not None:
            data = args.file.read_bytes()
        elif args.builder:
            from kokoah_subnet.validator.builder_feed import download

            data = asyncio.run(download(args.builder, args.day))
        else:
            print("give --file or --builder")
            return 2
        digest = sha256(data)
        text = file_commitment_text(args.day, digest)
        wallet = (
            bt.Wallet(name=args.wallet, hotkey=args.wallet_hotkey, path=args.wallet_path)
            if args.wallet_path
            else bt.Wallet(name=args.wallet, hotkey=args.wallet_hotkey)
        )

        async def _publish() -> int:
            async with bt.Subtensor(args.network) as client:
                result = await publish_text(client, wallet, args.netuid, text)
            print(f"{'committed' if result.success else 'failed'}: {text} ({result.message})")
            return 0 if result.success else 1

        return asyncio.run(_publish())
    if args.owner_command == "burn":
        import sys

        from kokoah_subnet.validator.burn import burn_received

        password = sys.stdin.readline().rstrip("\n") if args.password_stdin else None
        wallet = (
            bt.Wallet(name=args.wallet, hotkey=args.wallet_hotkey, path=args.wallet_path)
            if args.wallet_path
            else bt.Wallet(name=args.wallet, hotkey=args.wallet_hotkey)
        )

        from kokoah_subnet.validator.store import Store

        db_url = args.db_url or os.environ.get("KOKOAH_SUBNET_DB_URL", "")
        # the validator creates and migrates the record; the burn only adds its rows (scripts/db.sh burn-role)
        store = Store(db_url, create=False) if db_url else None

        async def _burn() -> int:
            async with bt.Subtensor(args.network) as client:
                report = await burn_received(
                    client,
                    wallet,
                    args.netuid,
                    keep_alpha=args.keep_alpha,
                    min_alpha=args.min_alpha,
                    password=password,
                    dry_run=args.dry_run,
                    store=store,
                    network=args.network,
                )
            print(json.dumps(report, default=str))
            return 0 if report.get("ok", True) else 1

        return asyncio.run(_burn())
    return 2


def _miner(args: argparse.Namespace) -> int:
    import bittensor as bt

    from kokoah_subnet.binding import Binding, binding_message, publish_binding, read_bindings, verify_binding

    if args.miner_command == "message":
        print(binding_message(args.netuid, args.hotkey, args.address))
        return 0
    if args.miner_command == "bind":
        wallet = (
            bt.Wallet(name=args.wallet, hotkey=args.wallet_hotkey, path=args.wallet_path)
            if args.wallet_path
            else bt.Wallet(name=args.wallet, hotkey=args.wallet_hotkey)
        )
        hotkey = wallet.hotkey.ss58_address
        try:
            binding = Binding(args.address, args.signature, args.previous_address, args.previous_signature)
        except ValueError as exc:
            print(f"{exc}: give --previous-address and --previous-signature together")
            return 1
        if not verify_binding(args.netuid, hotkey, binding):
            if binding.previous_address and verify_binding(args.netuid, hotkey, Binding(args.address, args.signature)):
                who = f"the previous address {binding.previous_address}"  # it signs the same line as the new one
            else:
                who = f"the address {binding.address}"
            print(f"the signature of {who} does not match the message for hotkey {hotkey}; sign exactly:")
            print(binding_message(args.netuid, hotkey, args.address))
            return 1

        async def _publish() -> int:
            async with bt.Subtensor(args.network) as client:
                result = await publish_binding(client, wallet, args.netuid, binding)
            print(f"{'published' if result.success else 'failed'}: {result.message}")
            return 0 if result.success else 1

        return asyncio.run(_publish())
    if args.miner_command == "show":

        async def _show() -> int:
            async with bt.Subtensor(args.network) as client:
                published = await read_bindings(client, args.netuid)
            for p in published:
                status = "valid" if p.valid else "INVALID"
                prev = f" (migrated from {p.binding.previous_address})" if p.binding.previous_address else ""
                print(f"{p.hotkey}  {p.binding.address}  block {p.block}  {status}{prev}")
            if not published:
                print("no bindings")
            return 0

        return asyncio.run(_show())
    if args.miner_command in ("unlink-message", "unlink"):
        import httpx

        base = args.service.rstrip("/")
        try:
            if args.miner_command == "unlink-message":
                r = httpx.get(
                    f"{base}/unlinks/message", params={"hotkey": args.hotkey, "address": args.address}, timeout=30
                )
            else:
                body = {
                    "hotkey": args.hotkey,
                    "address": args.address,
                    "time_ms": args.time_ms,
                    "signature": args.signature,
                }
                r = httpx.post(f"{base}/unlinks", json=body, timeout=30)
        except httpx.HTTPError as exc:
            print(f"cannot reach the service at {base}: {exc!r}")
            return 1
        print(r.text)
        return 0 if r.status_code == 200 else 1
    return 2


def _new_file(path: Path, exists: str) -> int | None:
    """A new file for a secret or a key (created, mode 600, never over an existing one): its descriptor, or None with
    the reason printed."""
    try:
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"{path} already exists: {exists}")
    except OSError as exc:
        print(f"cannot create {path}: {exc.strerror} (does its folder exist?)")
    return None


def _detail(response: Any) -> str:
    """The reason in a service's error answer (FastAPI's `detail`), else the answer's text."""
    try:
        return str(response.json()["detail"])
    except (ValueError, KeyError, TypeError):
        return str(response.text)[:300]


def _swap(args: argparse.Namespace) -> int:
    """`swap add`: the trades are checked for their format here, signed by the hotkey and sent; validators check each
    one on chain."""
    import time

    import httpx

    from kokoah_subnet.validator.swap import MAX_ADDITION_TRADES, addition_message, parse_entry

    try:
        trades = json.loads(args.trades.read_text())
        if not isinstance(trades, list) or not 0 < len(trades) <= MAX_ADDITION_TRADES:
            raise ValueError(f"give a JSON list of 1 to {MAX_ADDITION_TRADES} trades")
        for i, t in enumerate(trades):
            try:
                parse_entry(t, "check")
            except ValueError as exc:
                raise ValueError(f"trade {i}: {exc}") from None
    except (OSError, ValueError) as exc:
        print(f"cannot use {args.trades}: {exc}")
        return 1
    wallet = _wallet(args)
    hotkey = wallet.hotkey.ss58_address
    time_ms = int(time.time() * 1000)
    signature = "0x" + bytes(wallet.hotkey.sign(addition_message(args.day, hotkey, trades, time_ms).encode())).hex()
    body = {"hotkey": hotkey, "day": args.day, "trades": trades, "time_ms": time_ms, "signature": signature}
    try:
        r = httpx.post(f"{args.service.rstrip('/')}/swap/additions", json=body, timeout=60)
    except httpx.HTTPError as exc:
        print(f"cannot reach the service at {args.service}: {exc!r}")
        return 1
    print(r.status_code, r.text)
    return 0 if r.status_code == 200 else 1


def _wallet(args: argparse.Namespace) -> Any:
    import bittensor as bt

    if args.wallet_path:
        return bt.Wallet(name=args.wallet, hotkey=args.wallet_hotkey, path=args.wallet_path)
    return bt.Wallet(name=args.wallet, hotkey=args.wallet_hotkey)


def _agent(args: argparse.Namespace) -> int:
    import time
    from urllib.parse import urlparse

    import httpx

    from kokoah_subnet.agent.bundle import encrypt, new_key, package, sha256_hex

    if args.agent_command == "package":
        try:
            plain = package(args.directory)
        except (OSError, ValueError) as exc:
            print(f"not packaged: {exc}")
            return 1
        data = plain
        if not args.public:
            key = new_key()
            data = encrypt(plain, key)
            key_file = args.out.with_name(args.out.name + ".key")
            fd = _new_file(key_file, "choose another --out")
            if fd is None:
                return 1
            with os.fdopen(fd, "w") as f:
                f.write(key.hex())
            print(f"bundle key in {key_file} (mode 600): the sealed machine needs it, nobody else should have it")
        else:
            print("public code: anyone can download it from the service and copy your strategy")
        try:
            args.out.write_bytes(data)
        except OSError as exc:
            print(f"cannot write {args.out}: {exc.strerror}")
            return 1
        print(f"code fingerprint (commit this): {sha256_hex(plain)}")
        print(f"submission id: {sha256_hex(data)}  ({len(data)} bytes, {'plain' if args.public else 'encrypted'})")
        return 0
    if args.agent_command == "submit":
        from kokoah_subnet.agent.service import submit_message

        try:
            blob = args.bundle.read_bytes()
        except OSError as exc:
            print(f"cannot read {args.bundle}: {exc.strerror}")
            return 1
        wallet = _wallet(args)
        hotkey = wallet.hotkey.ss58_address
        signed_at = int(time.time() * 1000)
        signature = bytes(wallet.hotkey.sign(submit_message(sha256_hex(blob), hotkey, signed_at).encode())).hex()
        try:
            r = httpx.post(
                f"{args.service.rstrip('/')}/agents",
                content=blob,
                headers={
                    "content-type": "application/octet-stream",
                    "x-kokoah-hotkey": hotkey,
                    "x-kokoah-bundle-sha256": sha256_hex(blob),
                    "x-kokoah-signature": signature,
                    "x-kokoah-time": str(signed_at),
                },
                timeout=120,
            )
        except httpx.HTTPError as exc:
            print(f"cannot reach the service at {args.service}: {exc!r}")
            return 1
        print(r.status_code, r.text)
        return 0 if r.status_code == 200 else 1
    if args.agent_command == "bind":
        import bittensor as bt

        from kokoah_subnet.binding import AgentRef, Binding, publish_binding, verify_binding

        url = urlparse(args.endpoint.strip())
        try:
            port = url.port or 0
        except ValueError:
            port = 0
        host = url.hostname or ""
        if url.scheme != "http" or not host or not 0 < port < 65536 or url.path.strip("/") or url.query:
            print(f"--endpoint {args.endpoint} is not http://<host>:<port>: validators reach the machine over plain")
            print("http at exactly the host and port you publish (the harness listens on port 8080)")
            return 1
        if len(host.encode()) > 51:
            print(f"--endpoint {args.endpoint}: the host name is longer than the binding holds (51 bytes)")
            return 1
        from kokoah_subnet.validator.agents import EndpointRefused, public_address

        try:
            asyncio.run(public_address(host))
        except EndpointRefused as exc:
            print(f"--endpoint {args.endpoint}: {exc}; validators reach only public addresses and host names")
            return 1
        except OSError as exc:
            print(f"--endpoint {args.endpoint}: the host name does not resolve ({exc})")
            return 1
        base = f"http://{url.netloc}"
        wallet = _wallet(args)
        hotkey = wallet.hotkey.ss58_address
        try:
            status = httpx.get(f"{base}/status", timeout=20).raise_for_status().json()
            signed = httpx.get(f"{base}/binding", timeout=20).raise_for_status().json()
            code, machine_hotkey, machine_netuid = str(status["code_sha256"]), status["hotkey"], int(status["netuid"])
            address, signature = str(signed["address"]), str(signed["signature"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            print(f"cannot read the machine's status and binding at {base}: {exc!r}")
            return 1
        if machine_hotkey != hotkey or machine_netuid != args.netuid:
            print(f"the machine is set up for hotkey {machine_hotkey} on netuid {machine_netuid}")
            return 1
        try:
            ref = AgentRef(code, host, port)
            binding = Binding(address, signature, agent=ref)
        except ValueError as exc:
            print(f"the machine's answer cannot be published: {exc}")
            return 1
        if not verify_binding(args.netuid, hotkey, binding):
            print("the machine's binding signature does not verify")
            return 1

        async def _publish() -> int:
            async with bt.Subtensor(args.network) as client:
                result = await publish_binding(client, wallet, args.netuid, binding)
            print(f"{'published' if result.success else 'failed'}: {result.message}")
            print(f"agent account {binding.address}, code {ref.code_sha256}, endpoint {ref.url}")
            return 0 if result.success else 1

        return asyncio.run(_publish())
    if args.agent_command == "message":
        from datetime import UTC, datetime

        from kokoah_subnet.agent import service
        from kokoah_subnet.agent.harness import SIGNED_REQUEST_WINDOW_MS, stop_message, withdraw_message
        from kokoah_subnet.agent.keystore import release_message

        t = int(time.time() * 1000)
        window_ms = service.SIGNED_REQUEST_WINDOW_MS if args.kind == "release" else SIGNED_REQUEST_WINDOW_MS
        deadline = datetime.fromtimestamp((t + window_ms) / 1000, UTC).strftime("%H:%M:%S UTC")
        minutes = f"{window_ms // 60_000} minutes"
        if args.kind == "withdraw":
            import re
            from decimal import Decimal

            if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", args.amount) or Decimal(args.amount) <= 0:
                print("withdraw needs --amount: a USDC amount such as 100 or 25.5 (it is part of the signed message)")
                return 1
            text = withdraw_message(args.account, args.amount, t)
        elif args.kind == "stop":
            text = stop_message(args.account, t)
        else:
            text = release_message(args.account, t)
        print(json.dumps({"message": text, "time_ms": t, "deadline_ms": t + window_ms}))
        if args.kind == "release":
            print("taking the key out ends the agent bonus for this account for good, and the release is public;")
            print("sign it with your master address (EIP-191), then run `kokoah-subnet agent release`")
            print(f"before {deadline} ({minutes} from now; after that, print a new message)")
            return 0
        fields = f'"time_ms": {t}, "signature": "<0x signature>"'
        if args.kind == "withdraw":
            fields += f', "amount_usd": "{args.amount}"'
        print(f"sign the message with your own address (EIP-191) and POST {{{fields}}} to <endpoint>/{args.kind}")
        print(f"before {deadline} ({minutes} from now; after that, print a new message)")
        return 0
    if args.agent_command == "secret":
        return _agent_secret(args)
    if args.agent_command == "authorize":
        import time

        from kokoah_subnet.agent.keystore import PERMIT_DAYS, start_message

        wallet = _wallet(args)
        hotkey = wallet.hotkey.ss58_address
        t = int(time.time() * 1000)
        message = start_message(args.netuid, hotkey, args.master, args.submission, t)
        permit = f"{t}:{bytes(wallet.hotkey.sign(message.encode())).hex()}"
        fd = _new_file(args.out, "a permission is good for one machine start, write a new file")
        if fd is None:
            return 1
        with os.fdopen(fd, "w") as f:
            f.write(permit)
        print(
            f"start permission for hotkey {hotkey} in {args.out}: good for one machine start within {PERMIT_DAYS} days"
        )
        print(f"start the machine with --metadata-from-file=tee-env-KOKOAH_AGENT_PERMIT={args.out}")
        return 0
    if args.agent_command == "service-key":
        fd = _new_file(args.out, "the service key is never replaced (every stored copy depends on it)")
        if fd is None:
            return 1
        with os.fdopen(fd, "w") as f:
            f.write(os.urandom(32).hex() + "\n")
        print(f"the agent service's key is in {args.out} (mode 600). Keep a copy offline, away from the backups:")
        print("without it no stored key copy can be restored or released, and with the backups it opens one layer.")
        return 0
    if args.agent_command == "release":
        from cryptography.exceptions import InvalidTag

        from kokoah_subnet.agent.keystore import MIN_SECRET_BYTES, KeyService, decrypt_key

        # everything that can be checked here is checked before the release, which cannot be undone
        if args.secret_file is not None:
            try:
                secret = bytes.fromhex(args.secret_file.read_text().strip())
            except (OSError, ValueError) as exc:
                print(f"cannot read a hex secret from {args.secret_file}: {exc}")
                return 1
            if len(secret) < MIN_SECRET_BYTES:
                print(f"{args.secret_file} is not a secret from `agent secret` (it holds {len(secret)} bytes)")
                return 1
        else:
            from kokoah_subnet.miner_secret import derive_secret

            secret = derive_secret(getpass.getpass("password the secret was made from: "), args.master)
        fd = _new_file(args.out, "choose another --out (nothing was released)")
        if fd is None:
            return 1
        private: bytes | None = None
        written = False
        try:  # whatever happens, the file is closed, and removed unless the key is in it
            with os.fdopen(fd, "w") as f:
                try:
                    blob = KeyService(args.service).release(args.account, args.time_ms, args.signature)
                except httpx.HTTPStatusError as exc:
                    print(f"the service refused the release ({exc.response.status_code}): {_detail(exc.response)}")
                except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError) as exc:
                    print(f"no usable answer from the service at {args.service}: {exc!r}")
                else:
                    try:
                        private = decrypt_key(blob, args.account, secret)
                    except (InvalidTag, ValueError):
                        print("the key was released, but this secret does not open it: run the command again with")
                        print("the password or secret file the machine was started with (once 5 minutes have")
                        print("passed, sign a new release message first)")
                if private is not None:
                    f.write("0x" + private.hex() + "\n")
            written = private is not None
        finally:
            if not written:
                args.out.unlink(missing_ok=True)
        if not written:
            return 1
        print(f"the private key of {args.account.lower()} is in {args.out} (mode 600); the agent bonus has ended")
        return 0
    if args.agent_command == "service":
        import uvicorn

        from kokoah_subnet.agent.images import APPROVED_HARNESS_IMAGES
        from kokoah_subnet.agent.service import create_app

        if args.dev_accept_any_machine:
            print("development mode: keys are accepted from any machine (never use this in production)")
        from kokoah_subnet.chain import RegisteredHotkeys, bound_links, registered_hotkeys

        network, netuid = args.network, args.netuid
        registered = RegisteredHotkeys(lambda: registered_hotkeys(network, netuid))
        print(f"submissions and keys only from hotkeys registered on subnet {netuid} ({network})")
        wrap_key = None
        if args.wrap_key_file is not None:
            wrap_key = bytes.fromhex(args.wrap_key_file.read_text().strip())
            print("stored key copies get the service's own encryption too")
        else:
            print("no --wrap-key-file: stored key copies have only the miners' encryption")
        app = create_app(
            args.data_dir,
            args.db_url,
            images=[*APPROVED_HARNESS_IMAGES, *args.image],
            is_registered=registered.check,
            wrap_key=wrap_key,
            netuid=netuid,
            accept_unverified_machines=args.dev_accept_any_machine,
            bound_pairs=lambda: asyncio.run(bound_links(network, netuid)),
        )
        uvicorn.run(app, host=args.host, port=args.port, log_level="info", limit_concurrency=64)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

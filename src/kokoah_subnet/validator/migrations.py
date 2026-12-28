"""Schema migrations: `create_all` adds new tables but never changes existing columns, so every change to a column
is a numbered step here, applied once per database (the step number is kept in `meta` under `schema_version`).
Steps must be idempotent on both PostgreSQL and SQLite (for tests and trials): a new column is added on both
(`_add_column`); type changes only on PostgreSQL."""

from __future__ import annotations

import json
from collections.abc import Callable

from sqlalchemy import text
from sqlalchemy.engine import Connection

Step = Callable[[Connection, bool], None]


def _pg(sql: str) -> Step:
    def run(c: Connection, is_postgres: bool) -> None:
        if is_postgres:
            c.execute(text(sql))

    return run


def _add_column(table: str, column: str, sql_type: str) -> Step:
    """Add a column when the table does not have it yet, on PostgreSQL and on SQLite (which has no `IF NOT EXISTS`
    for columns)."""

    def run(c: Connection, is_postgres: bool) -> None:
        if is_postgres:
            c.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {sql_type}"))
        elif column not in {str(row[1]) for row in c.execute(text(f"PRAGMA table_info({table})")).all()}:
            c.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))

    return run


def _add_week(c: Connection, is_postgres: bool) -> None:
    for column in ("week_profit_usd", "week_fees_usd", "week_score_usd"):
        _add_column("miner_days", column, "double precision")(c, is_postgres)


def _hide_run_passwords(c: Connection, is_postgres: bool) -> None:
    """Runs recorded before the password was hidden: hide it in their stored settings too."""
    from sqlalchemy.engine import make_url

    for run_id, config in c.execute(text("SELECT id, config FROM runs")).all():
        settings = json.loads(config) if isinstance(config, str) else config
        if not isinstance(settings, dict) or not settings.get("db_url"):
            continue
        try:
            hidden = make_url(str(settings["db_url"])).render_as_string(hide_password=True)
        except Exception:  # noqa: BLE001 - not a URL SQLAlchemy reads: keep none of it
            hidden = "(hidden)"
        if hidden != settings["db_url"]:
            settings["db_url"] = hidden
            c.execute(text("UPDATE runs SET config = :c WHERE id = :i"), {"c": json.dumps(settings), "i": run_id})


def _backfill_earned(c: Connection, is_postgres: bool) -> None:
    """earned_days (a new table, made by `create_all`) from every epoch recorded before it: each hotkey's emission
    summed by the UTC day of the epoch's record."""
    from datetime import UTC

    totals: dict[tuple[str, str], tuple[float, int]] = {}
    rows = c.execute(
        text(
            "SELECT n.hotkey, e.at, n.emission FROM epoch_neurons n JOIN epochs e ON e.block = n.block "
            "WHERE n.emission > 0"
        )
    ).all()
    for hotkey, at, emission in rows:
        if isinstance(at, str):
            from datetime import datetime

            at = datetime.fromisoformat(at)
        day = (at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)).strftime("%Y-%m-%d")
        alpha, epochs = totals.get((str(hotkey), day), (0.0, 0))
        totals[(str(hotkey), day)] = (alpha + float(emission), epochs + 1)
    c.execute(text("DELETE FROM earned_days"))
    for (hotkey, day), (alpha, epochs) in totals.items():
        c.execute(
            text("INSERT INTO earned_days (day, hotkey, alpha, epochs) VALUES (:d, :h, :a, :n)"),
            {"d": day, "h": hotkey, "a": alpha, "n": epochs},
        )


def _penalty_per_report(c: Connection, is_postgres: bool) -> None:
    """penalties: one row per report (the address and the day it was made) instead of one per address, so a renewal
    never hides the report that was in force before it."""
    if is_postgres:
        c.execute(text("UPDATE penalties SET day = '' WHERE day IS NULL"))
        c.execute(text("ALTER TABLE penalties DROP CONSTRAINT IF EXISTS penalties_pkey"))
        c.execute(text("ALTER TABLE penalties ALTER COLUMN day SET NOT NULL"))
        c.execute(text("ALTER TABLE penalties ADD PRIMARY KEY (address, day)"))
        return
    columns = c.execute(text("PRAGMA table_info(penalties)")).all()
    if [str(r[1]) for r in sorted((r for r in columns if r[5]), key=lambda r: r[5])] == ["address", "day"]:
        return
    c.execute(text("ALTER TABLE penalties RENAME TO penalties_before_12"))
    c.execute(
        text(
            "CREATE TABLE penalties (address VARCHAR(42) NOT NULL, until_day INTEGER NOT NULL, "
            "day VARCHAR(10) NOT NULL, hotkey VARCHAR(64), reason TEXT, PRIMARY KEY (address, day))"
        )
    )
    c.execute(
        text(
            "INSERT INTO penalties (address, until_day, day, hotkey, reason) "
            "SELECT address, until_day, COALESCE(day, ''), hotkey, reason FROM penalties_before_12"
        )
    )
    c.execute(text("DROP TABLE penalties_before_12"))


STEPS: list[tuple[int, str, Step]] = [
    (
        1,
        "fills.side widened to 8 chars (Bid/Ask in the builder file)",
        _pg("ALTER TABLE fills ALTER COLUMN side TYPE varchar(8)"),
    ),
    (2, "fills.counterparty widened to 64 chars", _pg("ALTER TABLE fills ALTER COLUMN counterparty TYPE varchar(64)")),
    (
        3,
        "fills: no uniqueness (identical rows occur), index on day + address",
        _pg(
            "ALTER TABLE fills DROP CONSTRAINT IF EXISTS uq_fill; "
            "CREATE INDEX IF NOT EXISTS ix_fills_day_address ON fills (day, address)"
        ),
    ),
    (4, "equity.offmarket_pnl", _pg("ALTER TABLE equity ADD COLUMN IF NOT EXISTS offmarket_pnl double precision")),
    (
        5,
        "builder_files: recheck columns",
        _pg(
            "ALTER TABLE builder_files ADD COLUMN IF NOT EXISTS sha256_recheck varchar(64); "
            "ALTER TABLE builder_files ADD COLUMN IF NOT EXISTS rechecked_at timestamptz"
        ),
    ),
    (
        6,
        "eligibility: miner_days columns, full state in state_history",
        _pg(
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS eligible boolean; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS ineligible_reason varchar(64); "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS avg_equity_usd double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS equity_points integer; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS qualified boolean; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS qual_trades integer; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS qual_notional double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS qualified_at_ms bigint; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS credited_credit double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS credited_notional double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS credited_fills integer; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS identity_reset varchar(32); "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS registered_block bigint; "
            "ALTER TABLE state_history ADD COLUMN IF NOT EXISTS json text"
        ),
    ),
    (
        7,
        "fills: source, trade id and client order id",
        _pg(
            "ALTER TABLE fills ADD COLUMN IF NOT EXISTS source varchar(8); "
            "ALTER TABLE fills ADD COLUMN IF NOT EXISTS tid bigint; "
            "ALTER TABLE fills ADD COLUMN IF NOT EXISTS cloid varchar(34)"
        ),
    ),
    (
        8,
        "miner_days: the two pools",
        _pg(
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS volume_pay_alpha double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS skill_pay_alpha double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS skill_weight double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS skill_adjusted double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS volume_window_usd double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS volume_factor double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS entry_psr double precision; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS entry_pass boolean; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS agent_verified boolean; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS copy_group text; "
            "ALTER TABLE miner_days ADD COLUMN IF NOT EXISTS skill_pool_reason varchar(64)"
        ),
    ),
    (9, "equity.return_known", _pg("ALTER TABLE equity ADD COLUMN IF NOT EXISTS return_known boolean")),
    (10, "runs.config: the database password hidden", _hide_run_passwords),
    (11, "errors.level", _add_column("errors", "level", "varchar(8)")),
    (12, "penalties: one row per report", _penalty_per_report),
    (13, "miner_days.joined_day", _add_column("miner_days", "joined_day", "varchar(10)")),
    (14, "earned_days: what the chain paid per hotkey and UTC day, from the recorded epochs", _backfill_earned),
    (15, "equity.offmarket_moves", _add_column("equity", "offmarket_moves", "json")),
    (16, "miner_days.legacy_credit", _add_column("miner_days", "legacy_credit", "double precision")),
    (17, "explorer_txs and recording_gaps (new tables, made by create_all)", lambda c, is_postgres: None),
    (18, "miner_days: the skill week", _add_week),
]


# The updater goes back to the release before when a new one's validator does not run (validator/update.py). The
# record then stays as the new release left it, so the release before must be able to work with it. Steps that only
# add (a column, a table, rows) keep that true. A step that changes or drops what older code relies on sets this to
# its number: no release whose code ends below it is put back on a record that went through it.
ROLLBACK_FLOOR = 12  # step 12 changed the penalties table's key


def latest_version() -> int:
    """The schema version this release writes and reads."""
    return STEPS[-1][0]


def current_version(c: Connection) -> int:
    row = c.execute(text("SELECT value FROM meta WHERE key = 'schema_version'")).first()
    return int(row[0]) if row else 0


def apply_migrations(c: Connection, is_postgres: bool) -> list[str]:
    """Apply the steps above the stored version, in order; returns what was applied."""
    done: list[str] = []
    version = current_version(c)
    for number, title, step in STEPS:
        if number <= version:
            continue
        step(c, is_postgres)
        c.execute(text("DELETE FROM meta WHERE key = 'schema_version'"))
        c.execute(text("INSERT INTO meta (key, value) VALUES ('schema_version', :v)"), {"v": str(number)})
        version = number
        done.append(f"{number}: {title}")
    return done

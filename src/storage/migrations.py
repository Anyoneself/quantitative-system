from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from storage.connection import connect_database, resolve_database_path


MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        1,
        (
            """
            CREATE TABLE instruments (
                symbol TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                market TEXT NOT NULL,
                instrument_type TEXT NOT NULL,
                listed_date TEXT,
                delisted_date TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE daily_bars (
                symbol TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                open_price INTEGER NOT NULL CHECK (open_price > 0),
                high_price INTEGER NOT NULL CHECK (high_price > 0),
                low_price INTEGER NOT NULL CHECK (low_price > 0),
                close_price INTEGER NOT NULL CHECK (close_price > 0),
                volume INTEGER NOT NULL CHECK (volume >= 0),
                amount INTEGER NOT NULL CHECK (amount >= 0),
                adjustment_type TEXT NOT NULL,
                source TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (symbol, trade_date),
                FOREIGN KEY (symbol) REFERENCES instruments(symbol),
                CHECK (high_price >= open_price),
                CHECK (high_price >= close_price),
                CHECK (high_price >= low_price),
                CHECK (low_price <= open_price),
                CHECK (low_price <= close_price)
            )
            """,
            """
            CREATE TABLE portfolios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL CHECK (length(trim(name)) > 0),
                initial_cash INTEGER NOT NULL CHECK (initial_cash > 0),
                benchmark_symbol TEXT NOT NULL,
                base_date TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                portfolio_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
                trade_date TEXT NOT NULL,
                price INTEGER NOT NULL CHECK (price > 0),
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                commission INTEGER NOT NULL DEFAULT 0 CHECK (commission >= 0),
                stamp_tax INTEGER NOT NULL DEFAULT 0 CHECK (stamp_tax >= 0),
                note TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (portfolio_id) REFERENCES portfolios(id) ON DELETE CASCADE,
                FOREIGN KEY (symbol) REFERENCES instruments(symbol)
            )
            """,
            """
            CREATE INDEX transactions_portfolio_date_idx
            ON transactions(portfolio_id, trade_date, id)
            """,
            """
            CREATE TABLE positions (
                portfolio_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                cost_basis INTEGER NOT NULL CHECK (cost_basis >= 0),
                updated_at TEXT NOT NULL,
                PRIMARY KEY (portfolio_id, symbol),
                FOREIGN KEY (portfolio_id) REFERENCES portfolios(id) ON DELETE CASCADE,
                FOREIGN KEY (symbol) REFERENCES instruments(symbol)
            )
            """,
            """
            CREATE TABLE portfolio_equity (
                portfolio_id INTEGER NOT NULL,
                trade_date TEXT NOT NULL,
                cash INTEGER NOT NULL,
                market_value INTEGER NOT NULL CHECK (market_value >= 0),
                total_assets INTEGER NOT NULL CHECK (total_assets >= 0),
                net_value TEXT NOT NULL,
                daily_return TEXT,
                drawdown TEXT NOT NULL,
                PRIMARY KEY (portfolio_id, trade_date),
                FOREIGN KEY (portfolio_id) REFERENCES portfolios(id) ON DELETE CASCADE
            )
            """,
        ),
    ),
    (
        2,
        (
            """
            ALTER TABLE transactions
            ADD COLUMN request_id TEXT
            """,
            """
            CREATE UNIQUE INDEX transactions_portfolio_request_id_uq
            ON transactions(portfolio_id, request_id)
            WHERE request_id IS NOT NULL
            """,
        ),
    ),
    (
        3,
        (
            """
            ALTER TABLE portfolio_equity
            ADD COLUMN ledger_revision INTEGER NOT NULL DEFAULT 0
            CHECK (ledger_revision >= 0)
            """,
        ),
    ),
    (
        4,
        (
            """
            ALTER TABLE portfolio_equity
            ADD COLUMN market_fingerprint TEXT NOT NULL DEFAULT ''
            """,
        ),
    ),
    (
        5,
        (
            """
            CREATE TABLE research_datasets (
                id TEXT PRIMARY KEY,
                metadata TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE research_strategies (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version > 0),
                fingerprint TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (name, version)
            )
            """,
            """
            CREATE TABLE research_jobs (
                id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL CHECK (kind IN ('capture', 'experiment', 'paper')),
                status TEXT NOT NULL CHECK (
                    status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'INTERRUPTED', 'CANCELLED')
                ),
                payload TEXT NOT NULL,
                result TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX research_jobs_status_idx ON research_jobs(status, created_at)",
        ),
    ),
    (
        6,
        (
            """
            CREATE TABLE research_observers (
                session_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
                interval_seconds INTEGER NOT NULL CHECK (interval_seconds BETWEEN 60 AND 86400),
                code_hash TEXT NOT NULL,
                error TEXT,
                updated_at TEXT NOT NULL
            )
            """,
        ),
    ),
    (
        7,
        (
            # 期货执行层的订单档案、成交回报、运行事件与风控设置（ORD-01/02、RISK-06、UI-04）。
            """
            CREATE TABLE execution_orders (
                order_id TEXT PRIMARY KEY,
                gateway TEXT NOT NULL,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                offset TEXT NOT NULL,
                volume INTEGER NOT NULL CHECK (volume > 0),
                price REAL,
                status TEXT NOT NULL,
                filled_volume INTEGER NOT NULL DEFAULT 0,
                avg_fill_price REAL NOT NULL DEFAULT 0,
                client_order_id TEXT,
                note TEXT NOT NULL DEFAULT '',
                reject_reason TEXT NOT NULL DEFAULT '',
                risk_result TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """,
            "CREATE INDEX execution_orders_created_idx ON execution_orders(created_at)",
            "CREATE INDEX execution_orders_client_idx ON execution_orders(client_order_id)",
            """
            CREATE TABLE execution_fills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fill_key TEXT NOT NULL UNIQUE,
                order_id TEXT NOT NULL,
                gateway TEXT NOT NULL,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                offset TEXT NOT NULL,
                volume INTEGER NOT NULL CHECK (volume > 0),
                price REAL NOT NULL,
                at REAL NOT NULL
            )
            """,
            "CREATE INDEX execution_fills_at_idx ON execution_fills(at)",
            "CREATE INDEX execution_fills_order_idx ON execution_fills(order_id)",
            """
            CREATE TABLE execution_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at REAL NOT NULL,
                kind TEXT NOT NULL,
                severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
                gateway TEXT NOT NULL DEFAULT '',
                order_id TEXT,
                message TEXT NOT NULL,
                detail TEXT,
                acknowledged_at REAL
            )
            """,
            "CREATE INDEX execution_events_at_idx ON execution_events(at)",
            """
            CREATE TABLE execution_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                revision INTEGER NOT NULL CHECK (revision > 0),
                updated_at TEXT NOT NULL
            )
            """,
        ),
    ),
    (
        8,
        (
            # 期货策略登记与版本（STR-01/02）、委托归属与策略预算（PORT-01/05）。
            "ALTER TABLE execution_orders ADD COLUMN strategy_id TEXT",
            "CREATE INDEX execution_orders_strategy_idx ON execution_orders(strategy_id)",
            """
            CREATE TABLE execution_strategies (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                owner TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                symbols TEXT NOT NULL DEFAULT '[]',
                budget_margin REAL NOT NULL CHECK (budget_margin >= 0),
                max_position_volume INTEGER NOT NULL CHECK (max_position_volume > 0),
                status TEXT NOT NULL CHECK (status IN ('DRAFT', 'ACTIVE', 'PAUSED', 'ARCHIVED')),
                version INTEGER NOT NULL CHECK (version > 0),
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """,
            """
            CREATE TABLE execution_strategy_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (strategy_id, version)
            )
            """,
        ),
    ),
    (
        9,
        (
            # 统一策略输出：信号（目标仓位、原因、数据时点、有效期）与账户日终记录（STR-03 / ACC-06）。
            """
            CREATE TABLE execution_signals (
                id TEXT PRIMARY KEY,
                strategy_id TEXT,
                symbol TEXT NOT NULL,
                target_long INTEGER NOT NULL CHECK (target_long >= 0),
                target_short INTEGER NOT NULL CHECK (target_short >= 0),
                price REAL,
                reason TEXT NOT NULL DEFAULT '',
                data_as_of TEXT NOT NULL DEFAULT '',
                valid_until REAL,
                status TEXT NOT NULL CHECK (status IN ('NEW', 'PLANNED', 'EXECUTED', 'EXPIRED', 'CANCELLED')),
                source TEXT NOT NULL DEFAULT 'manual',
                plan TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """,
            "CREATE INDEX execution_signals_created_idx ON execution_signals(created_at)",
            """
            CREATE TABLE execution_account_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                gateway TEXT NOT NULL,
                balance REAL NOT NULL,
                available REAL NOT NULL,
                margin REAL NOT NULL,
                realized_pnl REAL NOT NULL,
                positions TEXT NOT NULL,
                source TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (date, gateway)
            )
            """,
        ),
    ),
    (
        10,
        (
            # 可执行策略规则与自动执行开关、价格序列（规则引擎输入）、事件操作者（SEC-03）。
            "ALTER TABLE execution_strategies ADD COLUMN rule TEXT",
            "ALTER TABLE execution_strategies ADD COLUMN auto_execute INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE execution_events ADD COLUMN operator TEXT",
            """
            CREATE TABLE execution_prices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                at REAL NOT NULL,
                price REAL NOT NULL CHECK (price > 0),
                source TEXT NOT NULL
            )
            """,
            "CREATE INDEX execution_prices_symbol_idx ON execution_prices(symbol, at)",
        ),
    ),
)


def initialize_database(db_path: str | Path | None = None) -> Path:
    database_path = Path(db_path) if db_path is not None else None
    connection = connect_database(database_path)
    try:
        _create_migration_table(connection)
        applied_versions = {
            int(row["version"])
            for row in connection.execute("SELECT version FROM schema_migrations")
        }
        for version, statements in MIGRATIONS:
            if version in applied_versions:
                continue
            _apply_migration(connection, version, statements)
    finally:
        connection.close()
    return resolve_database_path(database_path)


def _create_migration_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    connection.commit()


def _apply_migration(
    connection: sqlite3.Connection,
    version: int,
    statements: tuple[str, ...],
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        existing = connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ?",
            (version,),
        ).fetchone()
        if existing is not None:
            connection.commit()
            return
        for statement in statements:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (version, _utc_now()),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

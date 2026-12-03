from pathlib import Path

import aiosqlite
from backend.app.config import DEFAULT_CHECK_INTERVAL_HOURS, settings


async def _add_columns(db, table, columns):
    existing = {row[1] for row in await (await db.execute(f"PRAGMA table_info({table})")).fetchall()}
    for name, definition in columns.items():
        if name not in existing:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


async def init_db(db_path: str = None):
    target_path = db_path or settings.DB_PATH
    if target_path != ":memory:":
        Path(target_path).parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(target_path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute(
            f"""
            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL, buy_price REAL NOT NULL, quantity REAL NOT NULL,
                take_profit_price REAL, stop_loss_price REAL,
                check_interval_hours REAL DEFAULT {DEFAULT_CHECK_INTERVAL_HOURS},
                ladder_alerts TEXT DEFAULT '[]', include_ai_analysis BOOLEAN DEFAULT 0,
                preferences_customized BOOLEAN DEFAULT 0, is_active BOOLEAN DEFAULT 1
            )
            """
        )
        await _add_columns(
            db,
            "positions",
            {
                "cost_source": "TEXT NOT NULL DEFAULT 'manual'",
                "cost_currency": "TEXT NOT NULL DEFAULT ''",
                "include_ai_analysis": "BOOLEAN DEFAULT 0",
                "preferences_customized": "BOOLEAN DEFAULT 0",
                "alert_reset_after_id": "INTEGER NOT NULL DEFAULT 0",
            },
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS alert_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER, symbol TEXT NOT NULL,
            message TEXT NOT NULL, alert_type TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(position_id) REFERENCES positions(id)
        )"""
        )
        await _add_columns(db, "alert_logs", {"status": "TEXT NOT NULL DEFAULT 'success'"})
        await db.execute(
            """CREATE TABLE IF NOT EXISTS system_configs (
            key TEXT PRIMARY KEY, value TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )"""
        )
        await db.commit()

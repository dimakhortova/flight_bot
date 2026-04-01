"""
Persistent storage for flight monitoring: watches and dedup history.

Uses SQLite (built-in, no extra dependencies).
DB file: flight_bot.db in the project directory.
"""

from __future__ import annotations

import sqlite3
import os
from datetime import datetime
from typing import Optional

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flight_bot.db")

_conn: Optional[sqlite3.Connection] = None


def get_conn() -> sqlite3.Connection:
    """Return a module-level SQLite connection (created once)."""
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
    return _conn


def init_db() -> None:
    """Create tables if they don't exist."""
    conn = get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS watches (
            user_id     INTEGER PRIMARY KEY,
            chat_id     INTEGER NOT NULL,
            from_code   TEXT NOT NULL,
            to_code     TEXT NOT NULL,
            from_name   TEXT NOT NULL DEFAULT '',
            to_name     TEXT NOT NULL DEFAULT '',
            from_code2  TEXT,
            to_code2    TEXT,
            from_name2  TEXT NOT NULL DEFAULT '',
            to_name2    TEXT NOT NULL DEFAULT '',
            date_start  TEXT NOT NULL,          -- YYYY-MM-DD
            date_end    TEXT NOT NULL,           -- YYYY-MM-DD
            max_price   INTEGER NOT NULL,
            max_duration_hours REAL NOT NULL,
            max_transfers INTEGER NOT NULL DEFAULT 1,
            status      TEXT NOT NULL DEFAULT 'active',  -- active | stopped | expired
            last_checked_at TEXT,                -- ISO timestamp
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sent_variants (
            user_id     INTEGER NOT NULL,
            variant_key TEXT NOT NULL,
            sent_at     TEXT NOT NULL,
            UNIQUE(user_id, variant_key)
        );

        CREATE INDEX IF NOT EXISTS idx_sent_variants_lookup
            ON sent_variants(user_id, variant_key);
    """)
    # Миграции: добавить колонки если их нет
    for col_sql in [
        "ALTER TABLE watches ADD COLUMN from_name TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE watches ADD COLUMN to_name TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE watches ADD COLUMN from_code2 TEXT",
        "ALTER TABLE watches ADD COLUMN to_code2 TEXT",
        "ALTER TABLE watches ADD COLUMN from_name2 TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE watches ADD COLUMN to_name2 TEXT NOT NULL DEFAULT ''",
    ]:
        try:
            conn.execute(col_sql)
        except sqlite3.OperationalError:
            pass
    conn.commit()


# ── watches CRUD ─────────────────────────────────────────────────────────────


def upsert_watch(
    user_id: int,
    chat_id: int,
    from_code: str,
    to_code: str,
    date_start: str,
    date_end: str,
    max_price: int,
    max_duration_hours: float,
    max_transfers: int = 1,
    from_name: str = "",
    to_name: str = "",
    from_code2: str = "",
    to_code2: str = "",
    from_name2: str = "",
    to_name2: str = "",
) -> None:
    """Create or replace the active watch for a user."""
    now = datetime.utcnow().isoformat()
    from datetime import timedelta
    last_checked = (datetime.utcnow() - timedelta(hours=5)).isoformat()

    conn = get_conn()
    conn.execute(
        """
        INSERT INTO watches
            (user_id, chat_id, from_code, to_code, from_name, to_name,
             from_code2, to_code2, from_name2, to_name2,
             date_start, date_end,
             max_price, max_duration_hours, max_transfers, status,
             last_checked_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            chat_id = excluded.chat_id,
            from_code = excluded.from_code,
            to_code = excluded.to_code,
            from_name = excluded.from_name,
            to_name = excluded.to_name,
            from_code2 = excluded.from_code2,
            to_code2 = excluded.to_code2,
            from_name2 = excluded.from_name2,
            to_name2 = excluded.to_name2,
            date_start = excluded.date_start,
            date_end = excluded.date_end,
            max_price = excluded.max_price,
            max_duration_hours = excluded.max_duration_hours,
            max_transfers = excluded.max_transfers,
            status = 'active',
            last_checked_at = excluded.last_checked_at,
            updated_at = excluded.updated_at
        """,
        (user_id, chat_id, from_code, to_code, from_name, to_name,
         from_code2 or None, to_code2 or None, from_name2, to_name2,
         date_start, date_end,
         max_price, max_duration_hours, max_transfers,
         last_checked, now, now),
    )
    conn.commit()


def stop_watch(user_id: int) -> bool:
    """Set watch status to 'stopped'. Returns True if a watch existed."""
    conn = get_conn()
    cur = conn.execute(
        "UPDATE watches SET status = 'stopped', updated_at = ? WHERE user_id = ? AND status = 'active'",
        (datetime.utcnow().isoformat(), user_id),
    )
    conn.commit()
    return cur.rowcount > 0


def expire_watch(user_id: int) -> None:
    """Set watch status to 'expired'."""
    conn = get_conn()
    conn.execute(
        "UPDATE watches SET status = 'expired', updated_at = ? WHERE user_id = ?",
        (datetime.utcnow().isoformat(), user_id),
    )
    conn.commit()


def get_active_watch(user_id: int) -> Optional[sqlite3.Row]:
    """Return the active watch for a user, or None."""
    conn = get_conn()
    return conn.execute(
        "SELECT * FROM watches WHERE user_id = ? AND status = 'active'",
        (user_id,),
    ).fetchone()


def get_due_watches(max_delay_hours: float = 5.0) -> list[sqlite3.Row]:
    """Return active watches that are due for checking.

    A watch is due when last_checked_at is at least `max_delay_hours` ago.
    """
    from datetime import timedelta
    threshold = (datetime.utcnow() - timedelta(hours=max_delay_hours)).isoformat()
    conn = get_conn()
    return conn.execute(
        """
        SELECT * FROM watches
        WHERE status = 'active'
          AND (last_checked_at IS NULL OR last_checked_at <= ?)
        """,
        (threshold,),
    ).fetchall()


def update_last_checked(user_id: int) -> None:
    """Stamp last_checked_at = now for a watch."""
    conn = get_conn()
    conn.execute(
        "UPDATE watches SET last_checked_at = ?, updated_at = ? WHERE user_id = ?",
        (datetime.utcnow().isoformat(), datetime.utcnow().isoformat(), user_id),
    )
    conn.commit()


# ── sent_variants (dedup) ────────────────────────────────────────────────────


def is_variant_sent(user_id: int, variant_key: str) -> bool:
    """Check if a variant has already been sent to a user."""
    conn = get_conn()
    row = conn.execute(
        "SELECT 1 FROM sent_variants WHERE user_id = ? AND variant_key = ?",
        (user_id, variant_key),
    ).fetchone()
    return row is not None


def mark_variant_sent(user_id: int, variant_key: str) -> None:
    """Record that a variant has been sent to a user."""
    conn = get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO sent_variants (user_id, variant_key, sent_at) VALUES (?, ?, ?)",
        (user_id, variant_key, datetime.utcnow().isoformat()),
    )
    conn.commit()

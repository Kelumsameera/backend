"""
SQLite (WAL) storage optimised for time-series on a mini-PC.

Design choices to avoid slowdown / disk fill:
- WAL mode → concurrent readers while writer runs
- Indexed (device, time) → fast range queries
- Automatic retention DELETE (no unbounded growth)
- INSERT in batches / single-row with small transaction
- History queries always LIMIT-capped
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from app.config import settings

# Asia/Colombo fixed offset (no pytz dependency)
COLOMBO = timezone(timedelta(hours=5, minutes=30))

_db: aiosqlite.Connection | None = None


def now_colombo() -> datetime:
    return datetime.now(COLOMBO)


def now_str() -> str:
    return now_colombo().strftime("%Y-%m-%d %H:%M:%S")


async def get_db() -> aiosqlite.Connection:
    global _db
    if _db is None:
        path = Path(settings.database_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _db = await aiosqlite.connect(str(path))
        _db.row_factory = aiosqlite.Row
        await _db.execute("PRAGMA journal_mode=WAL")
        await _db.execute("PRAGMA synchronous=NORMAL")
        await _db.execute("PRAGMA temp_store=MEMORY")
        await _db.execute("PRAGMA cache_size=-8000")  # ~8 MB page cache
        await _db.execute("PRAGMA busy_timeout=5000")
        await _init_schema(_db)
    return _db


async def _init_schema(db: aiosqlite.Connection) -> None:
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS pressure_readings (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            device  TEXT    NOT NULL,
            value   REAL    NOT NULL,
            time    TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_pressure_time
            ON pressure_readings (time);
        CREATE INDEX IF NOT EXISTS idx_pressure_device_time
            ON pressure_readings (device, time);

        CREATE TABLE IF NOT EXISTS water_readings (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            device  TEXT    NOT NULL DEFAULT 'fy600',
            level   REAL    NOT NULL,
            setpoint REAL   NOT NULL,
            output  REAL    NOT NULL,
            time    TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_water_time
            ON water_readings (time);
        CREATE INDEX IF NOT EXISTS idx_water_device_time
            ON water_readings (device, time);

        CREATE TABLE IF NOT EXISTS device_status (
            device          TEXT NOT NULL,
            tank_id         TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'OFFLINE',
            last_seen       TEXT,
            last_error      TEXT,
            updated_at      TEXT NOT NULL,
            PRIMARY KEY (device)
        );

        -- Lightweight 1-min downsampled averages (optional long-term)
        CREATE TABLE IF NOT EXISTS pressure_1min (
            device  TEXT NOT NULL,
            avg_val REAL NOT NULL,
            bucket  TEXT NOT NULL,
            PRIMARY KEY (device, bucket)
        );

        CREATE TABLE IF NOT EXISTS alert_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            device      TEXT NOT NULL,
            kind        TEXT NOT NULL,   -- low | high | offline
            message     TEXT NOT NULL,
            worst       REAL,            -- lowest or highest value while it lasted
            limit_value REAL,
            unit        TEXT NOT NULL DEFAULT '',
            started     TEXT NOT NULL,
            ended       TEXT             -- NULL while the alert is open
        );
        CREATE INDEX IF NOT EXISTS idx_alert_started
            ON alert_events (started);
        """)
    await db.commit()


async def close_db() -> None:
    global _db
    if _db is not None:
        await _db.close()
        _db = None


# ── Writes ──────────────────────────────────────────────


async def insert_pressure(device: str, value: float, ts: str | None = None) -> None:
    db = await get_db()
    await db.execute(
        "INSERT INTO pressure_readings (device, value, time) VALUES (?, ?, ?)",
        (device, value, ts or now_str()),
    )
    await db.commit()


async def insert_water(
    level: float,
    setpoint: float,
    output: float,
    device: str = "fy600",
    ts: str | None = None,
) -> None:
    db = await get_db()
    await db.execute(
        "INSERT INTO water_readings (device, level, setpoint, output, time) VALUES (?, ?, ?, ?, ?)",
        (device, level, setpoint, output, ts or now_str()),
    )
    await db.commit()


async def upsert_device_status(
    device: str,
    tank_id: str,
    status: str,
    last_seen: str | None = None,
    last_error: str | None = None,
) -> None:
    db = await get_db()
    ts = last_seen or now_str()
    await db.execute(
        """
        INSERT INTO device_status (device, tank_id, status, last_seen, last_error, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(device) DO UPDATE SET
            tank_id=excluded.tank_id,
            status=excluded.status,
            last_seen=excluded.last_seen,
            last_error=excluded.last_error,
            updated_at=excluded.updated_at
        """,
        (device, tank_id, status, ts, last_error, ts),
    )
    await db.commit()


async def query_device_status(device: str | None = None) -> list[dict[str, Any]]:
    db = await get_db()
    if device:
        cur = await db.execute(
            "SELECT device, tank_id, status, last_seen, last_error, updated_at FROM device_status WHERE device = ? ORDER BY updated_at DESC",
            (device,),
        )
    else:
        cur = await db.execute(
            "SELECT device, tank_id, status, last_seen, last_error, updated_at FROM device_status ORDER BY updated_at DESC"
        )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def insert_alert(
    device: str,
    kind: str,
    message: str,
    worst: float | None,
    limit_value: float | None,
    unit: str,
    started: str,
) -> int:
    db = await get_db()
    cur = await db.execute(
        "INSERT INTO alert_events (device, kind, message, worst, limit_value, unit, started) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (device, kind, message, worst, limit_value, unit, started),
    )
    await db.commit()
    return cur.lastrowid


async def update_alert(alert_id: int, worst: float | None, ended: str | None = None) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE alert_events SET worst = ?, ended = ? WHERE id = ?", (worst, ended, alert_id)
    )
    await db.commit()


async def query_open_alerts() -> list[dict[str, Any]]:
    db = await get_db()
    cur = await db.execute("SELECT * FROM alert_events WHERE ended IS NULL ORDER BY id")
    return [dict(r) for r in await cur.fetchall()]


async def query_alerts(start: str, end: str) -> list[dict[str, Any]]:
    """Alerts open at any time in the range, newest first."""
    db = await get_db()
    cur = await db.execute(
        """
        SELECT * FROM alert_events WHERE started <= ? AND (ended IS NULL OR ended >= ?)
        ORDER BY started DESC, id DESC LIMIT ?
        """,
        (end, start, settings.history_max_rows),
    )
    return [dict(r) for r in await cur.fetchall()]


async def query_chart(table: str, start: str, end: str, device: str, points: int) -> list[dict[str, Any]]:
    """Readings of any period as at most about `points` averages, each with its min and max."""
    column = {"pressure_readings": "value", "water_readings": "level"}[table]
    seconds = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    db = await get_db()
    cur = await db.execute(
        f"""
        SELECT device, AVG({column}) AS value, MIN({column}) AS low, MAX({column}) AS high,
               COUNT(*) AS n, MIN(time) AS time
        FROM {table} WHERE device = ? AND time >= ? AND time <= ?
        GROUP BY CAST(strftime('%s', time) AS INTEGER) / ? ORDER BY time
        """,
        (device, start, end, max(1, int(seconds // points) + 1)),
    )
    return [dict(r) for r in await cur.fetchall()]


# ── Reads ───────────────────────────────────────────────


async def query_pressure(
    start: str,
    end: str,
    limit: int | None = None,
    device: str | None = None,
) -> list[dict[str, Any]]:
    limit = min(limit or settings.history_max_rows, settings.history_max_rows)
    db = await get_db()
    if device:
        cur = await db.execute(
            """
            SELECT device, value, time
            FROM pressure_readings
            WHERE time >= ? AND time <= ? AND device = ?
            ORDER BY time ASC
            LIMIT ?
            """,
            (start, end, device, limit),
        )
    else:
        cur = await db.execute(
            """
            SELECT device, value, time
            FROM pressure_readings
            WHERE time >= ? AND time <= ?
            ORDER BY time ASC
            LIMIT ?
            """,
            (start, end, limit),
        )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def query_water(
    start: str,
    end: str,
    limit: int | None = None,
    device: str | None = None,
) -> list[dict[str, Any]]:
    """Return rows shaped as {device, value, time} using level as value (frontend contract)."""
    limit = min(limit or settings.history_max_rows, settings.history_max_rows)
    db = await get_db()
    if device:
        cur = await db.execute(
            """
            SELECT device, level AS value, time
            FROM water_readings
            WHERE time >= ? AND time <= ? AND device = ?
            ORDER BY time ASC
            LIMIT ?
            """,
            (start, end, device, limit),
        )
    else:
        cur = await db.execute(
            """
            SELECT device, level AS value, time
            FROM water_readings
            WHERE time >= ? AND time <= ?
            ORDER BY time ASC
            LIMIT ?
            """,
            (start, end, limit),
        )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def query_water_consumption(device: str, max_height: float) -> dict[str, Any]:
    """Estimate level drops over all stored rows in seven calendar days."""
    now = datetime.now(COLOMBO)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight - timedelta(days=6)
    connection = await get_db()
    cursor = await connection.execute(
        """
        WITH readings AS (
            SELECT id, time, MIN(?, MAX(0, level)) AS level
            FROM water_readings WHERE device = ? AND time >= ? AND time <= ?
        ), changes AS (
            SELECT time, level,
                   LAG(level) OVER (ORDER BY time, id) AS previous_level,
                   LAG(time) OVER (ORDER BY time, id) AS previous_time
            FROM readings
        )
        SELECT substr(time, 1, 13) AS hour, COUNT(*) AS samples,
               SUM(CASE WHEN strftime('%s', time) - strftime('%s', previous_time) <= 300
                        AND previous_level > level THEN previous_level - level ELSE 0 END) AS used
        FROM changes GROUP BY hour ORDER BY hour
        """,
        (max_height, device, start.strftime('%Y-%m-%d %H:%M:%S'), now.strftime('%Y-%m-%d %H:%M:%S')),
    )
    hours = [dict(row) for row in await cursor.fetchall()]
    by_hour = {row['hour']: row['used'] or 0.0 for row in hours}
    by_day: dict[str, float] = {}
    for row in hours:
        day = row['hour'][:10]
        by_day[day] = by_day.get(day, 0.0) + (row['used'] or 0.0)
    total = sum(by_day.values())
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    recent = []
    for offset in range(11, -1, -1):
        hour = current_hour - timedelta(hours=offset)
        recent.append({'label': hour.strftime('%I:%M %p'), 'cm': by_hour.get(hour.strftime('%Y-%m-%d %H'), 0.0)})
    return {
        'todayUsedCm': by_day.get(now.strftime('%Y-%m-%d'), 0.0),
        'last7DaysUsedCm': total,
        'avgDailyUsedCm': total / max(1, len(by_day)),
        'recent': recent,
        'daily': [{'label': (start + timedelta(days=i)).strftime('%a'),
                   'cm': by_day.get((start + timedelta(days=i)).strftime('%Y-%m-%d'), 0.0)} for i in range(7)],
        'daysWithData': len(by_day),
    }


async def query_pressure_trend(minutes: int) -> list[dict[str, Any]]:
    end = datetime.now(COLOMBO)
    start = end - timedelta(minutes=minutes)
    connection = await get_db()
    cursor = await connection.execute(
        """
        SELECT device, AVG(value) AS value, MIN(time) AS time
        FROM pressure_readings WHERE time >= ? AND time <= ?
        GROUP BY device, CAST(strftime('%s', time) AS INTEGER) / ?
        ORDER BY time ASC
        """,
        (start.strftime('%Y-%m-%d %H:%M:%S'), end.strftime('%Y-%m-%d %H:%M:%S'), max(15, minutes * 60 // 120)),
    )
    return [dict(row) for row in await cursor.fetchall()]


async def query_water_trend(minutes: int) -> list[dict[str, Any]]:
    """Aggregate the complete rolling window, rather than truncating raw rows."""
    end = datetime.now(COLOMBO)
    start = end - timedelta(minutes=minutes)
    bucket_seconds = max(15, minutes * 60 // 120)
    connection = await get_db()
    cursor = await connection.execute(
        """
        SELECT device, AVG(level) AS value, MIN(time) AS time
        FROM water_readings
        WHERE time >= ? AND time <= ?
        GROUP BY device, CAST(strftime('%s', time) AS INTEGER) / ?
        ORDER BY time ASC
        """,
        (start.strftime('%Y-%m-%d %H:%M:%S'), end.strftime('%Y-%m-%d %H:%M:%S'), bucket_seconds),
    )
    return [dict(row) for row in await cursor.fetchall()]


async def query_water_full(
    start: str,
    end: str,
    limit: int | None = None,
    device: str | None = None,
) -> list[dict[str, Any]]:
    limit = min(limit or settings.history_max_rows, settings.history_max_rows)
    db = await get_db()
    if device:
        cur = await db.execute(
            """
            SELECT device, level, setpoint, output, time
            FROM water_readings
            WHERE time >= ? AND time <= ? AND device = ?
            ORDER BY time ASC
            LIMIT ?
            """,
            (start, end, device, limit),
        )
    else:
        cur = await db.execute(
            """
            SELECT device, level, setpoint, output, time
            FROM water_readings
            WHERE time >= ? AND time <= ?
            ORDER BY time ASC
            LIMIT ?
            """,
            (start, end, limit),
        )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Retention / maintenance ─────────────────────────────


async def cleanup_old_data() -> dict[str, int | str]:
    """Delete rows older than retention_days. Keeps disk under control."""
    cutoff = (now_colombo() - timedelta(days=settings.retention_days)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    db = await get_db()
    cur1 = await db.execute("DELETE FROM pressure_readings WHERE time < ?", (cutoff,))
    cur2 = await db.execute("DELETE FROM water_readings WHERE time < ?", (cutoff,))
    await db.commit()
    # Reclaim space occasionally
    await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return {
        "pressure_deleted": cur1.rowcount,
        "water_deleted": cur2.rowcount,
        "cutoff": cutoff,
    }


async def db_stats() -> dict[str, Any]:
    db = await get_db()
    path = Path(settings.database_path)
    size_mb = path.stat().st_size / (1024 * 1024) if path.exists() else 0

    async def count(table: str) -> int:
        cur = await db.execute(f"SELECT COUNT(*) FROM {table}")
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    return {
        "pressure_rows": await count("pressure_readings"),
        "water_rows": await count("water_readings"),
        "device_status_rows": await count("device_status"),
        "db_size_mb": round(size_mb, 2),
        "retention_days": settings.retention_days,
        "path": str(path.resolve()),
    }

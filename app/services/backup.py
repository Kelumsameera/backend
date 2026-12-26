"""
Daily compressed copy of the database.

VACUUM INTO on its own connection takes a consistent copy while the pollers keep
writing. Put BACKUP_DIR on another disk or a network share: a copy on the same
disk does not survive the disk failing.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import re
import shutil
import sqlite3
from pathlib import Path

from app.config import settings
from app.db import database as db
from app.services import notify

log = logging.getLogger("backup")

NAME = re.compile(r"modbus-\d{4}-\d{2}-\d{2}\.db\.gz")
CHECK_SECONDS = 600

_lock = asyncio.Lock()
last_error: str | None = None


def folder() -> Path:
    custom = settings.backup_dir.strip()
    return Path(custom) if custom else Path(settings.database_path).parent / "backups"


def files() -> list[Path]:
    """Finished backups, newest first."""
    if not folder().is_dir():
        return []
    return sorted((p for p in folder().iterdir() if NAME.fullmatch(p.name)), reverse=True)


def _make(day: str) -> Path:
    source, target_dir = Path(settings.database_path), folder()
    target_dir.mkdir(parents=True, exist_ok=True)
    size, free = source.stat().st_size, shutil.disk_usage(target_dir).free
    if free < size * 2 + 200_000_000:
        raise OSError(f"not enough free disk space ({free // 1_000_000} MB left)")

    copy, packed = target_dir / "backup.tmp.db", target_dir / "backup.tmp.gz"
    target = target_dir / f"modbus-{day}.db.gz"
    try:
        copy.unlink(missing_ok=True)
        connection = sqlite3.connect(source, timeout=30)
        try:
            connection.execute("VACUUM INTO ?", (str(copy),))
        finally:
            connection.close()
        connection = sqlite3.connect(copy)
        try:
            result = connection.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            connection.close()
        if result != "ok":
            raise OSError(f"the copy is damaged: {result}")
        with copy.open("rb") as src, gzip.open(packed, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        packed.replace(target)
    finally:
        copy.unlink(missing_ok=True)
        packed.unlink(missing_ok=True)

    for old in files()[max(1, settings.backup_keep):]:
        old.unlink()
    return target


async def run() -> Path:
    global last_error
    async with _lock:
        try:
            path = await asyncio.to_thread(_make, db.now_str()[:10])
        except Exception as e:
            last_error = f"{db.now_str()}: {e}"
            raise
        last_error = None
        log.info("Backup saved: %s (%.1f MB)", path, path.stat().st_size / 1e6)
        return path


async def backup_loop() -> None:
    reported = ""
    await asyncio.sleep(120)
    while True:
        now = db.now_colombo()
        day = now.strftime("%Y-%m-%d")
        try:
            newest = files()
            due = not newest or newest[0].name < f"modbus-{day}.db.gz"
            if due and (not newest or now.hour >= settings.backup_hour):
                await run()
        except Exception as e:
            log.error("Backup failed: %s", e)
            if reported != day:
                reported = day
                notify.send("[ALERT] Database backup failed", str(e))
        await asyncio.sleep(CHECK_SECONDS)


def status() -> dict:
    return {
        "folder": str(folder()),
        "separate_folder": bool(settings.backup_dir.strip()),
        "keep": settings.backup_keep,
        "last_error": last_error,
        "files": [{"name": p.name, "size": p.stat().st_size} for p in files()],
    }

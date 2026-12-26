from __future__ import annotations

import time
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import FileResponse

from app.db import database as db
from app.services import backup, notify, pollers, reports

router = APIRouter()


# ── Realtime snapshots ──────────────────────────────────


@router.get("/health")
async def health():
    return {"status": "up"}


@router.get("/device-status")
async def device_status(device: str | None = Query(None)):
    return await db.query_device_status(device)


@router.get("/realtime/pressure")
async def realtime_pressure():
    return {
        "devices": pollers.latest_pressure,
        "status": pollers.pressure_status,
        "time": db.now_str(),
    }


@router.get("/realtime/water")
async def realtime_water(device: str | None = Query(None)):
    if device:
        snap = pollers.latest_fy600_devices.get(device)
        if not snap:
            raise HTTPException(404, f"FY600 device not found: {device}")
        return {**snap, "time": db.now_str()}
    return {"devices": pollers.latest_fy600_devices, "time": db.now_str()}


@router.get("/fy600")
async def fy600_compat():
    """Backward-compatible snapshot for older clients."""
    w = pollers.latest_water
    return {
        "pv": w["level"],
        "sv": w["setpoint"],
        "output": w["output"],
        "status": w["status"],
    }


# ── History (frontend contract) ─────────────────────────


@router.get("/pressure/database/filter")
async def pressure_filter(
    start: str = Query(..., description="YYYY-MM-DD HH:MM:SS"),
    end: str = Query(..., description="YYYY-MM-DD HH:MM:SS"),
    device: str | None = Query(None),
):
    _validate_range(start, end)
    rows = await db.query_pressure(start, end, device=device)
    return rows


@router.get("/water-tank/database/filter")
async def water_filter(
    start: str = Query(..., description="YYYY-MM-DD HH:MM:SS"),
    end: str = Query(..., description="YYYY-MM-DD HH:MM:SS"),
    device: str | None = Query(None),
):
    _validate_range(start, end)
    # Frontend expects { device, value, time } — value = level
    return await db.query_water(start, end, device=device)


@router.get("/pressure/trend")
async def pressure_trend(minutes: int = Query(60, ge=30, le=1440)):
    return await db.query_pressure_trend(minutes)


@router.get("/water-tank/trend")
async def water_trend(minutes: int = Query(60, ge=30, le=1440)):
    return await db.query_water_trend(minutes)


@router.get("/water-tank/consumption")
async def water_consumption(
    device: str = Query(...),
    max_height: float = Query(..., gt=0, le=10000),
):
    return await db.query_water_consumption(device, max_height)


@router.get("/water-tank/database/filter/full")
async def water_filter_full(
    start: str = Query(...),
    end: str = Query(...),
    device: str | None = Query(None),
):
    _validate_range(start, end)
    return await db.query_water_full(start, end, device=device)


@router.get("/chart/{source}")
async def chart(
    source: Literal["pressure", "water"],
    start: str = Query(...),
    end: str = Query(...),
    device: str = Query(...),
    points: int = Query(2000, ge=100, le=5000),
):
    _validate_range(start, end)
    try:
        datetime.fromisoformat(start), datetime.fromisoformat(end)
    except ValueError:
        raise HTTPException(400, "Invalid datetime format. Use YYYY-MM-DD HH:MM:SS")
    return await db.query_chart(f"{source}_readings", start, end, device, points)


# ── Alerts ──────────────────────────────────────────────


@router.get("/alerts")
async def alert_history(start: str = Query(...), end: str = Query(...)):
    _validate_range(start, end)
    return await db.query_alerts(start, end)


@router.get("/notifications")
async def notification_channels():
    return notify.channels()


_last_test = -60.0


@router.post("/notifications/test")
async def notification_test():
    global _last_test
    if not any(notify.channels().values()):
        raise HTTPException(409, "No Telegram or email settings on the server yet")
    if time.monotonic() - _last_test < 30:
        raise HTTPException(429, "Wait 30 seconds between test messages")
    _last_test = time.monotonic()
    return await notify.send_now("Flexicare Monitoring test", f"Phone alerts work. {db.now_str()}")


# ── Reports ─────────────────────────────────────────────


@router.get("/reports")
async def report_list():
    return [{"name": p.name, "size": p.stat().st_size} for p in reports.files()]


@router.get("/reports/build")
async def report_build(period: Literal["day", "month"], day: date = Query(..., alias="date")):
    result = await reports.build(period, day)
    if result is None:
        raise HTTPException(404, "No readings in that period")
    name, content = result
    headers = {"Content-Disposition": f'attachment; filename="{name}"'}
    return Response(content, media_type="application/pdf", headers=headers)


@router.get("/reports/{name}")
async def report_file(name: str):
    path = reports.folder() / name
    if not reports.NAME.fullmatch(name) or not path.is_file():
        raise HTTPException(404, "Report not found")
    return FileResponse(path, media_type="application/pdf", filename=name)


# ── Backups ─────────────────────────────────────────────


@router.get("/backups")
async def backup_list():
    return backup.status()


@router.post("/backups")
async def backup_now():
    try:
        await backup.run()
    except Exception as e:
        raise HTTPException(500, f"Backup failed: {e}")
    return backup.status()


@router.get("/backups/{name}")
async def backup_file(name: str):
    path = backup.folder() / name
    if not backup.NAME.fullmatch(name) or not path.is_file():
        raise HTTPException(404, "Backup not found")
    return FileResponse(path, media_type="application/gzip", filename=name)


# ── Aliases matching old Flask paths (optional) ─────────


@router.get("/modbus/database/filter")
async def modbus_filter_alias(
    start: str = Query(...), end: str = Query(...), device: str | None = Query(None)
):
    _validate_range(start, end)
    return await db.query_pressure(start, end, device=device)


@router.get("/fy600/database/filter")
async def fy600_filter_alias(
    start: str = Query(...), end: str = Query(...), device: str | None = Query(None)
):
    _validate_range(start, end)
    return await db.query_water(start, end, device=device)


# ── Ops ─────────────────────────────────────────────────


@router.get("/stats")
async def stats():
    return await db.db_stats()


@router.post("/admin/cleanup")
async def force_cleanup():
    return await db.cleanup_old_data()


def _validate_range(start: str, end: str) -> None:
    if len(start) < 16 or len(end) < 16:
        raise HTTPException(400, "Invalid datetime format. Use YYYY-MM-DD HH:MM:SS")
    if end < start:
        raise HTTPException(400, "end must be after start")

"""Daily and monthly PDF reports: min, average, max, limits, water usage and alerts."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.config import DEVICE_LABELS, TANKS, settings
from app.db import database as db
from app.services import notify

log = logging.getLogger("reports")

NAME = re.compile(r"(daily_\d{4}-\d{2}-\d{2}|monthly_\d{4}-\d{2})\.pdf")
CHECK_SECONDS = 300


def folder() -> Path:
    return Path(settings.database_path).parent / "reports"


def files() -> list[Path]:
    if not folder().is_dir():
        return []
    found = [p for p in folder().iterdir() if NAME.fullmatch(p.name)]
    return sorted(found, key=lambda p: p.name.split("_")[1], reverse=True)


def period_of(kind: str, day: date) -> tuple[date, date, str]:
    """First day, day after the last, and file name of the day or month that holds `day`."""
    if kind == "day":
        return day, day + timedelta(days=1), f"daily_{day:%Y-%m-%d}.pdf"
    first = day.replace(day=1)
    return first, (first + timedelta(days=32)).replace(day=1), f"monthly_{first:%Y-%m}.pdf"


def collect(first: date, after: date) -> dict[str, Any]:
    """Runs on its own read connection, so a long month does not hold up the pollers."""
    span = (f"{first} 00:00:00", f"{after} 00:00:00")
    connection = sqlite3.connect(settings.database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        pressure = connection.execute(
            """
            SELECT device, substr(time, 1, 10) AS day, COUNT(*) AS n, MIN(value) AS low,
                   AVG(value) AS mean, MAX(value) AS high, SUM(value < ? OR value > ?) AS outside
            FROM pressure_readings WHERE time >= ? AND time < ? GROUP BY device, day
            """,
            (settings.pressure_min_pa, settings.pressure_max_pa, *span),
        ).fetchall()
        water = []
        for device, tank in TANKS.items():
            # Same rule as the Water page: drops between readings at most 5 minutes apart
            water += connection.execute(
                """
                WITH r AS (
                    SELECT id, time, level, MIN(?, MAX(0, level)) AS lv FROM water_readings
                    WHERE device = ? AND time >= ? AND time < ?
                ), c AS (
                    SELECT time, level, lv, LAG(lv) OVER w AS prev, LAG(time) OVER w AS prev_time
                    FROM r WINDOW w AS (ORDER BY time, id)
                )
                SELECT ? AS device, substr(time, 1, 10) AS day, COUNT(*) AS n, MIN(level) AS low,
                       AVG(level) AS mean, MAX(level) AS high,
                       SUM(CASE WHEN prev > lv
                                 AND strftime('%s', time) - strftime('%s', prev_time) <= 300
                                THEN prev - lv ELSE 0 END) AS used
                FROM c GROUP BY day
                """,
                (tank["max_height_cm"], device, *span, device),
            ).fetchall()
        alerts = connection.execute(
            """
            SELECT * FROM alert_events WHERE started < ? AND (ended IS NULL OR ended >= ?)
            ORDER BY started
            """,
            (span[1], span[0]),
        ).fetchall()
    finally:
        connection.close()
    return {
        "pressure": [dict(r) for r in pressure],
        "water": [dict(r) for r in water],
        "alerts": [dict(r) for r in alerts],
    }


def _total(rows: list[dict], extra: str) -> dict[str, float] | None:
    n = sum(r["n"] for r in rows)
    if not n:
        return None
    return {
        "n": n,
        "low": min(r["low"] for r in rows),
        "mean": sum(r["mean"] * r["n"] for r in rows) / n,
        "high": max(r["high"] for r in rows),
        extra: sum(r[extra] or 0 for r in rows),
    }


def _used(device: str, cm: float) -> str:
    liters = TANKS[device]["capacity_liters"]
    if not liters:
        return f"{cm:.1f} cm"
    return f"{cm * liters / TANKS[device]['max_height_cm']:,.0f} L ({cm:.1f} cm)"


def render(kind: str, first: date, after: date, data: dict[str, Any]) -> bytes:
    from fpdf import FPDF  # loaded only when a report is made, to keep memory low

    class Report(FPDF):
        def footer(self):
            self.set_y(-12)
            self.set_font("Helvetica", size=8)
            self.set_text_color(120)
            self.cell(0, 6, f"Created {db.now_str()}  |  Page {self.page_no()}/{{nb}}", align="C")

    pdf = Report()
    pdf.set_auto_page_break(True, 16)
    pdf.add_page()

    def heading(text: str) -> None:
        pdf.ln(5)
        pdf.set_font("Helvetica", "B", 12)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(0, 8, text, new_x="LMARGIN", new_y="NEXT")

    def note(text: str) -> None:
        pdf.set_font("Helvetica", size=9)
        pdf.set_text_color(100)
        pdf.multi_cell(0, 5, text, new_x="LMARGIN", new_y="NEXT")

    def table(header: list[str], rows: list[list[str]], widths: tuple[int, ...]) -> None:
        from fpdf.fonts import FontFace

        pdf.set_font("Helvetica", size=9)
        pdf.set_text_color(30)
        pdf.set_draw_color(203, 213, 225)
        style = FontFace(emphasis="BOLD", color=255, fill_color=(30, 41, 59))
        with pdf.table(col_widths=widths, headings_style=style, line_height=6) as t:
            for row in [header, *rows]:
                line = t.row()
                for text in row:
                    line.cell(text.encode("latin-1", "replace").decode("latin-1"))

    pdf.set_font("Helvetica", "B", 17)
    pdf.cell(0, 9, "Flexicare Lanka - Environmental Report", new_x="LMARGIN", new_y="NEXT")
    title = f"Daily report: {first:%d %B %Y}" if kind == "day" else f"Monthly report: {first:%B %Y}"
    if after > db.now_colombo().date():
        title += f" (until {db.now_str()[:16]})"
    pdf.set_font("Helvetica", size=11)
    pdf.set_text_color(80)
    pdf.cell(0, 7, title, new_x="LMARGIN", new_y="NEXT")

    by_device: dict[str, list[dict]] = {}
    for row in data["pressure"] + data["water"]:
        by_device.setdefault(row["device"], []).append(row)
    rooms = [d for d in DEVICE_LABELS if d not in TANKS]

    heading("Clean room pressure (Pa)")
    rows = []
    for device in rooms:
        t = _total(by_device.get(device, []), "outside")
        rows.append(
            [DEVICE_LABELS[device]]
            + ([f"{t['low']:.1f}", f"{t['mean']:.1f}", f"{t['high']:.1f}",
                f"{100 * t['outside'] / t['n']:.1f}%", f"{t['n']:,}"] if t else ["-"] * 5)
        )
    table(["Room", "Min", "Average", "Max", "Outside limits", "Readings"], rows, (34, 12, 13, 12, 16, 13))
    note(f"Limits: {settings.pressure_min_pa:g} to {settings.pressure_max_pa:g} Pa. "
         "Outside limits is the share of saved readings.")

    heading("Water tanks")
    rows = []
    for device in TANKS:
        t = _total(by_device.get(device, []), "used")
        rows.append(
            [DEVICE_LABELS[device]]
            + ([f"{t['low']:.1f}", f"{t['mean']:.1f}", f"{t['high']:.1f}",
                _used(device, t["used"]), f"{t['n']:,}"] if t else ["-"] * 5)
        )
    table(["Tank", "Min cm", "Average cm", "Max cm", "Water used", "Readings"], rows, (26, 12, 14, 12, 23, 13))
    note("Water used is the total drop in level; water used while a tank is filling is not counted.")

    heading(f"Alerts ({len(data['alerts'])})")
    if data["alerts"]:
        table(
            ["Alert", "Started", "Ended", "Worst value"],
            [[a["message"], a["started"], a["ended"] or "Still open",
              "-" if a["worst"] is None else f"{a['worst']:.1f} {a['unit']}"] for a in data["alerts"]],
            (42, 21, 21, 16),
        )
    else:
        note("No alerts recorded in this period.")

    if kind == "month":
        for device in DEVICE_LABELS:
            days = sorted(by_device.get(device, []), key=lambda r: r["day"])
            if not days:
                continue
            tank = device in TANKS
            heading(f"{DEVICE_LABELS[device]}, day by day ({'cm' if tank else 'Pa'})")
            table(
                ["Date", "Min", "Average", "Max", "Water used" if tank else "Outside limits"],
                [[r["day"], f"{r['low']:.1f}", f"{r['mean']:.1f}", f"{r['high']:.1f}",
                  _used(device, r["used"] or 0) if tank else f"{100 * r['outside'] / r['n']:.1f}%"]
                 for r in days],
                (24, 16, 16, 16, 28),
            )
    return bytes(pdf.output())


async def build(kind: str, day: date) -> tuple[str, bytes] | None:
    """File name and PDF, or None when there are no readings in the period."""
    first, after, name = period_of(kind, day)
    data = await asyncio.to_thread(collect, first, after)
    if not data["pressure"] and not data["water"]:
        return None
    return name, await asyncio.to_thread(render, kind, first, after, data)


async def make_due(now: datetime) -> list[Path]:
    """Save yesterday's and last month's report if they are missing."""
    made = []
    for kind, day in (
        ("day", now.date() - timedelta(days=1)),
        ("month", now.date().replace(day=1) - timedelta(days=1)),
    ):
        path = folder() / period_of(kind, day)[2]
        if path.exists():
            continue
        result = await build(kind, day)
        if result is None:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(result[1])
        temporary.replace(path)
        log.info("Report saved: %s", path)
        made.append(path)
    return made


async def report_loop() -> None:
    await asyncio.sleep(90)
    checked: date | None = None
    while True:
        now = db.now_colombo()
        # A few minutes after midnight, so the last readings of the day are in
        if checked != now.date() and (now.hour, now.minute) >= (0, 5):
            try:
                for path in await make_due(now):
                    kind = "Daily" if path.name.startswith("daily") else "Monthly"
                    notify.send(f"{kind} report {path.stem.split('_')[1]}", "", path)
                checked = now.date()
            except Exception as e:
                log.error("Report failed: %s", e)
        await asyncio.sleep(CHECK_SECONDS)

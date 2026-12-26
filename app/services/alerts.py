"""
Alert engine: watches the latest readings, keeps the alert history and notifies.

An alert opens when a problem lasts ALERT_CONFIRM_SECONDS and closes when the
reading stays normal for ALERT_CLEAR_SECONDS, so a value that hovers around a
limit makes one alert, not hundreds of messages.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Iterator

from app.config import DEVICE_LABELS, TANKS, settings
from app.db import database as db
from app.services import notify, pollers

log = logging.getLogger("alerts")

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
WORST_SAVE_SECONDS = 60


@dataclass
class Check:
    device: str
    kind: str  # low | high | offline
    active: bool | None  # None: cannot tell now (no reading), leave the alert as it is
    value: float | None = None
    limit: float | None = None
    unit: str = ""
    confirm: float | None = None

    @property
    def key(self) -> str:
        return f"{self.device}:{self.kind}"

    @property
    def title(self) -> str:
        label = DEVICE_LABELS.get(self.device, self.device)
        if self.kind == "offline":
            return f"{label} sensor is OFFLINE"
        return f"{label} {'level' if self.device in TANKS else 'pressure'} is {self.kind}"


@dataclass
class State:
    pending: datetime | None = None
    clearing: datetime | None = None
    event_id: int | None = None
    started: datetime | None = None
    worst: float | None = None
    worst_saved: datetime | None = None


_states: dict[str, State] = {}


def checks() -> Iterator[Check]:
    for device in pollers.latest_pressure:
        status = pollers.pressure_status.get(device)
        # The poller already waited before it reported OFFLINE
        yield Check(device, "offline", None if status is None else status == "OFFLINE", confirm=0)
        value = pollers.latest_pressure[device] if status == "ONLINE" else None
        low, high = settings.pressure_min_pa, settings.pressure_max_pa
        yield Check(device, "low", None if value is None else value < low, value, low, "Pa")
        yield Check(device, "high", None if value is None else value > high, value, high, "Pa")
    for device, tank in TANKS.items():
        row = pollers.latest_fy600_devices.get(device)
        online = None if row is None else row["status"] == "ONLINE"
        yield Check(device, "offline", None if online is None else not online)
        value = row["level"] if online else None
        limit = tank["max_height_cm"] * settings.tank_low_percent / 100
        yield Check(device, "low", None if value is None else value < limit, value, limit, "cm")


def _duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 1:
        return f"{round(seconds)} s"
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


async def _open(check: Check, state: State, now: datetime) -> None:
    started = state.pending or now
    state.event_id = await db.insert_alert(
        check.device, check.kind, check.title, state.worst, check.limit, check.unit,
        started.strftime(TIME_FORMAT),
    )
    state.started, state.worst_saved, state.pending = started, now, None
    log.warning("ALERT %s (%s)", check.title, check.value)
    text = f"Since {started.strftime(TIME_FORMAT)}"
    if check.value is not None:
        text = f"Now {check.value:.1f} {check.unit} (limit {check.limit:.0f} {check.unit})\n{text}"
    notify.send(f"[ALERT] {check.title}", text)


async def _close(check: Check, state: State) -> None:
    ended = state.clearing
    await db.update_alert(state.event_id, state.worst, ended.strftime(TIME_FORMAT))
    text = ""
    if state.started:
        text = f"Lasted {_duration((ended - state.started).total_seconds())}"
    if state.worst is not None:
        word = "Lowest" if check.kind == "low" else "Highest"
        text += f"\n{word} {state.worst:.1f} {check.unit}"
    log.warning("Alert over: %s", check.title)
    _states[check.key] = State()
    notify.send(f"[OK] Over: {check.title}", text)


async def tick(now: datetime) -> None:
    for check in checks():
        state = _states.setdefault(check.key, State())
        if check.active is None:
            state.pending = state.clearing = None
            continue
        if check.active:
            state.clearing = None
            if check.value is not None:
                pick = min if check.kind == "low" else max
                state.worst = check.value if state.worst is None else pick(state.worst, check.value)
            if state.event_id is None:
                state.pending = state.pending or now
                wait = settings.alert_confirm_seconds if check.confirm is None else check.confirm
                if (now - state.pending).total_seconds() >= wait:
                    await _open(check, state, now)
            elif state.worst is not None and (
                state.worst_saved is None
                or (now - state.worst_saved).total_seconds() >= WORST_SAVE_SECONDS
            ):
                await db.update_alert(state.event_id, state.worst)
                state.worst_saved = now
        elif state.event_id is None:
            state.pending = state.worst = None
        else:
            state.clearing = state.clearing or now
            if (now - state.clearing).total_seconds() >= settings.alert_clear_seconds:
                await _close(check, state)


async def restore() -> None:
    """Continue the alerts that were open when the backend stopped."""
    for row in await db.query_open_alerts():
        _states[f"{row['device']}:{row['kind']}"] = State(
            event_id=row["id"],
            started=datetime.strptime(row["started"], TIME_FORMAT).replace(tzinfo=db.COLOMBO),
            worst=row["worst"],
        )


async def alert_loop() -> None:
    restored = False
    while True:
        try:
            if not restored:
                await restore()
                restored = True
            await tick(db.now_colombo())
        except Exception as e:
            log.error("Alert check failed: %s", e)
        await asyncio.sleep(1)

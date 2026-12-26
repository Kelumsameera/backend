import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.services import pollers


class TestSaveInterval(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        pollers._saved_slot.clear()
        pollers._saved_status.clear()
        pollers.pressure_status.clear()
        for p in (
            patch.multiple(
                pollers.db,
                insert_pressure=AsyncMock(),
                insert_water=AsyncMock(),
                upsert_device_status=AsyncMock(),
            ),
            patch.object(pollers.settings, "db_save_interval_seconds", 60),
        ):
            p.start()
            self.addCleanup(p.stop)

    async def test_saves_each_device_once_per_minute(self):
        for now in range(600, 720, 2):  # two minutes of 2 s polls
            with patch.object(pollers, "_save_slot", return_value=now // 60):
                await pollers._save_pressure("production", 8.1, "t")
                await pollers._save_pressure("assembly", 8.5, "t")
                await pollers._save_water("main_tank", 117.2, 0, 100, "t")
        self.assertEqual(4, pollers.db.insert_pressure.await_count)
        self.assertEqual(2, pollers.db.insert_water.await_count)

    async def test_failed_save_is_retried_on_next_poll(self):
        pollers.db.insert_pressure.side_effect = [OSError("locked"), None]
        with patch.object(pollers, "_save_slot", return_value=10):
            with self.assertRaises(OSError):
                await pollers._save_pressure("production", 8.1, "t")
            await pollers._save_pressure("production", 8.1, "t")
        self.assertEqual(2, pollers.db.insert_pressure.await_count)

    async def test_status_change_is_saved_immediately(self):
        with patch.object(pollers, "_save_slot", return_value=10):
            for status in ("ONLINE", "ONLINE", "OFFLINE", "OFFLINE", "ONLINE"):
                await pollers._save_status("main_tank", "main_tank", status)
        self.assertEqual(3, pollers.db.upsert_device_status.await_count)

    async def test_slow_gauge_does_not_delay_the_other(self):
        seen = []

        async def read(host, **_):
            await asyncio.sleep(5 if host == "slow" else 0)
            return 1.0

        async def emit(event, data):
            if event == "modbus_update":
                seen.append(data["device"])

        with patch.multiple(
            pollers.settings,
            pressure_production_ip="slow",
            pressure_assembly_ip="fast",
            pressure_poll_interval=0.01,
        ), patch.object(pollers, "MIN_POLL_GAP", 0.01), patch.object(
            pollers.modbus, "read_float32", read
        ):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(pollers.pressure_loop(emit), 0.5)
        self.assertGreater(seen.count("assembly_clean_room"), 3)
        self.assertNotIn("production_clean_room", seen)

    async def test_silent_gauge_goes_offline_and_recovers(self):
        events = []
        started = asyncio.get_running_loop().time()

        async def read(**_):
            t = asyncio.get_running_loop().time() - started
            return None if 0.1 < t < 0.4 else 8.0

        async def emit(event, data):
            if event == "pressure_status":
                events.append(data["status"])

        with patch.multiple(
            pollers.settings,
            pressure_poll_interval=0.01,
            pressure_offline_after_seconds=0.1,
        ), patch.object(pollers, "MIN_POLL_GAP", 0.01), patch.object(
            pollers.modbus, "read_float32", read
        ):
            device = {"name": "production", "ip": "x", "unit": 1}
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(pollers._poll_single_pressure(device, emit), 0.7)
        self.assertEqual(["ONLINE", "OFFLINE", "ONLINE"], events)

    def test_read_time_is_part_of_the_interval(self):
        with patch.object(pollers.time, "monotonic", return_value=100.4):
            self.assertAlmostEqual(0.6, pollers._next_delay(100.0, 1.0))
            self.assertEqual(pollers.MIN_POLL_GAP, pollers._next_delay(98.0, 1.0))


if __name__ == "__main__":
    unittest.main()

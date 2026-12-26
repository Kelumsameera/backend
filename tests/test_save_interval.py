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


if __name__ == "__main__":
    unittest.main()

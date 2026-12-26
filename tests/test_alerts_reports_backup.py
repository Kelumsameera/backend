import gzip
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.db import database as db
from app.services import alerts, backup, notify, pollers, reports

T0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=db.COLOMBO)


class WithDatabase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.sent = []
        for p in (
            patch.multiple(db.settings, database_path=str(self.folder / "t.db"), backup_dir="", backup_keep=2),
            patch.object(notify, "send", lambda subject, *a: self.sent.append(subject)),
            patch.dict(pollers.latest_pressure, {"production_clean_room": 20.0, "assembly_clean_room": 20.0}),
            patch.dict(pollers.pressure_status, {"production_clean_room": "ONLINE", "assembly_clean_room": "ONLINE"}),
            patch.dict(pollers.latest_fy600_devices, {}, clear=True),
            patch.dict(alerts._states, {}, clear=True),
        ):
            p.start()
            self.addCleanup(p.stop)
        await db.get_db()
        self.addAsyncCleanup(db.close_db)

    async def run_ticks(self, start, values):
        for i, value in enumerate(values):
            pollers.latest_pressure["assembly_clean_room"] = value
            await alerts.tick(T0 + timedelta(seconds=start + i))

    async def history(self):
        return await db.query_alerts("2026-12-01 00:00:00", "2026-12-31 00:00:00")


class TestAlerts(WithDatabase):
    async def test_short_dip_is_ignored(self):
        await self.run_ticks(0, [4.0] * 8 + [20.0] * 5)
        self.assertEqual([], await self.history())

    async def test_low_pressure_is_recorded_once_and_closed(self):
        # Hovers around the 5 Pa limit, then recovers for good
        await self.run_ticks(0, [4.5] * 15 + [5.2, 4.1] * 40 + [20.0] * 70)
        rows = await self.history()
        self.assertEqual(1, len(rows))
        self.assertEqual("2026-12-20 10:00:00", rows[0]["started"])
        self.assertEqual("2026-12-20 10:01:35", rows[0]["ended"])
        self.assertEqual(4.1, rows[0]["worst"])
        self.assertEqual(2, len(self.sent))

    async def test_offline_does_not_close_a_pressure_alert(self):
        await self.run_ticks(0, [4.0] * 15)
        pollers.pressure_status["assembly_clean_room"] = "OFFLINE"
        await self.run_ticks(15, [4.0] * 100)
        self.assertEqual({"low": None, "offline": None}, {r["kind"]: r["ended"] for r in await self.history()})

    async def test_open_alert_survives_a_restart(self):
        await self.run_ticks(0, [4.0] * 15)
        alerts._states.clear()
        await alerts.restore()
        await self.run_ticks(20, [4.0] * 15 + [20.0] * 70)
        self.assertEqual(["2026-12-20 10:00:35"], [r["ended"] for r in await self.history()])
        self.assertEqual(2, len(self.sent))

    async def test_low_tank(self):
        pollers.latest_fy600_devices["main_tank"] = {"status": "ONLINE", "level": 32.0}
        await self.run_ticks(0, [20.0] * 12)
        self.assertEqual(["Main Tank level is low"], [r["message"] for r in await self.history()])


class TestReportsAndBackup(WithDatabase):
    async def fill(self):
        for i, (pa, cm) in enumerate([(10, 100.0), (2, 98.35), (18, 99.0), (10, 98.0)]):
            ts = f"2026-12-20 10:0{i}:00"
            await db.insert_pressure("assembly_clean_room", pa, ts)
            await db.insert_water(cm, 0, 0, "main_tank", ts)

    async def test_report_numbers(self):
        await self.fill()
        data = reports.collect(date(2026, 12, 20), date(2026, 12, 21))
        room = data["pressure"][0]
        self.assertEqual((2, 10, 18, 1), (room["low"], room["mean"], room["high"], room["outside"]))
        self.assertAlmostEqual(2.65, data["water"][0]["used"])  # the refill is not counted
        self.assertEqual("321 L (2.6 cm)", reports._used("main_tank", 2.649))
        self.assertEqual("2.6 cm", reports._used("pump_house_tank", 2.649))

    async def test_due_reports_are_made_once(self):
        await self.fill()
        now = datetime(2027, 1, 1, 0, 6, tzinfo=db.COLOMBO)
        self.assertEqual(["monthly_2026-12.pdf"], [p.name for p in await reports.make_due(now)])
        self.assertEqual([], await reports.make_due(now))
        now = datetime(2026, 12, 21, 0, 6, tzinfo=db.COLOMBO)
        made = await reports.make_due(now)
        self.assertEqual(["daily_2026-12-20.pdf"], [p.name for p in made])
        self.assertTrue(made[0].read_bytes().startswith(b"%PDF"))

    async def test_backup_can_be_restored_and_old_ones_go(self):
        await self.fill()
        backup.folder().mkdir()
        for day in ("2020-01-01", "2020-01-02", "2020-01-03"):
            (backup.folder() / f"modbus-{day}.db.gz").write_bytes(b"old")
        (backup.folder() / "notes.txt").write_text("not a backup")
        path = await backup.run()
        self.assertEqual([path.name, "modbus-2020-01-03.db.gz"], [p.name for p in backup.files()])
        self.assertTrue((backup.folder() / "notes.txt").exists())
        restored = self.folder / "restored.db"
        restored.write_bytes(gzip.decompress(path.read_bytes()))
        connection = sqlite3.connect(restored)
        self.assertEqual(4, connection.execute("SELECT COUNT(*) FROM pressure_readings").fetchone()[0])
        connection.close()

    async def test_chart_keeps_extremes(self):
        await self.fill()
        rows = await db.query_chart(
            "pressure_readings", "2026-12-01 00:00:00", "2026-12-31 00:00:00", "assembly_clean_room", 100
        )
        self.assertEqual([(2, 18, 4)], [(r["low"], r["high"], r["n"]) for r in rows])


class TestNotify(unittest.IsolatedAsyncioTestCase):
    async def test_failure_reason_never_holds_the_token(self):
        def fail(*_):
            raise ValueError("https://api.telegram.org/botSECRET/sendMessage")

        with patch.multiple(notify.settings, telegram_bot_token="SECRET", telegram_chat_id="1", smtp_host=""), \
                patch.dict(notify._SENDERS, telegram=fail):
            self.assertEqual({"telegram": "ValueError"}, await notify.send_now("s", "t"))


if __name__ == "__main__":
    unittest.main()

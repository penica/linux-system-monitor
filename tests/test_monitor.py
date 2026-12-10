"""Unit tests for the Linux system monitor logic that matters most.

Run from the source directory:  python3 -I -m unittest discover -s tests -v
(install.sh runs them before installing anything.)
"""

import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

SOURCE = Path(__file__).resolve().parent.parent
os.environ["COLLECT_PATH"] = str(SOURCE)
sys.path.insert(0, str(SOURCE))

import linux_system_monitor_collect as collect  # noqa: E402


def load(filename, name):
    spec = importlib.util.spec_from_file_location(name, SOURCE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


alerts = load("linux-system-monitor-alerts.py", "alerts")
helper = load("linux-system-monitor-helper.py", "helper")
web = load("linux-system-monitor-web.py", "web")


def local(*parts):
    return time.mktime(tuple(parts) + (0,) * (6 - len(parts)) + (0, 0, -1))


class Thresholds(unittest.TestCase):
    def test_valid_values_pass(self):
        clean, errors = collect.validate_thresholds({"fs_alert_percent": 90, "cpu_temp_alert": 90.5})
        self.assertEqual(errors, [])
        self.assertEqual(clean, {"fs_alert_percent": 90, "cpu_temp_alert": 90.5})

    def test_rejects_unknown_range_and_type(self):
        clean, errors = collect.validate_thresholds(
            {"nope": 1, "fs_alert_percent": 101, "ambient_warn": "hot", "gpu_temp_alert": True,
             "cpu_temp_warn": float("nan")})
        self.assertEqual(clean, {})
        self.assertEqual(len(errors), 5)

    def test_load_overlays_only_valid_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.json"
            path.write_text('{"fs_alert_percent": 90, "cpu_temp_alert": 500}')
            old, collect.THRESHOLDS_FILE = collect.THRESHOLDS_FILE, path
            try:
                values = collect.load_thresholds()
            finally:
                collect.THRESHOLDS_FILE = old
        self.assertEqual(values["fs_alert_percent"], 90)
        self.assertEqual(values["cpu_temp_alert"], collect.THRESHOLDS["cpu_temp_alert"][0])

    def test_missing_or_broken_file_gives_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.json"
            path.write_text("{broken")
            old, collect.THRESHOLDS_FILE = collect.THRESHOLDS_FILE, path
            try:
                values = collect.load_thresholds()
            finally:
                collect.THRESHOLDS_FILE = old
        self.assertEqual(values, {k: v[0] for k, v in collect.THRESHOLDS.items()})


class TimeToFull(unittest.TestCase):
    GIB = 2 ** 30

    def test_steady_loss(self):
        # 10 GiB free, losing 1 GiB every 10 minutes -> about 100 minutes left at the end.
        points = [(t, 10 * self.GIB - t / 600 * self.GIB) for t in range(0, 1800, 60)]
        hours = collect.time_to_full(points)
        self.assertAlmostEqual(hours, (points[-1][1] / self.GIB) * 600 / 3600, places=2)

    def test_flat_growing_and_short_series(self):
        self.assertIsNone(collect.time_to_full([(t, 5e9) for t in range(0, 1800, 60)]))
        self.assertIsNone(collect.time_to_full([(t, 5e9 + t * 1e6) for t in range(0, 1800, 60)]))
        self.assertIsNone(collect.time_to_full([(t, 5e9 - t * 1e7) for t in range(0, 600, 60)]))
        self.assertIsNone(collect.time_to_full([]))

    def test_small_drift_ignored(self):
        # 10 MiB per hour is below the 50 MiB/h minimum.
        points = [(t, 5e9 - t * (10 * 2 ** 20 / 3600)) for t in range(0, 3600, 60)]
        self.assertIsNone(collect.time_to_full(points))


class Heartbeat(unittest.TestCase):
    def test_weekly_monday_nine(self):
        state = {"_heartbeat": {"last_sent": local(2026, 11, 30, 9, 5)}}
        self.assertFalse(alerts.heartbeat_due(state, local(2026, 12, 7, 8, 59)))
        self.assertTrue(alerts.heartbeat_due(state, local(2026, 12, 7, 9, 1)))
        self.assertTrue(alerts.heartbeat_due(state, local(2026, 12, 9, 12)))   # missed Monday: catch up
        state = {"_heartbeat": {"last_sent": local(2026, 12, 7, 9, 1)}}
        self.assertFalse(alerts.heartbeat_due(state, local(2026, 12, 13, 23)))


class Smart(unittest.TestCase):
    def ata(self, reallocated=0, pending=0, uncorrectable=0, passed=True):
        names = {"Reallocated_Sector_Ct": reallocated, "Current_Pending_Sector": pending,
                 "Reported_Uncorrect": uncorrectable}
        return {"smart_status": {"passed": passed}, "temperature": {"current": 35},
                "ata_smart_attributes": {"table": [
                    {"id": i, "name": n, "value": 100, "raw": {"value": v}}
                    for i, (n, v) in enumerate(names.items(), 1)]}}

    def test_clean_drive_passes(self):
        health, temperature, _, _ = helper.summarize(self.ata(), {})
        self.assertEqual((health, temperature), ("PASS", 35))

    def test_baseline_counts_do_not_warn_but_growth_does(self):
        report = self.ata(reallocated=8, uncorrectable=1877)
        _, _, _, counters = helper.summarize(report, {})
        baseline = {"date": "2026-12-05", "counters": {k: v["value"] for k, v in counters.items()}}
        self.assertEqual(helper.summarize(report, baseline)[0], "PASS")
        grown = helper.summarize(self.ata(reallocated=9, uncorrectable=1877), baseline)
        self.assertEqual(grown[0], "WARN")
        self.assertIn("+1", grown[2])

    def test_failed_self_assessment(self):
        self.assertEqual(helper.summarize(self.ata(passed=False), {})[0], "FAIL")

    def test_nvme_wear(self):
        report = {"smart_status": {"passed": True},
                  "nvme_smart_health_information_log": {"percentage_used": 96, "critical_warning": 0}}
        self.assertEqual(helper.summarize(report, {})[0], "WARN")


class HistoryTiers(unittest.TestCase):
    def test_rollups_and_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = web.History(Path(tmp) / "h.db")
            self.addCleanup(history.db.close)
            start = 1_800_000_000 // 900 * 900
            for t in range(start, start + 1800, 2):            # 30 min, value = minute number
                history.add(t, {"x": float((t - start) // 60)})
            history.add(start + 1800, {})
            history.flush(start + 1800)
            history.flush(start + 1800)                          # idempotent
            minutes = history.db.execute("SELECT ts, avg, max FROM m1 ORDER BY ts").fetchall()
            self.assertTrue(minutes)
            for ts, avg, peak in minutes:
                self.assertAlmostEqual(avg, (ts - start) // 60)
                self.assertEqual(avg, peak)
            quarters = history.db.execute("SELECT ts, avg FROM m15 ORDER BY ts").fetchall()
            self.assertEqual([ts for ts, _ in quarters][:1], [start])
            self.assertAlmostEqual(quarters[0][1], 7.0)        # mean of minutes 0..14
            short = history.query(["x"], 3600, start + 1800)
            self.assertEqual(short["tier"], "s10")
            self.assertTrue(short["series"]["x"])
            long = history.query(["x"], 7 * 86400, start + 1800)
            self.assertEqual(long["tier"], "m1")
            self.assertEqual(history.query(["missing"], 3600, start + 1800)["series"]["missing"], [])


if __name__ == "__main__":
    unittest.main()

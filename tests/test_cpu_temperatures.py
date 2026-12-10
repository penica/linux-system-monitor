"""Synthetic hwmon layouts based on Linux coretemp and k10temp documentation."""
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_monitor import alerts, collect, load, web
import monitor_prometheus

terminal = load("system-monitor.py", "terminal")


class TemperatureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.limits = {name: spec[0] for name, spec in collect.THRESHOLDS.items()}

    def device(self, number, driver, location, channels):
        hwmon = self.root / f"hwmon{number}"
        hwmon.mkdir()
        (hwmon / "name").write_text(driver)
        device = self.root / location
        device.mkdir(exist_ok=True)
        (hwmon / "device").symlink_to(device)
        for channel, (label, raw) in enumerate(channels, 1):
            if label is not None:
                (hwmon / f"temp{channel}_label").write_text(label)
            if raw is not None:
                (hwmon / f"temp{channel}_input").write_text(str(raw))
        return hwmon

    def snapshot(self):
        return collect.cpu_temperatures(self.root)

    def verify_consumers(self, thermal):
        # Use the normal web snapshot builder without starting background services.
        poller = SimpleNamespace(value=None, error=None)
        sampler = SimpleNamespace(device=None, gpu_name=None, filesystems=poller, services=poller,
                                  disk_names=poller, addresses=poller, memory_top=poller, cpu_top=poller)
        current = dict(time=10, cpu={}, memory={}, disks={}, network={}, pressure={},
                       cpu_frequency=(None, None), cpu_temperatures=thermal)
        with patch.object(web, "helper_file", return_value=(None, None)), \
             patch.object(web, "nvidia_status", return_value=([], None)), \
             patch.object(web.monitor_hook_queue, "public_status", return_value={}):
            status, values = web.Sampler.build(sampler, current, current)
        self.assertEqual(status["cpu"]["packages"], thermal["packages"])
        self.assertEqual(values["cpu.temp"], thermal["pkg_temp"])
        self.assertEqual(values.get("cpu.tctl"), thermal["control_temp"])
        self.assertEqual("cpu.tctl" in values, thermal["control_temp"] is not None)
        scrape = monitor_prometheus.render(status, "test", status["time"], 2)
        subprocess.run(["promtool", "check", "metrics"], input=scrape, text=True,
                       capture_output=True, check=True)
        self.assertEqual("sysmon_cpu_package_temperature_celsius " in scrape,
                         thermal["pkg_temp"] is not None)
        with patch.object(alerts, "cpu_temperatures", return_value=thermal), \
             patch.object(alerts, "hwmon_by_name", return_value=[]), \
             patch.object(alerts, "nvidia_status", return_value=([], None)):
            problems = alerts.temperature_problems(self.limits)
        rows = terminal.cpu_temperature_rows(thermal, self.limits)
        return scrape, problems, rows

    def test_intel_single_and_second_hotter(self):
        self.device(2, "coretemp", "coretemp.0", [("Package id 0", 48000), ("Core 0", 45000)])
        t = self.snapshot()
        self.assertEqual((t["pkg_temp"], t["core_temp_max"], t["temp_package"]), (48, 45, "0"))
        self.verify_consumers(t)
        self.device(7, "coretemp", "coretemp.1", [("Package id 1", 98500), ("Core 0", 97500)])
        t = self.snapshot()
        self.assertEqual((t["pkg_temp"], t["core_temp_max"], t["temp_package"]), (98.5, 97.5, "1"))
        scrape, problems, rows = self.verify_consumers(t)
        self.assertIn('kind="package",package="1"} 98.5', scrape)
        self.assertIn("Package id 1", problems["temp:cpu"])
        self.assertIn(("98.5 C", "high"), rows[0])

    def test_die_preferred_then_hottest_ccd(self):
        chip = self.device(1, "k10temp", "0000:00:18.3", [
            ("Tctl", 108000), ("Tdie", 72000), ("Tccd1", 83000), ("Tccd2", 96500)])
        self.limits["cpu_control_temp_alert"] = 80
        t = self.snapshot()
        self.assertEqual((t["pkg_temp"], t["control_temp"], t["temp_label"]), (72, 108, "Tdie"))
        self.assertEqual(t["packages"][0]["ccd_max"], 96.5)
        self.assertIsNone(t["core_temp_max"])
        scrape, problems, _ = self.verify_consumers(t)
        self.assertEqual(problems, {})
        self.assertIn('kind="control",package="0000:00:18.3"} 108', scrape)
        self.assertIn('kind="die",package="0000:00:18.3"} 72', scrape)
        (chip / "temp2_input").write_text("bad")
        t = self.snapshot()
        self.assertEqual((t["temp_label"], t["pkg_temp"]), ("Tccd2", 96.5))
        _, problems, _ = self.verify_consumers(t)
        self.assertEqual(set(problems), {"temp:cpu"})
        self.assertIn("Tccd2", problems["temp:cpu"])

    def test_control_only_labelled_and_legacy(self):
        chip = self.device(3, "k10temp", "0000:00:18.3", [("Tctl", 102000), (None, 127000)])
        t = self.snapshot()
        self.assertEqual(t["temp_kind"], "control")
        self.assertIsNone(t["pkg_temp"])
        self.assertEqual(t["control_temp"], 102)
        scrape, problems, rows = self.verify_consumers(t)
        self.assertIn('kind="control",package="0000:00:18.3"} 102', scrape)
        self.assertEqual(problems, {})
        self.assertIn(("102 C", "dim"), rows[0])
        self.assertIn("CPU alert off", rows[0][-1])
        (chip / "temp1_label").unlink()
        self.assertEqual(t, self.snapshot())
        self.limits["cpu_control_temp_alert"] = 100
        _, problems, rows = self.verify_consumers(t)
        self.assertEqual(set(problems), {"temp:cpu_control"})
        self.assertIn("Tctl", problems["temp:cpu_control"])
        self.assertIn(("102 C", "high"), rows[0])
        self.assertIn("alert at 100 C", rows[0][-1])

    def test_ids_across_renumbering_and_sensor_loss(self):
        a = self.device(0, "k10temp", "0000:00:18.3", [("Tctl", 100000), ("Tdie", 68000)])
        b = self.device(1, "k10temp", "0000:00:19.3", [("Tctl", 93000), ("Tdie", 71000)])
        t = self.snapshot()
        self.assertEqual(t["temp_package"], "0000:00:19.3")
        self.assertEqual(t["control_temp"], 100)
        self.verify_consumers(t)
        a.rename(self.root / "hwmon9")
        self.assertEqual(self.snapshot(), t)
        (b / "temp2_fault").write_text("1")
        (b / "temp1_input").unlink()
        t = self.snapshot()
        self.assertEqual(t["pkg_temp"], 68)
        self.assertIsNone(t["packages"][1]["kind"])
        self.verify_consumers(t)
        (b / "temp1_input").write_text("121000")
        self.limits["cpu_control_temp_alert"] = 110
        t = self.snapshot()
        self.assertEqual((t["temp_kind"], t["control_temp"]), ("die", 121))
        _, problems, _ = self.verify_consumers(t)
        self.assertEqual(problems, {})

    def test_control_only_history(self):
        self.device(1, "k10temp", "0000:00:18.3", [(None, 91500)])
        t = self.snapshot()
        history = web.History(self.root / "history.sqlite")
        self.addCleanup(history.db.close)
        history.add(1000, {"cpu.temp": t["pkg_temp"], "cpu.tctl": t["control_temp"]})
        self.assertEqual(set(history.bucket), {"cpu.tctl"})

    def test_no_sensor_core_only_and_unsupported_source(self):
        self.device(1, "board", "board.0", [("CPUTIN", 120000)])
        self.device(2, "k10temp", "0000:00:18.3", [("Tctl", ""), ("Tdie", None)])
        self.device(3, "coretemp", "coretemp.0", [("Core 0", 0), ("unknown", 120000)])
        t = self.snapshot()
        self.assertIsNone(t["temp_kind"])
        self.assertEqual(t["core_temp_max"], 0)
        _, problems, rows = self.verify_consumers(t)
        self.assertEqual(problems, {})
        self.assertIn("unavailable", rows[0][0])

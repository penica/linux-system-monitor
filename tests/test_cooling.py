"""Cooling must appear in an already running sampler after WMI driver binding."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_monitor import collect


class CoolingDiscovery(unittest.TestCase):
    def test_driver_binding_and_hwmon_renumbering_after_startup(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            discover = collect.hp_sensor_paths
            with patch.object(collect, "hp_sensor_paths", side_effect=lambda: discover(root)):
                sources = collect.build_sources(None)
                self.assertEqual(collect.snapshot(sources)["hp_sensors"], [])
                chip = root / "hwmon1"
                chip.mkdir()
                (chip / "name").write_text("hp_wmi_sensors")
                (chip / "fan1_label").write_text("CPU0 Fan")
                (chip / "fan1_input").write_text("1290")
                (chip / "temp1_label").write_text("System Ambient Temperature")
                (chip / "temp1_input").write_text("17000")
                self.assertEqual(collect.snapshot(sources)["hp_sensors"], [
                    ("fan", "CPU0 Fan", 1290, False),
                    ("temp", "System Ambient Temperature", 17000, False),
                ])
                moved = chip.rename(root / "hwmon5")
                (moved / "fan1_fault").write_text("1")
                self.assertEqual(collect.snapshot(sources)["hp_sensors"][0], ("fan", "CPU0 Fan", 1290, True))

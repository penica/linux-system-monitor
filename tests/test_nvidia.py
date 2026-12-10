from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import linux_system_monitor_nvidia as nv
import linux_system_monitor_collect as collect
from test_monitor import alerts

GPUS = (
    "GPU-a, 00000000:03:00.0, Same RTX name, 41, 1000, 12288, 52, 81.5, 0, 1800\n"
    "GPU-b, 00000000:05:00.0, Same RTX name, 0, 2000, 12288, 99, [Not Supported], N/A, 0\n"
)
PROCS = "GPU-b, 123, /usr/bin/test, 1990\nGPU-a, 123, /usr/bin/test, N/A\n"

def output(data, rc=0):
    return subprocess.CompletedProcess([], rc, data, "")

class NvidiaTests(unittest.TestCase):
    def sample(self, processes=None):
        with patch.object(subprocess, "run", side_effect=[output(GPUS), processes or output(PROCS)]) as run:
            result = nv.sample("/usr/bin/nvidia-smi")
        self.assertIn("--query-gpu=", run.call_args_list[0].args[0][1])
        self.assertIn("--query-compute-apps=", run.call_args_list[1].args[0][1])
        return result

    def test_device_units_and_compute_accounting(self):
        a,b = self.sample()["devices"]
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual(a["fan_percent"], 0)
        self.assertEqual(a["power"], 81.5)
        self.assertIsNone(b["fan_percent"])
        self.assertIsNone(b["power"])
        self.assertEqual(b["processes"][0]["vram"], 1990 * 2**20)
        self.assertIsNone(a["processes"][0]["vram"])
        self.assertEqual(b["metrics"]["utilization.gpu"], 0)

    def test_process_query_failure_retains_temperatures(self):
        cards = self.sample(output("query unsupported", 2))["devices"]
        self.assertEqual(cards[1]["temp"], 99)
        self.assertIn("unsupported", cards[1]["processes_problem"])

    def test_driver_error_and_timeout(self):
        for result in (FileNotFoundError(), subprocess.TimeoutExpired("smi", 4), output("driver not loaded",9),
                       output("truncated,csv\n")):
            with patch.object(subprocess, "run", side_effect=[result]):
                data = nv.sample("nvidia-smi")
            self.assertIn("error", data)
            self.assertEqual(data["devices"], [])

    def test_thermal_alert_uses_device_identity(self):
        with patch.object(alerts, "nvidia_status", return_value=(self.sample()["devices"],None)), \
             patch.object(alerts, "cpu_temperatures", return_value={"temp_kind": None, "pkg_temp": None}), \
             patch.object(alerts, "hwmon_by_name", return_value=[]):
            found=alerts.temperature_problems(collect.load_thresholds())
        self.assertEqual(set(found), {"temp:GPU-b"})

    def test_stale_samples_never_raise_temperature_alerts(self):
        data=self.sample()
        with patch.object(collect,"helper_file",return_value=(data,"stale")):
            self.assertEqual(collect.nvidia_status(),([], "stale"))

    def test_no_driver_or_adapter(self):
        with patch.object(nv.shutil,"which",return_value=None), patch.object(nv,"present",return_value=False):
            calls=[]
            nv.publish(lambda name,data: calls.append((name,data)))
            self.assertTrue(calls[0][1]["absent"])
        with patch.object(subprocess,"run",return_value=output("")):
            self.assertEqual(nv.sample("nvidia-smi")["devices"],[])

"""Public scrape contracts, using the same HTTP handler and token database as the package."""

import copy
import http.client
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_monitor import web

import monitor_prometheus as exporter
from monitor_access_common import setup_code

CPU_ONLY = {
    "time": 1000,
    "uptime": 450,
    "cpu": {"total": 50, "count": 4, "freq_avg": 2.5, "pkg_temp": 48},
    "load": [0.1, 0.2, 0.3],
    "memory": {"total": 4096, "available": 1024, "swap_total": 0, "swap_used": 0},
    "pressure": {"io_some": 2},
    "gpus": [],
    "filesystems": [{"mount": "/", "total": 1000, "used": 550, "free": 400}],
    "network": [
        {"name": "eth0", "rx_total": 123, "tx_total": 456},
        {"name": "veth1", "rx_total": 5, "tx_total": 6, "virtual": True},
    ],
}
INTEL = {
    "id": "0000:03:00.0",
    "pdev": "0000:03:00.0",
    "vendor": "intel",
    "name": 'Xe "A"\\\nGPU',
    "metrics": {"memory.used": 128, "memory.total": 8192, "utilization.gpu": 25},
    "engines": {"ccs": 75},
    "vram_processes": 12345,
    "fan": 1200,
    "temp": 55,
    "vram_temp": 60,
    "power": 20,
}
NVIDIA = {
    "id": "GPU-123",
    "pdev": "00000000:04:00.0",
    "vendor": "nvidia",
    "name": "GPU",
    "metrics": {"memory.total": 8192, "memory.used": 64, "utilization.gpu": 0},
    "fan_percent": 30,
    "power": 25,
}
MIXED = dict(
    CPU_ONLY,
    gpus=[INTEL, NVIDIA, dict(NVIDIA, id="GPU-456", pdev="00000000:05:00.0")],
    cpu=dict(CPU_ONLY["cpu"], packages=[{"id": "0", "kind": "package", "temp": 48, "control_temp": None}]),
    ecc={"ce": 2, "ue": 0},
)
NULL = dict(
    CPU_ONLY,
    cpu={"pkg_temp": None, "freq_avg": float("inf")},
    pressure={"cpu_full": float("nan")},
    load=[],
    filesystems=[],
    network=[],
    memory={},
    ecc=None,
)
LEGACY = (
    "# HELP linux_system_monitor Latest Linux system monitor sample, one series label per metric\n"
    '# TYPE linux_system_monitor gauge\nlinux_system_monitor{series="cpu.total"} 50\n'
)


def metrics(status, now=1000):
    return exporter.render(status, "2.1.0", now, 2)


class MetricsTests(unittest.TestCase):
    def test_base_units_and_device_identity(self):
        text = metrics(MIXED)
        golden = Path(__file__).parent / "fixtures" / "prometheus-mixed.prom"
        self.assertEqual(text, golden.read_text())
        for reading in (
            "sysmon_cpu_usage_ratio 0.5",
            "sysmon_cpu_frequency_hertz 2500000000.0",
            'sysmon_pressure_ratio{kind="some",resource="io"} 0.02',
            'sysmon_memory_ecc_errors_total{type="correctable"} 2',
            'sysmon_network_receive_bytes_total{device="eth0"} 123',
            'sysmon_filesystem_free_bytes{mountpoint="/"} 400',
            'sysmon_gpu_utilization_ratio{gpu="GPU-123",vendor="nvidia"} 0.0',
            'sysmon_gpu_fan_speed_ratio{gpu="GPU-456",vendor="nvidia"} 0.3',
            'sysmon_gpu_fan_rotations_per_second{gpu="0000:03:00.0",vendor="intel"} 20.0',
            'sysmon_gpu_memory_total_bytes{gpu="GPU-123",vendor="nvidia"} 8589934592',
            'sysmon_gpu_engine_utilization_ratio{engine="ccs",gpu="0000:03:00.0",vendor="intel"} 0.75',
        ):
            self.assertIn(reading, text.splitlines())
        self.assertIn(r'name="Xe \"A\"\\\nGPU"', text)
        self.assertNotIn("veth1", text)
        self.assertEqual(text, metrics(dict(MIXED, gpus=list(reversed(MIXED["gpus"])))))

    def test_freshness_boundary_and_missing_data(self):
        self.assertIn("sysmon_cpu_usage_ratio", metrics(CPU_ONLY, 1030))
        stale = metrics(CPU_ONLY, 1031)
        self.assertEqual(
            {line.split()[2] for line in stale.splitlines() if line.startswith("# TYPE ")},
            {
                "sysmon_build_info",
                "sysmon_sample_timestamp_seconds",
                "sysmon_sample_interval_seconds",
                "sysmon_collector_up",
            },
        )
        self.assertNotIn("gpu_", metrics(CPU_ONLY))
        self.assertNotIn("ecc_errors", metrics(CPU_ONLY))
        text = metrics(NULL)
        for unavailable in (
            "sysmon_pressure",
            "sysmon_cpu_package_temperature",
            "sysmon_cpu_frequency",
        ):
            self.assertNotIn(unavailable, text)

    def test_partial_collector_failure_and_standby(self):
        status = copy.deepcopy(MIXED)
        status["nvidia_problem"] = "driver unavailable"
        status["errors"] = {"filesystems": "failed"}
        status["gpus"][0].update(metrics_problem="starting", metrics=None)
        text = metrics(status)
        self.assertIn('sysmon_collector_up{collector="gpu_nvidia"} 0', text)
        self.assertIn('sysmon_collector_up{collector="gpu_intel"} 1', text)
        self.assertIn('sysmon_collector_up{collector="filesystems"} 0', text)
        for missing in (
            "sysmon_filesystem_free_bytes",
            'vendor="nvidia"',
            "sysmon_gpu_memory_used_bytes",
        ):
            self.assertNotIn(missing, text)
        self.assertIn(
            'sysmon_gpu_process_memory_bytes{gpu="0000:03:00.0",vendor="intel"} 12345', text
        )
        status["gpus"][0]["metrics_problem"] = "helper data is stale"
        self.assertIn('sysmon_collector_up{collector="gpu_intel"} 0', metrics(status))
        status["gpus"][0].update(metrics_problem="starting", processes_problem="no process data")
        self.assertIn('sysmon_collector_up{collector="gpu_intel"} 0', metrics(status))
        self.assertNotIn("sysmon_gpu_process_memory_bytes", metrics(status))

    @unittest.skipUnless(shutil.which("promtool"), "install promtool to lint scrape fixtures")
    def test_promtool(self):
        for status in (CPU_ONLY, dict(CPU_ONLY, gpus=[INTEL]), MIXED, NULL):
            with self.subTest(gpus=len(status["gpus"])):
                result = subprocess.run(
                    ["promtool", "check", "metrics"],
                    input=metrics(status),
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)


class ScrapeHttpTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        host = "monitor.example.test"
        self.endpoint = Path(folder.name) / "endpoint.json"
        self.account = web.Account(folder.name)
        self.session = self.account.request(
            "setup",
            {"code": setup_code("fixture-secret"), "password": "a fixture only password"},
            host,
            "",
            "",
            "fixture-secret",
        )[1]
        created = self.account.request(
            "token-create", {"name": "test"}, host, self.session, "", ""
        )[0]
        self.token = created["token"]
        for replacement in (
            patch.object(web, "ENDPOINT", self.endpoint),
            patch.object(web, "Account", return_value=self.account),
            patch.object(web, "load", return_value={"host": host, "path": "/monitor/"}),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)
        self.sampler = SimpleNamespace(
            status=dict(CPU_ONLY, time=time.time()), values={"cpu.total": 50}
        )
        self.server = web.ThreadingHTTPServer(
            ("127.0.0.1", 0), web.make_handler(self.sampler, None)
        )
        worker = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)

    def get(self, path, managed=False, **headers):
        if managed:
            headers["X-Monitor-Proxy"] = "managed"
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            conn.request("GET", path, headers=headers)
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read().decode()
        finally:
            conn.close()

    def test_privacy_and_compatibility(self):
        routes = ("/metrics", "/metrics/prometheus")
        for path in routes:
            self.assertEqual(self.get(path)[0], 200)
            self.assertEqual(self.get(path, True)[0], 401)
            self.assertEqual(self.get(path, True, Authorization="Bearer " + self.token)[0], 200)
            self.assertEqual(
                self.get(path, True, Cookie=f"{web.SESSION_COOKIE}={self.session}")[0], 200
            )
        host = "monitor.example.test"
        token_id = self.account.request("state", {}, host, self.session, "", "")[0]["tokens"][0][
            "id"
        ]
        self.account.request("token-revoke", {"id": token_id}, host, self.session, "", "")
        for path in routes:
            self.assertEqual(self.get(path, True, Authorization="Bearer " + self.token)[0], 401)
        self.assertEqual(self.get("/metrics")[2], LEGACY)
        self.assertEqual(self.get("/metrics/prometheus/")[1]["Content-Type"], exporter.CONTENT_TYPE)

    def test_configured_endpoint_requires_auth_even_without_current_header(self):
        self.assertEqual(self.get("/metrics", **{"X-Previous-Proxy": "managed"})[0], 401)
        self.endpoint.touch()
        self.assertEqual(self.get("/metrics")[0], 401)
        self.assertEqual(self.get("/metrics", Authorization="Bearer " + self.token)[0], 200)

    def test_startup_has_retry_hint_only_on_new_endpoint(self):
        self.sampler.status = {"starting": True, "time": time.time()}
        code, headers, body = self.get("/metrics/prometheus")
        self.assertEqual((code, headers["Retry-After"]), (503, "2"))
        self.assertNotIn("sysmon_", body)
        self.assertEqual(self.get("/metrics")[0], 200)

    def test_openapi(self):
        spec = json.loads((Path(__file__).resolve().parents[1] / "web/openapi.json").read_text())
        route = spec["paths"]["/metrics/prometheus"]["get"]
        self.assertEqual(route["security"], spec["paths"]["/metrics"]["get"]["security"])
        self.assertIn("503", route["responses"])

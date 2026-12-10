#!/usr/bin/env python3
"""LAN web monitor for Linux systems, run as linux-system-monitor-web.service.

Serves the dashboard and JSON API on 127.0.0.1:8098. Nginx can proxy it to a management LAN. History lives in SQLite:
10 s detail for 48 h, 1 min for 30 days, 15 min for 1 year.

  GET /                     dashboard (index.html, app.js, app.css)
  GET /api/status           live snapshot
  GET /api/history?series=a,b&range=SECONDS
  GET /api/series           series names and latest values
  GET /api/events?range=SECONDS
  GET /metrics              legacy series-label exposition
  GET /metrics/prometheus   native Prometheus metric families
  GET /api/config           threshold definitions and current values
  POST /api/config          change thresholds (nginx basic auth plus a shared header secret)
"""

from collections import deque
import hmac
import json
import math
import os
from pathlib import Path
import signal
import socket
import sqlite3
import sys
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.environ.get("COLLECT_PATH", str(Path(__file__).resolve().parent)))
from http.cookies import SimpleCookie, CookieError
from monitor_access_common import ENDPOINT, load, probe_proof
import monitor_hook_queue
import monitor_prometheus
from monitor_auth import (
    Account,
    AuthError,
    SESSION_COOKIE,
    CEREMONY_COOKIE,
    SESSION_SECONDS,
    CHALLENGE_SECONDS,
)
from linux_system_monitor_collect import (  # noqa: E402
    SERVICES,
    Filesystems,
    Poller,
    TopCpu,
    arc_device,
    nvidia_status,
    build_sources,
    cpu_load,
    deltas,
    disk_ids,
    helper_file,
    interface_addresses,
    read,
    service_states,
    snapshot,
    top_memory,
    THRESHOLDS,
    THRESHOLDS_FILE,
    load_thresholds,
    time_to_full,
    validate_thresholds,
)

BIND = os.environ.get("BIND", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8098"))
STATE = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/linux-system-monitor-web"))
RUNTIME = Path(os.environ.get("RUNTIME_DIRECTORY", "/run/linux-system-monitor-web"))
STATIC = Path(os.environ.get("STATIC_DIR", "/usr/share/linux-system-monitor/web"))
ALERTS = Path("/run/linux-system-monitor-alerts/active.json")
CREDENTIALS = os.environ.get("CREDENTIALS_DIRECTORY")
# Pairs that must stay ordered: warning colour below the alert level.
ORDERED = (
    ("fs_warn_percent", "fs_alert_percent"),
    ("cpu_temp_warn", "cpu_temp_alert"),
    ("gpu_temp_warn", "gpu_temp_alert"),
    ("ambient_warn", "ambient_alert"),
)


def write_secret():
    """Shared secret nginx adds only after basic auth; None disables writes."""
    try:
        return (
            (Path(CREDENTIALS) / "write-secret").read_text().strip() or None
            if CREDENTIALS
            else None
        )
    except OSError:
        return None


SAMPLE = 2
TIERS = (("s10", 10, 48 * 3600), ("m1", 60, 30 * 86400), ("m15", 900, 365 * 86400))
MAX_POINTS = 600
NET_SKIP = ("veth", "br-", "docker", "virbr", "lo")
VERSION = (Path(__file__).resolve().parent / "VERSION").read_text().strip()
STATIC_TYPES = {
    "login.html": "text/html; charset=utf-8",
    "account.html": "text/html; charset=utf-8",
    "account.js": "text/javascript; charset=utf-8",
    "account.css": "text/css; charset=utf-8",
    "openapi.json": "application/json",
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
}


def log(message):
    print(message, flush=True)


# ---------------------------------------------------------------- storage


class History:
    """Tiered SQLite history. Samples are bucketed to 10 s in memory and written
    in one transaction per minute; rollups are recomputed idempotently."""

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS series (id INTEGER PRIMARY KEY, name TEXT UNIQUE)"
            )
            for table, _, _ in TIERS:
                self.db.execute(
                    f"CREATE TABLE IF NOT EXISTS {table} (series INTEGER, ts INTEGER, "
                    "avg REAL, max REAL, PRIMARY KEY (series, ts)) WITHOUT ROWID"
                )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS events (ts REAL, kind TEXT, key TEXT, message TEXT)"
            )
            self.db.execute("CREATE INDEX IF NOT EXISTS events_ts ON events (ts)")
            self.ids = dict(
                (name, ident) for ident, name in self.db.execute("SELECT id, name FROM series")
            )
        self.bucket_ts = None
        self.bucket = {}  # series -> [sum, count, max]
        self.pending = []  # (series name, ts, avg, max) not yet in SQLite
        self.pending_events = []
        self.last_flush = time.time()
        self.last_prune = 0.0

    def series_id(self, name):
        ident = self.ids.get(name)
        if ident is None:
            self.db.execute("INSERT OR IGNORE INTO series (name) VALUES (?)", (name,))
            ident = self.db.execute("SELECT id FROM series WHERE name = ?", (name,)).fetchone()[0]
            self.ids[name] = ident
        return ident

    def add(self, now, values):
        bucket_ts = int(now // 10 * 10)
        with self.lock:
            if self.bucket_ts is not None and bucket_ts != self.bucket_ts:
                self._close_bucket()
            self.bucket_ts = bucket_ts
            for name, value in values.items():
                if value is None or not math.isfinite(value):
                    continue
                entry = self.bucket.setdefault(name, [0.0, 0, value])
                entry[0] += value
                entry[1] += 1
                entry[2] = max(entry[2], value)
        if now - self.last_flush >= 60:
            self.flush(now)

    def _close_bucket(self):
        for name, (total, count, peak) in self.bucket.items():
            self.pending.append((name, self.bucket_ts, total / count, peak))
        self.bucket = {}

    def event(self, kind, key, message):
        with self.lock:
            self.pending_events.append((time.time(), kind, key, message))

    def flush(self, now):
        with self.lock:
            rows, self.pending = self.pending, []
            events, self.pending_events = self.pending_events, []
            try:
                self.db.execute("BEGIN")
                self.db.executemany(
                    "INSERT OR REPLACE INTO s10 VALUES (?, ?, ?, ?)",
                    [(self.series_id(n), t, a, m) for n, t, a, m in rows],
                )
                self.db.executemany("INSERT INTO events VALUES (?, ?, ?, ?)", events)
                # Recompute recent complete minutes and quarter hours (idempotent).
                minute_end = int(now // 60 * 60) - 60
                self.db.execute(
                    "INSERT OR REPLACE INTO m1 SELECT series, ts / 60 * 60, avg(avg), max(max) "
                    "FROM s10 WHERE ts >= ? AND ts < ? GROUP BY series, ts / 60",
                    (minute_end - 240, minute_end),
                )
                quarter_end = int(now // 900 * 900)
                self.db.execute(
                    "INSERT OR REPLACE INTO m15 SELECT series, ts / 900 * 900, avg(avg), max(max) "
                    "FROM m1 WHERE ts >= ? AND ts < ? GROUP BY series, ts / 900",
                    (quarter_end - 1800, quarter_end),
                )
                if now - self.last_prune >= 3600:
                    for table, _, keep in TIERS:
                        self.db.execute(f"DELETE FROM {table} WHERE ts < ?", (now - keep,))
                    self.db.execute("DELETE FROM events WHERE ts < ?", (now - 365 * 86400,))
                    self.last_prune = now
                self.db.execute("COMMIT")
            except sqlite3.Error as error:
                self.db.execute("ROLLBACK")
                self.pending = rows + self.pending
                self.pending_events = events + self.pending_events
                log(f"history flush failed: {error}")
            self.last_flush = now

    def query(self, names, span, now):
        for table, step, keep in TIERS:
            if span <= keep:
                break
        bucket = max(step, math.ceil(span / MAX_POINTS / step) * step)
        start = now - span
        result = {}
        with self.lock:
            for name in names:
                ident = self.ids.get(name)
                if table == "s10":
                    # Raw rows plus those not yet flushed, bucketed here.
                    rows = (
                        list(
                            self.db.execute(
                                "SELECT ts, avg, max FROM s10 WHERE series = ? AND ts >= ?",
                                (ident, start),
                            )
                        )
                        if ident is not None
                        else []
                    )
                    rows += [(t, a, m) for n, t, a, m in self.pending if n == name and t >= start]
                    buckets = {}
                    for ts, avg, peak in rows:
                        entry = buckets.setdefault(ts // bucket * bucket, [0.0, 0, peak])
                        entry[0] += avg
                        entry[1] += 1
                        entry[2] = max(entry[2], peak)
                    result[name] = [
                        [b, total / count, peak]
                        for b, (total, count, peak) in sorted(buckets.items())
                    ]
                else:
                    result[name] = (
                        [
                            list(row)
                            for row in self.db.execute(
                                f"SELECT ts / ? * ? AS b, avg(avg), max(max) FROM {table} "
                                "WHERE series = ? AND ts >= ? GROUP BY b ORDER BY b",
                                (bucket, bucket, ident, start),
                            )
                        ]
                        if ident is not None
                        else []
                    )
        return {"tier": table, "step": bucket, "start": start, "end": now, "series": result}

    def events(self, span, now):
        with self.lock:
            rows = self.db.execute(
                "SELECT ts, kind, key, message FROM events WHERE ts >= ? ORDER BY ts", (now - span,)
            ).fetchall()
            rows += [e for e in self.pending_events if e[0] >= now - span]
        return [
            {"ts": ts, "kind": kind, "key": key, "message": message}
            for ts, kind, key, message in rows
        ]


# ---------------------------------------------------------------- sampling


class Sampler:
    def __init__(self, history):
        self.history = history
        self.device, self.gpu_name = arc_device()
        self.sources = build_sources(self.device)
        self.filesystems = Poller(Filesystems(), 10)
        self.services = Poller(service_states, 5, [unit for _, unit in SERVICES])
        self.addresses = Poller(interface_addresses, 10)
        self.memory_top = Poller(top_memory, 5)
        self.cpu_top = Poller(TopCpu(), 5)
        self.disk_names = Poller(disk_ids, 60)
        self.previous = snapshot(self.sources)
        self.status = {"time": time.time(), "starting": True}
        self.values = {}
        self.service_state = {}
        self.fs_history = {}  # mount -> (time, free bytes) for the last hour
        self.alert_keys = None
        self.pcie_previous = None
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            started = time.monotonic()
            time.sleep(max(0.1, SAMPLE - (time.monotonic() - started)))
            try:
                current = snapshot(self.sources)
                status, values = self.build(current, self.previous)
                self.previous = current
                self.status, self.values = status, values
                self.history.add(status["time"], values)
                self.track_events(status)
            except Exception as error:  # keep serving the last good status
                log(f"sample failed: {type(error).__name__}: {error}")

    def track_events(self, status):
        for service in status["services"]:
            old = self.service_state.get(service["unit"])
            new = service["active"]
            if old is not None and old != new:
                self.history.event("service", service["unit"], f"{service['unit']}: {old} -> {new}")
            self.service_state[service["unit"]] = new
        alerts = status["alerts"]
        if alerts.get("problem") is None:
            keys = {p["key"]: p["message"] for p in alerts["problems"] if p.get("confirmed")}
            if self.alert_keys is not None:
                for key in keys.keys() - self.alert_keys.keys():
                    self.history.event("alert", key, keys[key])
                for key in self.alert_keys.keys() - keys.keys():
                    self.history.event("cleared", key, f"Cleared: {self.alert_keys[key]}")
            self.alert_keys = keys

    def build(self, current, previous):
        elapsed = max(current["time"] - previous["time"], 0.001)
        values = {}
        cpu = current["cpu"]
        cores = sorted((n for n in cpu if n != "cpu"), key=lambda n: int(n[3:]))
        total = cpu_load(cpu["cpu"], previous["cpu"].get("cpu")) if "cpu" in cpu else None
        thermal = current["cpu_temperatures"]
        freq_avg, freq_max = current["cpu_frequency"]
        values.update(
            {
                "cpu.total": total,
                "cpu.temp": thermal["pkg_temp"],
                "cpu.freq": freq_avg / 1e6 if freq_avg else None,
            }
        )

        if thermal["control_temp"] is not None:
            values["cpu.tctl"] = thermal["control_temp"]

        memory = current["memory"]
        mem_total, mem_avail = memory.get("MemTotal", 0), memory.get("MemAvailable", 0)
        swap_total, swap_free = memory.get("SwapTotal", 0), memory.get("SwapFree", 0)
        mem_pct = 100 * (mem_total - mem_avail) / mem_total if mem_total else None
        swap_pct = 100 * (swap_total - swap_free) / swap_total if swap_total else None
        values.update({"mem.used_pct": mem_pct, "swap.used_pct": swap_pct})
        psi = current["pressure"]
        pressure = {
            f"{r}_{k}": psi.get((r, k)) for r in ("cpu", "memory", "io") for k in ("some", "full")
        }
        values.update(
            {
                "psi.cpu.some": psi.get(("cpu", "some")),
                "psi.mem.some": psi.get(("memory", "some")),
                "psi.mem.full": psi.get(("memory", "full")),
                "psi.io.some": psi.get(("io", "some")),
                "psi.io.full": psi.get(("io", "full")),
            }
        )

        filesystems = []
        for target, network, usage, problem in self.filesystems.value or ():
            entry = {"mount": target, "network": network, "problem": problem}
            if usage:
                used, free, size = usage
                pct = 100 * used / (used + free) if used + free else None
                entry.update(used=used, free=free, total=size, used_pct=pct)
                values[f"fs.{target}.used_pct"] = pct
                values[f"fs.{target}.free"] = free
                history = self.fs_history.setdefault(target, deque(maxlen=1900))
                history.append((current["time"], free))
                entry["hours_to_full"] = time_to_full(list(history))
            filesystems.append(entry)

        states = self.services.value or {}
        services = [
            {
                "label": label,
                "unit": unit,
                "active": states.get(unit, ("unknown", ""))[0],
                "sub": states.get(unit, ("", "unknown"))[1],
            }
            for label, unit in SERVICES
        ]

        gpu = {"name": self.gpu_name, "available": self.device is not None}
        if self.device:
            sensors = current["gpu_sensors"]
            energy, old_energy = sensors.get("energy"), previous["gpu_sensors"].get("energy")
            power = (
                (energy - old_energy) / elapsed / 1e6
                if energy is not None and old_energy is not None and energy >= old_energy
                else None
            )
            metrics_file, metrics_problem = helper_file("gpu.json")
            metrics = (metrics_file or {}).get("metrics") if not metrics_problem else None
            procs_file, procs_problem = helper_file("gpu-procs.json")
            pdev = self.device.name
            processes = (
                [
                    p
                    for p in (procs_file or {}).get("processes", [])
                    if p.get("pdev") == pdev and p.get("comm") != "xpu-smi"
                ]
                if not procs_problem
                else []
            )
            engines = {}
            for proc in processes:
                for engine, busy in proc.get("busy", {}).items():
                    engines[engine] = min(100.0, engines.get(engine, 0) + busy)
            vram = sum(p.get("vram", 0) for p in processes)
            temp, vram_temp = sensors.get("temp"), sensors.get("vram_temp")
            gpu.update(
                {
                    "pdev": pdev,
                    "metrics": metrics,
                    "metrics_problem": metrics_problem
                    or ((metrics_file or {}).get("standby") and "starting"),
                    "temp": temp / 1000 if temp is not None else None,
                    "vram_temp": vram_temp / 1000 if vram_temp is not None else None,
                    "power": power,
                    "fan": sensors.get("fan"),
                    "clocks": current["clocks"],
                    "engines": engines,
                    "vram_processes": vram,
                    "processes": [
                        p
                        for p in processes
                        if p.get("vram", 0) > 0 or max(p.get("busy", {}).values(), default=0) > 0
                    ][:10],
                    "processes_problem": procs_problem,
                }
            )
            pcie, pcie_problem = helper_file("pcie.json")
            gpu["pcie_problem"] = pcie_problem
            if pcie and not pcie_problem:
                gpu["pcie"] = pcie
                # History uses byte totals, so bursts between 2 s samples are counted.
                old, self.pcie_previous = self.pcie_previous, pcie
                if old and pcie["time"] > old["time"]:
                    for key in ("in", "out"):
                        moved = pcie["total"][key] - old["total"][key]
                        if moved >= 0:  # negative after a helper restart
                            values[f"gpu.pcie.{key}"] = moved / (pcie["time"] - old["time"])
            if not procs_problem:
                values.update(
                    {f"gpu.busy.{e}": engines.get(e) for e in ("ccs", "rcs", "vcs", "bcs")}
                )
                values["gpu.vram_used"] = vram
            values.update(
                {
                    "gpu.temp": gpu["temp"],
                    "gpu.vram_temp": gpu["vram_temp"],
                    "gpu.power": power,
                    "gpu.fan": sensors.get("fan"),
                }
            )

        nvidia, nv_problem = nvidia_status()
        gpus = [dict(gpu, vendor="intel", id=gpu["pdev"])] if self.device else []
        gpus.extend(nvidia)
        for card in nvidia:
            prefix = "nvidia." + card["id"]
            used = card["metrics"]["memory.used"]
            values.update(
                {
                    prefix + ".busy": card["metrics"]["utilization.gpu"],
                    prefix + ".vram": used * 2**20 if used is not None else None,
                    prefix + ".temp": card["temp"],
                    prefix + ".power": card["power"],
                    prefix + ".fan": card["fan_percent"],
                }
            )
        if gpus:
            gpu = gpus[0]
        elif nv_problem:
            gpu["metrics_problem"] = nv_problem

        smart_data, smart_problem = helper_file("smart.json")
        smart = {d["device"]: d for d in (smart_data or {}).get("drives", []) if d.get("device")}
        ids = self.disk_names.value or {}
        disks = []
        for name, (counters, capacity) in sorted(current["disks"].items()):
            old_counters, _ = previous["disks"].get(name, (None, None))
            rs, ws, ro, wo, busy_ms = deltas(counters, old_counters)
            drive = smart.get(name, {})
            ident = ids.get(name, name)
            entry = {
                "name": name,
                "id": ident,
                "model": drive.get("model") or read(f"/sys/block/{name}/device/model"),
                "serial": drive.get("serial"),
                "capacity": capacity,
                "read_bps": rs * 512 / elapsed if rs is not None else None,
                "write_bps": ws * 512 / elapsed if ws is not None else None,
                "read_iops": ro / elapsed if ro is not None else None,
                "write_iops": wo / elapsed if wo is not None else None,
                "busy": min(100, busy_ms / (elapsed * 10)) if busy_ms is not None else None,
                "health": drive.get("health", "N/A"),
                "temperature": drive.get("temperature"),
                "details": drive.get("error") or drive.get("details") or "",
            }
            disks.append(entry)
            values.update(
                {
                    f"disk.{ident}.read": entry["read_bps"],
                    f"disk.{ident}.write": entry["write_bps"],
                    f"disk.{ident}.busy": entry["busy"],
                }
            )
            if drive.get("temperature") is not None:
                values[f"disk.{ident}.temp"] = float(drive["temperature"])

        addresses = self.addresses.value or {}
        network = []
        for name, counters in sorted(current["network"].items()):
            rx, tx = deltas(counters, previous["network"].get(name))
            entry = {
                "name": name,
                "rx_bps": rx / elapsed if rx is not None else None,
                "tx_bps": tx / elapsed if tx is not None else None,
                "rx_total": counters[0],
                "tx_total": counters[1],
                "addresses": list(addresses.get(name, ())),
                "virtual": name.startswith(NET_SKIP),
            }
            network.append(entry)
            if not entry["virtual"]:
                values.update(
                    {f"net.{name}.rx": entry["rx_bps"], f"net.{name}.tx": entry["tx_bps"]}
                )

        try:
            alerts_data = json.loads(ALERTS.read_text())
            age = time.time() - alerts_data.get("time", 0)
            alerts = {
                "problems": alerts_data.get("problems", []),
                "mail": alerts_data.get("mail"),
                "problem": f"alert data is {age / 60:.0f} min old" if age > 300 else None,
            }
        except (OSError, ValueError) as error:
            alerts = {
                "problems": [],
                "problem": f"alert service data unavailable ({error.__class__.__name__})",
            }

        alerts["webhook"] = monitor_hook_queue.public_status()

        # Cooling: HP firmware sensors (hp-wmi-sensors). GPU fan stays in the GPU section.
        fans, temps = [], {}
        for kind, label, value, fault in current.get("hp_sensors", ()):
            if kind == "fan":
                fans.append({"label": label, "rpm": value, "fault": fault})
                values[f"fan.{label}"] = float(value) if value is not None and not fault else None
            elif value is not None:
                temps[label] = value / 1000
        ambient = next((v for k, v in temps.items() if "Ambient" in k), None)
        values["sys.ambient"] = ambient
        cooling = {
            "available": bool(current.get("hp_sensors")),
            "fans": fans,
            "ambient": ambient,
            "temperatures": temps,
        }

        ecc = current.get("ecc")
        if ecc:
            values.update({"mem.ecc.ce": float(ecc["ce"]), "mem.ecc.ue": float(ecc["ue"])})

        uptime = read("/proc/uptime").split()
        status = {
            "time": time.time(),
            "host": socket.gethostname(),
            "uptime": float(uptime[0]) if uptime else None,
            "load": [float(x) for x in read("/proc/loadavg").split()[:3]],
            "cpu": {
                "total": total,
                "count": len(cores),
                "cores": [cpu_load(cpu[n], previous["cpu"].get(n)) for n in cores],
                **thermal,
                "freq_avg": values["cpu.freq"],
                "freq_max": freq_max / 1e6 if freq_max else None,
            },
            "memory": {
                "total": mem_total,
                "available": mem_avail,
                "used_pct": mem_pct,
                "swap_total": swap_total,
                "swap_used": swap_total - swap_free,
                "swap_pct": swap_pct,
            },
            "pressure": pressure,
            "top_memory": self.memory_top.value or [],
            "top_cpu": self.cpu_top.value or [],
            "cooling": cooling,
            "ecc": ecc,
            "thresholds": load_thresholds(),
            "filesystems": filesystems,
            "services": services,
            "gpu": gpu,
            "gpus": gpus,
            "nvidia_problem": nv_problem,
            "disks": disks,
            "smart_problem": smart_problem,
            "network": network,
            "alerts": alerts,
            "errors": {
                name: poller.error
                for name, poller in (
                    ("filesystems", self.filesystems),
                    ("services", self.services),
                    ("addresses", self.addresses),
                    ("top_memory", self.memory_top),
                    ("top_cpu", self.cpu_top),
                )
                if poller.error
            },
        }
        return status, values


# ---------------------------------------------------------------- HTTP


def make_handler(sampler, history):
    account = Account(STATE)

    class Handler(BaseHTTPRequestHandler):
        server_version = "linux-system-monitor-web"
        sys_version = ""

        def log_message(self, *args):
            pass

        def send(self, code, body, content_type="application/json", cache="no-store", *, retry_after=None):
            data = body if isinstance(body, bytes) else body.encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if retry_after is not None:
                self.send_header("Retry-After", str(retry_after))
            for cookie in getattr(self, "response_cookies", ()):
                self.send_header("Set-Cookie", cookie)
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'",
            )
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def json(self, data):
            self.send(200, json.dumps(data, separators=(",", ":")))

        def managed(self):
            # Once HTTPS is configured, losing a proxy header must never expose local mode.
            if ENDPOINT.exists() or self.headers.get("X-Monitor-Proxy") == "managed":
                return True
            return any(
                name.lower().startswith("x-") and name.lower().endswith("-proxy") and value == "managed"
                for name, value in self.headers.items()
            )

        def cookie(self, name):
            cookies = SimpleCookie()
            try:
                cookies.load(self.headers.get("Cookie", ""))
            except CookieError:
                return ""
            return cookies[name].value if name in cookies else ""

        def endpoint(self):
            endpoint = load(ENDPOINT)
            if not endpoint:
                raise AuthError(503, "HTTPS sign-in is being configured. Reload shortly.")
            return endpoint

        def signed_in(self):
            return account.session(
                self.cookie(SESSION_COOKIE), "https://" + self.endpoint()["host"]
            )

        def static(self, name, code=200):
            try:
                body = (STATIC / name).read_bytes()
                if name.endswith(".html"):
                    body = body.replace(b"@VERSION@", VERSION.encode())
                return self.send(
                    code,
                    body,
                    STATIC_TYPES[name],
                    "no-store" if name.endswith(".html") else "no-cache",
                )
            except OSError:
                return self.send(500, '{"error":"static file missing"}')

        def account_action(self, action, post=False):
            if not self.managed():
                return self.send(404, '{"error":"Use the managed HTTPS URL for account access."}')
            ep = self.endpoint()
            data = {}
            if post:
                if (
                    self.headers.get("Origin") != "https://" + ep["host"]
                    or self.headers.get("X-Monitor-Client") != "web"
                    or self.headers.get_content_type() != "application/json"
                ):
                    raise AuthError(403, "Use the monitor page on its configured HTTPS origin.")
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 65536:
                        raise ValueError()
                    data = json.loads(self.rfile.read(size))
                    if not isinstance(data, dict):
                        raise ValueError()
                except (ValueError, OSError):
                    raise AuthError(400, "Invalid JSON request.")
            elif action != "state":
                return self.send(405, '{"error":"POST required"}')
            payload, session, ceremony = account.request(
                action,
                data,
                ep["host"],
                self.cookie(SESSION_COOKIE),
                self.cookie(CEREMONY_COOKIE),
                write_secret(),
            )
            self.response_cookies = []
            for name, value, ttl in (
                (SESSION_COOKIE, session, SESSION_SECONDS),
                (CEREMONY_COOKIE, ceremony, CHALLENGE_SECONDS),
            ):
                if value is not None:
                    self.response_cookies.append(
                        f"{name}={value}; Path={ep['path']}; HttpOnly; Secure; SameSite=Strict; Max-Age={ttl if value else 0}"
                    )
            self.json(payload)

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            try:
                self.read_resource()
            except AuthError as exc:
                self.send(exc.status, json.dumps({"error": str(exc)}))

        def read_resource(self):
            url = urlparse(self.path)
            query = parse_qs(url.query)
            path = url.path.rstrip("/") or "/"
            if path == "/api/version":
                return self.json({"version": VERSION})
            if path == "/auth/probe" and self.managed():
                nonce = query.get("nonce", [""])[0]
                secret = write_secret()
                if secret and re.fullmatch(r"[a-f0-9]{48}", nonce):
                    return self.json({"proof": probe_proof(secret, nonce)})
                raise AuthError(400, "Invalid probe.")
            if path.startswith("/auth/"):
                return self.account_action(path[6:])
            if path in ("/account.js", "/account.css", "/openapi.json"):
                return self.static(path[1:])
            if self.managed() and not self.signed_in():
                if path in ("/", "/index.html", "/login.html", "/account.html"):
                    return self.static("login.html")
                if not (
                    (path.startswith("/api/") or path in ("/metrics", "/metrics/prometheus"))
                    and account.api_reader(self.headers.get("Authorization", ""))
                ):
                    raise AuthError(401, "Sign in to the monitor.")
            now = time.time()
            try:
                span = min(365 * 86400, max(60, int(query.get("range", ["3600"])[0])))
            except ValueError:
                return self.send(400, '{"error":"bad range"}')
            if path == "/api/status":
                try:
                    (RUNTIME / "viewer").touch()
                except OSError:
                    pass
                return self.json(sampler.status)
            if path == "/api/history":
                names = [n for n in query.get("series", [""])[0].split(",") if n][:24]
                return self.json(history.query(names, span, now))
            if path == "/api/series":
                return self.json(sampler.values)
            if path == "/api/events":
                return self.json(history.events(span, now))
            if path == "/api/config":
                return self.json(
                    {
                        "values": load_thresholds(),
                        "file": str(THRESHOLDS_FILE),
                        "editable": write_secret() is not None
                        and (not self.managed() or bool(self.signed_in())),
                        "definitions": [
                            {
                                "key": k,
                                "default": d,
                                "min": lo,
                                "max": hi,
                                "group": g,
                                "label": l,
                                "unit": u,
                            }
                            for k, (d, lo, hi, g, l, u) in THRESHOLDS.items()
                        ],
                    }
                )
            if path == "/metrics/prometheus":
                status = sampler.status
                if status.get("starting"):
                    return self.send(503, "Waiting for the first host sample.\n", "text/plain; charset=utf-8",
                                     retry_after=SAMPLE)
                return self.send(200, monitor_prometheus.render(status, VERSION, now, SAMPLE),
                                 monitor_prometheus.CONTENT_TYPE)
            if path == "/metrics":
                lines = [
                    "# HELP linux_system_monitor Latest Linux system monitor sample, one series label per metric",
                    "# TYPE linux_system_monitor gauge",
                ]
                for name, value in sorted(sampler.values.items()):
                    if value is not None and math.isfinite(value):
                        label = name.replace("\\", "\\\\").replace('"', '\\"')
                        lines.append(f'linux_system_monitor{{series="{label}"}} {value}')
                return self.send(200, "\n".join(lines) + "\n", "text/plain; version=0.0.4")
            name = "index.html" if path == "/" else path.lstrip("/")
            if name in STATIC_TYPES:
                return self.static(name)
            return self.send(404, '{"error":"not found"}')

        def do_POST(self):
            path = urlparse(self.path).path.rstrip("/")
            try:
                if path.startswith("/auth/"):
                    return self.account_action(path[6:], post=True)
                if self.managed():
                    if not self.signed_in():
                        raise AuthError(401, "Sign in to the monitor.")
                    if self.headers.get("Origin") != "https://" + self.endpoint()["host"]:
                        raise AuthError(403, "Incorrect origin.")
            except AuthError as exc:
                return self.send(exc.status, json.dumps({"error": str(exc)}))
            if path != "/api/config":
                return self.send(405, '{"error":"read-only"}')
            secret = write_secret()
            given = self.headers.get("X-Monitor-Write", "")
            if not self.managed() and (
                not secret or not hmac.compare_digest(given.encode(), secret.encode())
            ):
                return self.send(
                    403,
                    '{"error":"settings can only be changed through the authenticated web page"}',
                )
            # A custom header and JSON body force a CORS preflight, which blocks cross-site posts.
            if self.headers.get("X-Monitor-Client") != "web" or not self.headers.get(
                "Content-Type", ""
            ).startswith("application/json"):
                return self.send(400, '{"error":"expected JSON from the monitor page"}')
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16384:
                    raise ValueError("bad length")
                changes = json.loads(self.rfile.read(length))
            except (ValueError, OSError):
                return self.send(400, '{"error":"invalid JSON"}')
            clean, errors = validate_thresholds(changes)
            merged = {**load_thresholds(), **clean}
            for low, high in ORDERED:
                if merged[low] >= merged[high]:
                    errors.append(
                        f"{THRESHOLDS[low][4]} must be below {THRESHOLDS[high][4].lower()}"
                    )
            if errors:
                return self.send(400, json.dumps({"error": "; ".join(errors)}))
            stored = {k: v for k, v in merged.items() if v != THRESHOLDS[k][0]}
            before = load_thresholds()
            temporary = THRESHOLDS_FILE.with_suffix(".tmp")
            try:
                temporary.write_text(json.dumps(stored, indent=1, sort_keys=True) + "\n")
                temporary.chmod(0o644)
                os.replace(temporary, THRESHOLDS_FILE)
            except OSError as error:
                return self.send(500, json.dumps({"error": f"cannot save: {error}"}))
            changed = ", ".join(
                f"{k} {before[k]}→{merged[k]}" for k in merged if merged[k] != before[k]
            )
            user = "monitor" if self.managed() else self.headers.get("X-Remote-User", "?")
            if changed:
                history.event("config", "thresholds", f"{user} changed thresholds: {changed}")
                log(f"thresholds changed by {user}: {changed}")
            return self.json({"values": load_thresholds(), "changed": changed})

        def do_PUT(self):
            self.send(405, '{"error":"read-only"}')

        do_DELETE = do_PATCH = do_PUT

    return Handler


def main():
    history = History(STATE / "history.sqlite3")
    sampler = Sampler(history)
    server = ThreadingHTTPServer((BIND, PORT), make_handler(sampler, history))
    server.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # run the final flush
    log(f"Serving on http://{BIND}:{PORT}/ with history in {STATE}")
    try:
        server.serve_forever()
    finally:
        history.flush(time.time())


if __name__ == "__main__":
    sys.exit(main())

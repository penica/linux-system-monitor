#!/usr/bin/env python3
"""System monitor telemetry helper.

Runs as linux-system-monitor-helper.service. It publishes world-readable JSON under
/run/linux-system-monitor so the unprivileged monitor never needs sudo:

  smart.json      read-only SMART health for the inventoried drives, every 120 s
  gpu.json        device-wide Arc metrics from xpu-smi, every 2 s
  nvidia.json     NVIDIA device metrics and compute applications, every 5 s
  gpu-procs.json  per-process Arc VRAM and engine busy % from DRM fdinfo, every 2 s
  pcie.json       Arc PCIe transfer rates from the CPU's IIO uncore counters, every 1 s

SMART error counters are compared with a persistent baseline in
/var/lib/linux-system-monitor/smart-baseline.json, so only growth raises WARN.
Reset with: sudo /usr/lib/linux-system-monitor/linux-system-monitor-helper.py --reset-baseline [SERIAL]
"""

import argparse
from collections import deque
import csv
import shutil
import ctypes
import json
import os
from pathlib import Path
import pwd
import struct
import subprocess
import sys
import threading
import time


RUN = Path(os.environ.get("RUNTIME_DIRECTORY", "/run/linux-system-monitor"))
STATE = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/linux-system-monitor"))
BASELINE = STATE / "smart-baseline.json"
SMART_INTERVAL = 120
GPU_INTERVAL = 2
SMARTCTL = "/usr/sbin/smartctl"
STANDBY_EXIT = 99
# Root-owned opt-in allowlist. Paths are stable by-id basenames. Only SAT is a valid override.
def smart_drives():
    path = Path("/etc/linux-system-monitor-system/drives.json")
    if not path.exists():
        return
    rows = json.loads(path.read_text())
    for item in rows:
        ident = item["by_id"]
        if not ident or ident in (".", "..") or Path(ident).name != ident:
            raise ValueError("Invalid SMART by-id name")
        driver = item.get("type")
        if driver not in (None, "sat"):
            raise ValueError("Unsupported SMART device type")
        yield ident, item["model"], item["serial"], (("-d", "sat") if driver else ())


sys.path.insert(0, str(Path(__file__).resolve().parent))
import linux_system_monitor_nvidia as nvidia
from linux_system_monitor_collect import arc_device


ATA_COUNTERS = (("Reallocated_Sector_Ct", "reallocated"),
                ("Current_Pending_Sector", "pending"),
                ("Reported_Uncorrect", "reported uncorrectable"),
                ("Offline_Uncorrectable", "offline uncorrectable"))
NVME_COUNTERS = (("media_errors", "media errors"),)
XPU_SMI = shutil.which("xpu-smi") or "/usr/bin/xpu-smi"
GPU_FIELDS = ("utilization.gpu", "memory.used", "memory.total", "utilization.compute",
              "utilization.render", "utilization.media", "utilization.copy")
UNITS = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3}


def write_json(name, data):
    RUN.mkdir(mode=0o755, exist_ok=True)
    temporary = RUN / f".{name}.tmp"
    with open(temporary, "w") as handle:
        json.dump(data, handle)
    temporary.chmod(0o644)
    os.replace(temporary, RUN / name)


def load_baseline():
    try:
        return json.loads(BASELINE.read_text())
    except (OSError, ValueError):
        return {}


def save_baseline(baseline):
    STATE.mkdir(mode=0o700, exist_ok=True)
    temporary = BASELINE.with_suffix(".tmp")
    temporary.write_text(json.dumps(baseline, indent=1, sort_keys=True))
    os.replace(temporary, BASELINE)


def counters(report):
    nvme = report.get("nvme_smart_health_information_log")
    if nvme:
        return {label: nvme[key] for key, label in NVME_COUNTERS
                if isinstance(nvme.get(key), int)}
    table = {attr.get("name"): attr for attr in report.get("ata_smart_attributes", {}).get("table", [])}
    values = {}
    for key, label in ATA_COUNTERS:
        value = table.get(key, {}).get("raw", {}).get("value")
        if isinstance(value, int):
            values[label] = value
    return values


def summarize(report, baseline_entry):
    """Classify one smartctl report. Returns (health, temperature, details, counters)."""
    passed = report.get("smart_status", {}).get("passed")
    temperature = report.get("temperature", {}).get("current")
    nvme = report.get("nvme_smart_health_information_log")
    details = []
    warning = critical = False
    if nvme:
        wear = nvme.get("percentage_used")
        critical = bool(nvme.get("critical_warning"))
        if isinstance(wear, int):
            details.append(f"wear {wear}% used")
            warning |= wear >= 95
        if critical:
            details.append(f"critical warning {nvme['critical_warning']:#04x}")
    else:
        table = {attr.get("name"): attr
                 for attr in report.get("ata_smart_attributes", {}).get("table", [])}
        life = table.get("SSD_Life_Left", {}).get("value")
        if isinstance(life, int):
            details.append(f"life {life}% left")
            warning |= life <= 5

    result = {}
    for label, value in counters(report).items():
        base = baseline_entry.get("counters", {}).get(label, value)
        growth = value - base if value >= base else 0
        result[label] = {"value": value, "baseline": base, "growth": growth}
        if growth:
            details.append(f"{label} {value} (+{growth} since {baseline_entry.get('date', '?')})")
            warning = True
        elif value:
            details.append(f"{label} {value} (unchanged since {baseline_entry.get('date', '?')})")

    if passed is False or critical:
        health = "FAIL"
    elif warning:
        health = "WARN"
    else:
        health = "PASS" if passed is True else "N/A"
    return health, temperature, ", ".join(details), result


def poll_smart(baseline):
    drives = []
    changed = False
    today = time.strftime("%Y-%m-%d")
    for identifier, model, serial, extra in smart_drives():
        path = Path("/dev/disk/by-id") / identifier
        entry = {"serial": serial, "model": model, "device": None, "health": "N/A",
                 "temperature": None, "details": "", "counters": {}, "error": None}
        drives.append(entry)
        if not path.exists():
            entry["error"] = "not connected"
            entry["health"] = "ABSENT"
            continue
        entry["device"] = path.resolve().name
        try:
            # -n standby avoids spinning up a sleeping disk; SMART findings can
            # set other exit bits alongside valid JSON.
            result = subprocess.run(
                [SMARTCTL, *extra, "-n", f"standby,{STANDBY_EXIT}", "-j", "-i", "-H", "-A",
                 str(path)], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            entry.update(health="ERR", error=f"smartctl failed: {error}")
            continue
        if result.returncode == STANDBY_EXIT:
            entry.update(health="STBY", details="in standby, not woken")
            continue
        try:
            report = json.loads(result.stdout)
        except ValueError:
            entry.update(health="ERR", error=f"smartctl exit {result.returncode}, no JSON")
            continue
        if (report.get("model_name"), report.get("serial_number")) != (model, serial):
            messages = "; ".join(m.get("string", "") for m in
                                 report.get("smartctl", {}).get("messages", []))
            entry.update(health="ERR", error=messages or "identity mismatch")
            continue
        if serial not in baseline:
            baseline[serial] = {"date": today, "counters": counters(report)}
            changed = True
        elif report_counters := counters(report):
            stored = baseline[serial].setdefault("counters", {})
            for label, value in report_counters.items():
                # Record new counters, and lower the baseline if a counter resets.
                if label not in stored or value < stored[label]:
                    stored[label] = value
                    changed = True
        try:
            health, temperature, details, values = summarize(report, baseline[serial])
        except (TypeError, ValueError, KeyError) as error:
            entry.update(health="ERR", error=f"unexpected SMART data: {error}")
            continue
        entry.update(health=health, temperature=temperature, details=details, counters=values)
    if changed:
        save_baseline(baseline)
    return {"time": time.time(), "interval": SMART_INTERVAL, "drives": drives}


def parse_size(text):
    number, _, unit = text.strip().partition(" ")
    try:
        return int(number) * UNITS.get(unit or "B", 1)
    except ValueError:
        return 0


def process_unit(pid):
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            for part in reversed(line.rpartition(":")[2].split("/")):
                if part.endswith((".service", ".scope")):
                    return part
    except OSError:
        pass
    return ""


class GpuProcesses:
    """Per-process DRM memory and engine busy % from fdinfo, deduplicated by DRM
    client id. A full /proc scan runs every FULL_SCAN seconds; in between only the
    known DRM file descriptors are re-read."""

    FULL_SCAN = 15

    def __init__(self):
        self.known = []          # (pid, fd name) pairs that pointed at /dev/dri
        self.next_scan = 0.0
        self.previous = {}       # (pdev, client) -> {engine: (cycles, total)}

    def scan(self):
        known = []
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                fds = list((proc / "fd").iterdir())
            except OSError:
                continue
            for fd in fds:
                try:
                    if os.readlink(fd).startswith("/dev/dri/"):
                        known.append((proc.name, fd.name))
                except OSError:
                    continue
        self.known = known

    def __call__(self):
        now = time.monotonic()
        if now >= self.next_scan:
            self.scan()
            self.next_scan = now + self.FULL_SCAN
        clients, alive = {}, []
        for pid, fd in self.known:
            proc = Path("/proc") / pid
            try:
                if not os.readlink(proc / "fd" / fd).startswith("/dev/dri/"):
                    continue
                info = dict(line.split(":", 1) for line in
                            (proc / "fdinfo" / fd).read_text().splitlines() if ":" in line)
            except (OSError, ValueError):
                continue
            alive.append((pid, fd))
            info = {key.strip(): value.strip() for key, value in info.items()}
            client, pdev = info.get("drm-client-id", ""), info.get("drm-pdev", "")
            if client and (pdev, client) not in clients:
                clients[(pdev, client)] = (int(pid), info)
        self.known = alive

        processes, current = {}, {}
        for key, (pid, info) in clients.items():
            engines = {}
            for name, value in info.items():
                if name.startswith("drm-total-cycles-"):
                    engine = name.rpartition("-")[2]
                    cycles = info.get(f"drm-cycles-{engine}", "")
                    if cycles.isdecimal() and value.isdecimal():
                        engines[engine] = (int(cycles), int(value))
            current[key] = engines
            busy = {}
            for engine, (cycles, total) in engines.items():
                old = self.previous.get(key, {}).get(engine)
                capacity = int(info.get(f"drm-engine-capacity-{engine}", "1") or 1)
                if old and total > old[1] and cycles >= old[0]:
                    busy[engine] = min(100.0, 100 * (cycles - old[0]) / (total - old[1]) / capacity)
            entry_key = (pid, key[0])
            if entry_key not in processes:
                try:
                    status = Path(f"/proc/{pid}/status").read_text()
                    uid = int(next(l for l in status.splitlines() if l.startswith("Uid:")).split()[1])
                    comm = Path(f"/proc/{pid}/comm").read_text().strip()
                    user = pwd.getpwuid(uid).pw_name
                except (OSError, StopIteration, ValueError, KeyError):
                    continue
                processes[entry_key] = {"pid": pid, "pdev": key[0], "user": user, "comm": comm,
                                        "unit": process_unit(pid), "vram": 0, "vram_total": 0,
                                        "busy": {}}
            entry = processes[entry_key]
            entry["vram"] += parse_size(info.get("drm-resident-vram0", "0"))
            entry["vram_total"] += parse_size(info.get("drm-total-vram0", "0"))
            for engine, value in busy.items():
                entry["busy"][engine] = min(100.0, entry["busy"].get(engine, 0) + value)
        self.previous = current
        ordered = sorted(processes.values(),
                         key=lambda p: (max(p["busy"].values(), default=0), p["vram"]), reverse=True)
        return {"time": time.time(), "interval": GPU_INTERVAL, "processes": ordered}


PCIE_INTERVAL = 1
PCIE_PEAK_SAMPLES = 60
PERF_EVENT_OPEN = 298        # x86_64 syscall number
EVENT_SOURCES = Path("/sys/bus/event_source/devices")
# Skylake-SP/W IIO events as (direction, event, umask). Each count is 4 bytes.
# "in" is data moving to the GPU, "out" is data moving from it.
PCIE_EVENTS = (("in", 0x83, 0x04),    # GPU DMA reads from RAM
               ("out", 0x83, 0x01),   # GPU DMA writes to RAM
               ("in", 0xc0, 0x01),    # CPU writes to GPU memory
               ("out", 0xc0, 0x04))   # CPU reads from GPU memory


def iio_config(event, umask):
    # All four x4 parts of the x16 port, all flow-control classes.
    return event | umask << 8 | 0x0f << 36 | 0x07 << 44


class PcieCounters:
    """Bytes crossing the CPU root port above the GPU. The B70 has no PCIe
    throughput counter of its own (xpu-smi reports N/A), so this reads the CPU's
    IIO performance counters for the PCIe stack the card is plugged into."""

    def __init__(self, address):
        cpu = Path("/proc/cpuinfo").read_text().split("\n\n", 1)[0]
        fields = dict((k.strip(), v.strip()) for k, v in
                      (line.split(":", 1) for line in cpu.splitlines() if ":" in line))
        if (os.uname().machine, fields.get("vendor_id"), fields.get("model")) != ("x86_64", "GenuineIntel", "85"):
            raise OSError("PCIe IIO counters require a supported Intel Xeon CPU")
        device = Path("/sys/bus/pci/devices") / address
        # .../pci0000:20/<root port>/.../<GPU>
        parts = device.resolve().parts
        start = next(i for i, part in enumerate(parts) if part.startswith("pci"))
        bus, port = parts[start][3:], Path(*parts[:start + 2])
        pmu = next((p for p in sorted(EVENT_SOURCES.glob("uncore_iio_[0-9]*"))
                    if (p / "die0").is_file() and (p / "die0").read_text().strip() == bus), None)
        if pmu is None:
            raise OSError(f"no IIO PMU for PCI bus {bus}")
        speed, width = ((port / name).read_text().strip()
                        for name in ("current_link_speed", "current_link_width"))
        self.link = f"{speed.removesuffix(' PCIe')} x{width}"
        kind = int((pmu / "type").read_text())
        cpu = int((pmu / "cpumask").read_text().split(",")[0].split("-")[0])
        libc = ctypes.CDLL(None, use_errno=True)
        self.counters = []
        for direction, event, umask in PCIE_EVENTS:
            # perf_event_attr: type, size, config, period, sample_type, read_format
            # (time enabled and running, to scale if the kernel multiplexes).
            attr = ctypes.create_string_buffer(
                struct.pack("=IIQQQQ", kind, 128, iio_config(event, umask), 0, 0, 3), 128)
            fd = libc.syscall(PERF_EVENT_OPEN, attr, -1, cpu, -1, 0)
            if fd < 0:
                raise OSError(ctypes.get_errno(), "perf_event_open failed")
            self.counters.append((direction, fd))
        self.previous = self.read()
        self.totals = {"in": 0.0, "out": 0.0}
        self.recent = deque(maxlen=PCIE_PEAK_SAMPLES)

    def read(self):
        return (time.monotonic(),
                [struct.unpack("=QQQ", os.read(fd, 24)) for _, fd in self.counters])

    def __call__(self):
        current = self.read()
        elapsed = max(current[0] - self.previous[0], 0.001)
        moved = {"in": 0.0, "out": 0.0}
        for (direction, _), new, old in zip(self.counters, current[1], self.previous[1]):
            value, enabled, running = (a - b for a, b in zip(new, old))
            if running > 0:
                moved[direction] += value * 4 * enabled / running
        self.previous = current
        rates = {key: value / elapsed for key, value in moved.items()}
        for key, value in moved.items():
            self.totals[key] += value
        self.recent.append(rates)
        return {"time": time.time(), "interval": PCIE_INTERVAL, "link": self.link,
                "rate": rates, "total": dict(self.totals),
                "peak": {key: max(sample[key] for sample in self.recent) for key in rates}}


def publish_pcie(address):
    """Own thread, so slow SMART or xpu-smi calls do not delay the 1 s samples."""
    counters = None
    while True:
        try:
            if counters is None:
                if not address:
                    raise OSError("Arc GPU not found")
                counters = PcieCounters(address)
                time.sleep(PCIE_INTERVAL)
            write_json("pcie.json", counters())
            time.sleep(PCIE_INTERVAL)
        except Exception as error:
            counters = None
            write_json("pcie.json", {"time": time.time(), "interval": 30, "error": str(error)})
            time.sleep(30)


WEB_VIEWER = Path("/run/linux-system-monitor-web/viewer")


def monitor_open():
    """True if any system-monitor.py is running or the web page was viewed in the
    last 15 s; xpu-smi only runs while someone is watching."""
    try:
        if time.time() - WEB_VIEWER.stat().st_mtime < 15:
            return True
    except OSError:
        pass
    for proc in Path("/proc").iterdir():
        if proc.name.isdigit():
            try:
                args = (proc / "cmdline").read_bytes().split(b"\0")[:3]
                if any(os.path.basename(arg) in (b"system-monitor.py", b"linux-system-monitor") for arg in args):
                    return True
            except OSError:
                continue
    return False


def arc_address():
    device, _ = arc_device()
    return device.name if device else None


def gpu_metrics(address):
    """Device-wide engine and VRAM metrics from xpu-smi (about 1.2 s per call)."""
    if not address:
        return {"time": time.time(), "interval": GPU_INTERVAL, "error": "Arc GPU not found"}
    result = subprocess.run(
        [XPU_SMI, "dump", "--device", address, "--metrics", ",".join(GPU_FIELDS),
         "--number", "1", "--format=csv,nounits"],
        capture_output=True, text=True, timeout=5, check=True)
    for row in csv.DictReader(result.stdout.splitlines(), skipinitialspace=True):
        if all(field in row for field in GPU_FIELDS):
            return {"time": time.time(), "interval": GPU_INTERVAL, "pdev": address,
                    "metrics": {field: float(row[field]) if row[field] not in (None, "", "N/A")
                                else None for field in GPU_FIELDS}}
    raise ValueError("xpu-smi returned no metrics row")


def reset_baseline(serial):
    baseline = load_baseline()
    if serial:
        if serial not in baseline:
            sys.exit(f"No baseline stored for {serial}")
        del baseline[serial]
    else:
        baseline = {}
    save_baseline(baseline)
    print("Baseline cleared; the running helper records a new one at its next SMART poll"
          " (restart linux-system-monitor-helper.service to poll now).")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="poll once, print JSON and exit")
    parser.add_argument("--reset-baseline", nargs="?", const="", metavar="SERIAL",
                        help="forget the SMART counter baseline for one drive or all drives")
    args = parser.parse_args()
    if args.reset_baseline is not None:
        return reset_baseline(args.reset_baseline)
    if args.once:
        procs = GpuProcesses()
        procs()
        address = arc_address()
        try:
            pcie = PcieCounters(address)
        except Exception as error:
            pcie = lambda message=str(error): {"error": message}
        time.sleep(1)
        print(json.dumps({"smart": poll_smart(load_baseline()), "gpu": gpu_metrics(address),
                          "gpu_procs": procs(), "pcie": pcie(),
                          "nvidia": nvidia.sample("nvidia-smi") if shutil.which("nvidia-smi") else None}, indent=1))
        return 0

    baseline = load_baseline()
    next_smart = 0.0
    processes = GpuProcesses()
    address = arc_address()
    threading.Thread(target=nvidia.publish, args=(write_json,), daemon=True).start()
    if address:
        threading.Thread(target=publish_pcie, args=(address,), daemon=True).start()
    while True:
        now = time.monotonic()
        if now >= next_smart:
            try:
                baseline = load_baseline()  # picks up --reset-baseline
                write_json("smart.json", poll_smart(baseline))
            except Exception as error:  # keep GPU telemetry alive
                write_json("smart.json", {"time": time.time(), "interval": SMART_INTERVAL,
                                          "drives": [], "error": str(error)})
            next_smart = now + SMART_INTERVAL
        if not address:
            time.sleep(GPU_INTERVAL)
            continue
        try:
            if monitor_open():
                write_json("gpu.json", gpu_metrics(address))
            else:
                write_json("gpu.json", {"time": time.time(), "interval": GPU_INTERVAL,
                                        "standby": True})
        except Exception as error:
            write_json("gpu.json", {"time": time.time(), "interval": GPU_INTERVAL,
                                    "error": f"xpu-smi: {error}"})
        try:
            write_json("gpu-procs.json", processes())
        except Exception as error:
            write_json("gpu-procs.json", {"time": time.time(), "interval": GPU_INTERVAL,
                                          "processes": [], "error": str(error)})
        time.sleep(max(0.1, GPU_INTERVAL - (time.monotonic() - now)))


if __name__ == "__main__":
    sys.exit(main())

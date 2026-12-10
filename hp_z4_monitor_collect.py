"""Data collection shared by system-monitor.py (terminal) and hp-z4-monitor-web.

Shared by the packaged helper, terminal, alerts and web service.
"""

import csv
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import threading
import time


DRM = Path("/sys/class/drm")
HELPER_RUN = Path("/run/hp-z4-monitor")
HELPER_UNIT = "hp-z4-monitor-helper.service"
GPU_FIELDS = ("utilization.gpu", "memory.used", "memory.total", "utilization.compute",
              "utilization.render", "utilization.media", "utilization.copy")
GPU_NAMES = {"0xe223": "Intel Arc Pro B70"}
# (label, unit). Only systemd state is read: never poll llama.cpp endpoints here,
# because those reset the router's idle-sleep timer (maintenance log 2026-12-03).
def monitored_services():
    config = Path("/etc/hp-z4-monitor-system/services.list")
    units = (config.read_text().splitlines() if config.exists() else
             [HELPER_UNIT, "hp-z4-monitor-alerts.service", "hp-z4-monitor-web.service"])
    return tuple((unit.removesuffix(".service"), unit) for line in units
                 if (unit := line.partition("#")[0].strip()))


SERVICES = monitored_services()
FS_EXCLUDE_PREFIXES = ("/mnt/protected",)
NETWORK_FS = ("nfs", "nfs4", "cifs", "smb3")
IFF_UP, IFF_LOOPBACK = 0x1, 0x8


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def sensor(path):
    value = read(path) if path else ""
    return int(value) if value.isdecimal() else None


class Poller:
    """Runs func every interval seconds on a daemon thread, so slow or hung
    commands never block the screen or quitting, and errors are shown, not raised."""

    def __init__(self, func, interval, *args):
        self.func, self.interval, self.args = func, interval, args
        self.value = self.error = None
        self.updated = None
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            started = time.monotonic()
            try:
                self.value, self.error = self.func(*self.args), None
            except Exception as error:  # displayed in the dashboard
                self.error = f"{type(error).__name__}: {error}"
            self.updated = time.monotonic()
            time.sleep(max(0.05, self.interval - (self.updated - started)))


# ---------------------------------------------------------------- GPU

def arc_device():
    """Prefer the Arc Pro B70; fall back to any other Intel card on the xe driver."""
    candidates = []
    for card in DRM.glob("card[0-9]*"):
        if not card.name[4:].isdigit():
            continue
        device = card / "device"
        if read(device / "vendor") != "0x8086":
            continue
        driver = os.path.basename(os.path.realpath(device / "driver"))
        device_id = read(device / "device")
        if device_id in GPU_NAMES or driver == "xe":
            candidates.append((device_id not in GPU_NAMES, device.resolve(), device_id))
    if not candidates:
        return None, "GPU"
    _, device, device_id = min(candidates)
    return device, GPU_NAMES.get(device_id, f"Intel GPU {device_id}")


def gpu_sensors(device):
    """Map the Xe hwmon files by label so a driver renumbering cannot swap them."""
    hwmon = next(device.glob("hwmon/hwmon*"), None) if device else None
    found = {}
    if hwmon is None:
        return found
    for label_file in hwmon.glob("*_label"):
        label = read(label_file)
        kind = label_file.name.split("_")[0]
        found[f"{''.join(c for c in kind if c.isalpha())}:{label}"] = (
            hwmon / label_file.name.replace("_label", "_input"))
    fans = sorted(hwmon.glob("fan*_input"))
    return {"temp": found.get("temp:pkg"), "vram_temp": found.get("temp:vram"),
            "energy": found.get("energy:card") or (hwmon / "energy1_input"),
            "fan": fans[0] if fans else None}


def gpu_stats(command, address):
    result = subprocess.run(
        [command, "dump", "--device", address, "--metrics", ",".join(GPU_FIELDS),
         "--number", "1", "--format=csv,nounits"],
        capture_output=True, text=True, timeout=5, check=True,
    )
    for row in csv.DictReader(result.stdout.splitlines(), skipinitialspace=True):
        if all(field in row for field in GPU_FIELDS):
            return tuple(float(row[field]) if row[field] not in (None, "", "N/A")
                         else None for field in GPU_FIELDS)
    raise ValueError("xpu-smi returned no metrics row")


def parse_size(text):
    units = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3}
    number, _, unit = text.strip().partition(" ")
    return int(number) * units.get(unit or "B", 1) if number.isdecimal() else 0


def own_gpu_processes():
    """Fallback when the helper is down: DRM fdinfo of processes we may read."""
    clients, processes = set(), {}
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            fds = list((proc / "fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                if not os.readlink(fd).startswith("/dev/dri/"):
                    continue
                info = dict(line.split(":", 1) for line in
                            (proc / "fdinfo" / fd.name).read_text().splitlines() if ":" in line)
            except (OSError, ValueError):
                continue
            key = (info.get("drm-pdev", "").strip(), info.get("drm-client-id", "").strip())
            if not key[1] or key in clients:
                continue
            clients.add(key)
            pid = int(proc.name)
            entry = processes.setdefault((pid, key[0]), {
                "pid": pid, "pdev": key[0], "comm": read(proc / "comm"), "unit": "",
                "user": pwd.getpwuid(proc.stat().st_uid).pw_name, "vram": 0})
            entry["vram"] += parse_size(info.get("drm-resident-vram0", "0"))
    return {"time": time.time(), "interval": 2,
            "processes": sorted(processes.values(), key=lambda p: p["vram"], reverse=True)}


def process_unit(pid):
    for line in read(f"/proc/{pid}/cgroup").splitlines():
        for part in reversed(line.rpartition(":")[2].split("/")):
            if part.endswith((".service", ".scope")):
                return part
    return ""


def top_memory(count=6):
    """Largest processes by resident plus swapped memory (/proc/<pid>/status is world-readable)."""
    found = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        fields = {}
        for entry in read(proc / "status").splitlines():
            key, _, value = entry.partition(":")
            if key in ("Name", "VmRSS", "VmSwap"):
                fields[key] = value.strip()
        rss, swap = (int(fields.get(key, "0 kB").split()[0]) * 1024 for key in ("VmRSS", "VmSwap"))
        if rss or swap:
            found.append((rss + swap, int(proc.name), fields.get("Name", "?"), rss, swap))
    found.sort(reverse=True)
    # Always include the largest swap users: full swap is often held by small processes.
    chosen = set(found[:count - 3]) | set(sorted(found, key=lambda f: f[4], reverse=True)[:3])
    return [{"pid": pid, "comm": name, "rss": rss, "swap": swap, "unit": process_unit(pid)}
            for _, pid, name, rss, swap in sorted(chosen, reverse=True)]


# ---------------------------------------------------------------- helper data

def helper_file(name):
    """Return (data, problem) for a helper JSON file, flagging missing or stale data."""
    path = HELPER_RUN / name
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None, f"{HELPER_UNIT} not running (no {path})"
    except (OSError, ValueError) as error:
        return None, f"cannot read {path}: {error}"
    age = time.time() - data.get("time", 0)
    if age > 3 * data.get("interval", 60) + 5:
        return data, f"helper data is {age / 60:.0f} min old; check {HELPER_UNIT}"
    if data.get("error"):
        return data, f"helper error: {data['error']}"
    return data, None


def nvidia_status():
    data, error = helper_file("nvidia.json")
    if data and data.get("absent"):
        return [], None
    return ([], error) if error else (data["devices"], None)


# ---------------------------------------------------------------- background polls

def interface_addresses():
    result = subprocess.run(["ip", "-j", "-4", "address", "show", "up"],
                            capture_output=True, text=True, timeout=3, check=True)
    return {interface["ifname"]: tuple(address["local"] for address in interface.get("addr_info", [])
                                       if "local" in address)
            for interface in json.loads(result.stdout)}


def service_states(units):
    result = subprocess.run(["systemctl", "show", "--property=Id,ActiveState,SubState", "--", *units],
                            capture_output=True, text=True, timeout=5, check=True)
    states, current = {}, {}
    for line in result.stdout.splitlines() + [""]:
        if not line.strip():
            if "Id" in current:
                states[current["Id"]] = (current.get("ActiveState", "?"), current.get("SubState", "?"))
            current = {}
            continue
        key, _, value = line.partition("=")
        current[key] = value
    return states


class Filesystems:
    """statvfs for local and network mounts. A hung hard-NFS server only stalls
    its own probe thread; the mount is then reported as not responding."""

    def __init__(self):
        self.stuck = {}

    def mounts(self):
        seen, mounts = set(), []
        for line in read("/proc/self/mounts").splitlines():
            source, target, fstype = line.split()[:3]
            target = target.replace("\\040", " ")
            if target.startswith(FS_EXCLUDE_PREFIXES) or source in seen:
                continue
            if fstype in NETWORK_FS or (source.startswith("/dev/") and not source.startswith("/dev/loop")):
                seen.add(source)
                mounts.append((target, fstype in NETWORK_FS))
        return sorted(mounts, key=lambda m: (m[1], m[0]))

    def __call__(self):
        results = []
        for target, network in self.mounts():
            thread = self.stuck.get(target)
            if thread is not None and thread.is_alive():
                results.append((target, network, None, "not responding"))
                continue
            self.stuck.pop(target, None)
            box = {}

            def probe(target=target, box=box):
                try:
                    box["stat"] = os.statvfs(target)
                except OSError as error:
                    box["error"] = error.strerror

            thread = threading.Thread(target=probe, daemon=True)
            thread.start()
            thread.join(2 if network else 5)
            if thread.is_alive():
                self.stuck[target] = thread
                results.append((target, network, None, "not responding"))
            elif "stat" in box:
                stat = box["stat"]
                total = stat.f_blocks * stat.f_frsize
                free = stat.f_bavail * stat.f_frsize
                used = total - stat.f_bfree * stat.f_frsize
                results.append((target, network, (used, free, total), None))
            else:
                results.append((target, network, None, box.get("error", "error")))
        return results


# ---------------------------------------------------------------- sampled each refresh

def _thermal_device_id(hwmon):
    # hwmon indices can change when a driver reloads. Use the backing PCI or
    # platform device (also available from the class link on older kernels).
    device = hwmon / "device"
    if device.exists():
        return device.resolve().name
    resolved = hwmon.resolve()
    return resolved.parent.parent.name if resolved.parent.name == "hwmon" else hwmon.name


def _cpu_device(hwmon, driver):
    device_id = _thermal_device_id(hwmon)
    readings = {}
    labels = sorted(hwmon.glob("temp*_label"))
    # Older k10temp chips only export a single, unlabelled temp1 (Tctl).
    control_label = hwmon / "temp1_label"
    if driver == "k10temp" and control_label not in labels:
        labels.append(control_label)
    for path in labels:
        label = read(path)
        if driver == "k10temp" and path.name == "temp1_label" and not path.exists():
            label = "Tctl"
        if driver == "coretemp":
            package = re.fullmatch(r"Package id (\d+)", label)
            if package:
                device_id = package[1]
            elif not re.fullmatch(r"Core \d+", label):
                continue
        elif label not in ("Tdie", "Tctl") and not re.fullmatch(r"Tccd[1-9]\d*", label):
            continue
        prefix = path.name.removesuffix("_label")
        raw = read(hwmon / (prefix + "_input"))
        if re.fullmatch(r"-?\d{1,9}", raw) and read(hwmon / (prefix + "_fault")) != "1":
            readings[label] = int(raw) / 1000

    cores = [v for k, v in readings.items() if k.startswith("Core ")]
    ccds = [k for k in readings if k.startswith("Tccd")]
    hottest_ccd = max(ccds, key=readings.get, default=None)
    package_label = next((k for k in readings if k.startswith("Package ")), None)
    if package_label:
        kind, label = "package", package_label
    elif "Tdie" in readings or hottest_ccd:
        kind, label = "die", "Tdie" if "Tdie" in readings else hottest_ccd
    elif "Tctl" in readings:
        kind, label = "control", "Tctl"
    else:
        kind, label = None, None
    return ({"id": device_id, "source": driver, "kind": kind, "label": label,
             "temp": readings.get(label) if kind in ("package", "die") else None,
             "control_temp": readings.get("Tctl"), "ccd_max": readings.get(hottest_ccd)},
            max(cores, default=None))


def cpu_temperatures(hwmon_root=Path("/sys/class/hwmon")):
    """One current sample, in degrees Celsius. Physical and control readings stay separate."""
    packages, cores = [], []
    for hwmon in sorted(hwmon_root.glob("hwmon*")):
        driver = read(hwmon / "name")
        if driver in ("coretemp", "k10temp"):
            package, core = _cpu_device(hwmon, driver)
            packages.append(package)
            if core is not None:
                cores.append(core)
    packages.sort(key=lambda p: p["id"])
    measured = max((p for p in packages if p["temp"] is not None),
                   key=lambda p: p["temp"], default=None)
    control = max((p for p in packages if p["control_temp"] is not None),
                  key=lambda p: p["control_temp"], default=None)
    headline = measured or control or {}
    return {"pkg_temp": measured["temp"] if measured else None,
            "control_temp": control["control_temp"] if control else None,
            "core_temp_max": max(cores, default=None),
            "temp_kind": headline.get("kind"), "temp_label": headline.get("label"),
            "temp_source": headline.get("source"), "temp_package": headline.get("id"),
            "packages": packages}


def network_counters():
    network = {}
    for interface in Path("/sys/class/net").iterdir():
        try:
            flags = int(read(interface / "flags"), 16)
        except ValueError:
            continue
        if flags & IFF_LOOPBACK or not flags & IFF_UP:
            continue
        state = read(interface / "operstate")
        if state != "up" and not (state == "unknown" and read(interface / "carrier") == "1"):
            continue
        rx, tx = (sensor(interface / "statistics" / name) for name in ("rx_bytes", "tx_bytes"))
        if rx is not None and tx is not None:
            network[interface.name] = (rx, tx)
    return network


def pressure():
    values = {}
    for resource in ("cpu", "memory", "io"):
        for line in read(f"/proc/pressure/{resource}").splitlines():
            kind, *fields = line.split()
            fields = dict(field.split("=") for field in fields)
            values[(resource, kind)] = float(fields.get("avg10", "nan"))
    return values


def snapshot(sources):
    cpu = {}
    for line in read("/proc/stat").splitlines():
        name, *fields = line.split()
        if name == "cpu" or (name.startswith("cpu") and name[3:].isdigit()):
            ticks = list(map(int, fields[:8]))
            cpu[name] = (sum(ticks), ticks[3] + ticks[4])

    memory = {}
    for line in read("/proc/meminfo").splitlines():
        name, _, value = line.partition(":")
        if name in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            memory[name] = int(value.split()[0]) * 1024

    disks = {}
    for line in read("/proc/diskstats").splitlines():
        fields = line.split()
        name = fields[2]
        # Whole physical disks only, avoiding partitions and stacked devices.
        block = Path("/sys/block") / name
        if (block / "device").exists():
            sectors = sensor(block / "size")
            counters = tuple(int(fields[index]) for index in (5, 9, 3, 7, 12))
            disks[name] = (counters, sectors * 512 if sectors is not None else None)

    temperatures = cpu_temperatures()
    freqs = [f for f in (sensor(path) for path in sources["cpufreq"]) if f is not None]
    cpu_frequency = (sum(freqs) / len(freqs) if freqs else None, max(freqs, default=None))

    gpu_paths = sources["gpu_sensors"]
    gpu_sensors_now = {name: sensor(path) for name, path in gpu_paths.items()}
    clocks = {name: sensor(path) for name, path in sources["clocks"].items()}
    hp = [(kind, label, sensor(value), read(fault) == "1")
          for kind, label, value, fault in sources.get("hp_sensors", ())]
    return {"time": time.monotonic(), "cpu": cpu, "memory": memory, "disks": disks,
            "network": network_counters(), "pressure": pressure(),
            "cpu_temperatures": temperatures, "cpu_frequency": cpu_frequency,
            "gpu_sensors": gpu_sensors_now, "clocks": clocks, "hp_sensors": hp, "ecc": ecc_counts()}


# ---------------------------------------------------------------- formatting

def deltas(current, previous):
    if previous is None:
        return (None,) * len(current)
    return tuple(new - old if new >= old else None for new, old in zip(current, previous))


def cpu_load(current, previous):
    total, idle = deltas(current, previous)
    if total and idle is not None:
        return 100 * max(0, total - idle) / total
    return None


def hp_sensor_paths():
    """HP firmware sensors from the hp-wmi-sensors driver: (kind, label, input, fault)."""
    for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
        if read(hwmon / "name") == "hp_wmi_sensors":
            found = []
            for label_file in sorted(hwmon.glob("*_label")):
                base = label_file.name[:-len("_label")]
                kind = "fan" if base.startswith("fan") else "temp" if base.startswith("temp") else None
                if kind:
                    found.append((kind, read(label_file), hwmon / f"{base}_input", hwmon / f"{base}_fault"))
            return found
    return []


def ecc_counts():
    """ECC error counts from EDAC: totals and per DIMM (counts reset at boot)."""
    dimms, ce, ue = [], 0, 0
    for mc in sorted(Path("/sys/devices/system/edac/mc").glob("mc[0-9]*")):
        ce += sensor(mc / "ce_count") or 0
        ue += sensor(mc / "ue_count") or 0
        for dimm in sorted(mc.glob("dimm[0-9]*")):
            dimms.append({"label": read(dimm / "dimm_label") or f"{mc.name}/{dimm.name}",
                          "ce": sensor(dimm / "dimm_ce_count"), "ue": sensor(dimm / "dimm_ue_count"),
                          "size_mb": sensor(dimm / "size")})
    if not dimms and ce == ue == 0 and not Path("/sys/devices/system/edac/mc/mc0").exists():
        return None
    return {"ce": ce, "ue": ue, "dimms": dimms}


class TopCpu:
    """Largest processes by CPU between calls, in percent of one core (like top)."""

    def __init__(self, count=8):
        self.count, self.previous, self.last = count, {}, None
        self.hz = os.sysconf("SC_CLK_TCK")

    def __call__(self):
        now, current = time.monotonic(), {}
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                stat = (proc / "stat").read_text()
            except OSError:
                continue
            fields = stat[stat.rindex(")") + 2:].split()
            # utime, stime and starttime are fields 14, 15 and 22 of /proc/<pid>/stat.
            current[proc.name] = (int(fields[11]) + int(fields[12]), fields[19],
                                  stat[stat.index("(") + 1:stat.rindex(")")])
        found = []
        if self.last is not None:
            elapsed = max(now - self.last, 0.001)
            for pid, (ticks, start, comm) in current.items():
                old = self.previous.get(pid)
                if old and old[1] == start and ticks > old[0]:
                    found.append((100 * (ticks - old[0]) / self.hz / elapsed, int(pid), comm))
        self.previous, self.last = current, now
        found.sort(reverse=True)
        result = []
        for percent, pid, comm in found[:self.count]:
            try:
                user = pwd.getpwuid(Path(f"/proc/{pid}").stat().st_uid).pw_name
            except (OSError, KeyError):
                user = "?"
            result.append({"pid": pid, "comm": comm, "cpu": percent, "user": user, "unit": process_unit(pid)})
        return result


def build_sources(device):
    """Static sensor paths sampled by snapshot()."""
    return {
        "cpufreq": sorted(Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq")),
        "gpu_sensors": gpu_sensors(device),
        "hp_sensors": hp_sensor_paths(),
        "clocks": {path.parents[1].name.upper(): path
                   for path in sorted(device.glob("tile*/gt*/freq0/act_freq"))} if device else {},
    }


def disk_ids():
    """Kernel disk name -> stable by-id name (model and serial), preferring ata-/nvme- links."""
    names = {}
    by_id = Path("/dev/disk/by-id")
    for link in sorted(by_id.iterdir()) if by_id.is_dir() else ():
        name = link.name
        if "-part" in name or not name.startswith(("ata-", "nvme-", "usb-", "scsi-")) \
                or name.startswith(("nvme-eui.", "nvme-nvme.")):
            continue
        kernel = link.resolve().name
        rank = 0 if name.startswith(("ata-", "nvme-")) else 1
        if kernel not in names or rank < names[kernel][0]:
            names[kernel] = (rank, name)
    return {kernel: name for kernel, (_, name) in names.items()}


# ---------------------------------------------------------------- thresholds

THRESHOLDS_FILE = Path(os.environ.get("THRESHOLDS_FILE", "/etc/hp-z4-monitor/thresholds.json"))
# name: (default, minimum, maximum, group, label, unit). Groups: "alert" drives emails,
# "display" only colours the dashboards. Edited on the web page or in the JSON file.
THRESHOLDS = {
    "fs_alert_percent": (95, 50, 100, "alert", "Filesystem full alert at", "% used"),
    "fs_hours_to_full": (24, 0, 720, "alert", "Alert when a filesystem will be full within", "hours (0 = off)"),
    "swap_alert_percent": (95, 50, 100, "alert", "Swap full alert at (with memory stalls)", "% used"),
    "memory_psi_alert": (10, 1, 100, "alert", "Memory stall alert at (PSI some, 1 min)", "%"),
    "ecc_corrected_alert": (1, 1, 100000, "alert", "Corrected ECC errors before alerting", "errors"),
    "cpu_temp_alert": (95, 60, 110, "alert", "CPU package or die temperature alert at", "°C"),
    "cpu_control_temp_alert": (0, 0, 130, "alert", "AMD Tctl alert on control-only hosts", "°C (0 = off)"),
    "gpu_temp_alert": (95, 60, 110, "alert", "GPU temperature alert at", "°C"),
    "ambient_alert": (35, 20, 50, "alert", "Ambient temperature alert at", "°C"),
    "alert_confirmations": (2, 1, 10, "alert", "Consecutive checks before alerting", "checks (1 min each)"),
    "alert_repeat_hours": (24, 1, 168, "alert", "Repeat the same alert email after", "hours"),
    "fs_warn_percent": (85, 50, 100, "display", "Filesystem warning colour at", "% used"),
    "cpu_temp_warn": (80, 50, 110, "display", "CPU temperature warning colour at", "°C"),
    "gpu_temp_warn": (85, 50, 110, "display", "GPU temperature warning colour at", "°C"),
    "ambient_warn": (30, 15, 50, "display", "Ambient temperature warning colour at", "°C"),
}


def validate_thresholds(data):
    """Return (clean dict, list of errors). Unknown keys are errors; values must be numbers in range."""
    clean, errors = {}, []
    if not isinstance(data, dict):
        return {}, ["expected a JSON object"]
    for key, value in data.items():
        if key not in THRESHOLDS:
            errors.append(f"unknown setting {key}")
            continue
        _, low, high, _, label, _ = THRESHOLDS[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            errors.append(f"{label}: not a number")
        elif not low <= value <= high:
            errors.append(f"{label}: must be between {low} and {high}")
        else:
            clean[key] = int(value) if float(value).is_integer() else float(value)
    return clean, errors


def load_thresholds():
    """Defaults overlaid with the valid entries of the thresholds file."""
    values = {key: spec[0] for key, spec in THRESHOLDS.items()}
    try:
        clean, _ = validate_thresholds(json.loads(THRESHOLDS_FILE.read_text()))
        values.update(clean)
    except (OSError, ValueError):
        pass
    return values


def time_to_full(points, window=3600, minimum_span=900, minimum_rate=50 * 2**20):
    """Hours until free space reaches zero from (time, free bytes) samples, by a
    least-squares fit over the last `window` seconds. None if not shrinking steadily
    (needs at least 15 min of data and a loss of at least 50 MiB per hour)."""
    if not points:
        return None
    end = points[-1][0]
    recent = [(t, f) for t, f in points if t >= end - window]
    if len(recent) < 5 or recent[-1][0] - recent[0][0] < minimum_span:
        return None
    n = len(recent)
    mean_t = sum(t for t, _ in recent) / n
    mean_f = sum(f for _, f in recent) / n
    var = sum((t - mean_t) ** 2 for t, _ in recent)
    if not var:
        return None
    slope = sum((t - mean_t) * (f - mean_f) for t, f in recent) / var   # bytes per second
    if slope >= 0 or -slope * 3600 < minimum_rate:
        return None
    return recent[-1][1] / -slope / 3600

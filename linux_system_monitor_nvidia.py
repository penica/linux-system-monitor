"""Read-only, multi-device NVIDIA telemetry. All temperatures are °C and power is watts."""
import csv
import io
import math
import os
from pathlib import Path
import shutil
import subprocess
import time

INTERVAL = 5
DEVICE_FIELDS = ("uuid", "pci.bus_id", "name", "utilization.gpu", "memory.used", "memory.total",
                 "temperature.gpu", "power.draw", "fan.speed", "clocks.current.graphics")
PROCESS_FIELDS = ("gpu_uuid", "pid", "process_name", "used_gpu_memory")


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) and n >= 0 else None
    except (ValueError, TypeError):
        return None


def query(command, kind, fields):
    result = subprocess.run([command, "--query-" + kind + "=" + ",".join(fields),
                             "--format=csv,noheader,nounits"], capture_output=True, text=True,
                            timeout=4, env={**os.environ, "LC_ALL": "C"})
    if result.returncode:
        raise ValueError(f"{kind} query failed (exit {result.returncode}): "
                         + (result.stderr or result.stdout).strip()[:240])
    rows = []
    for row in csv.reader(io.StringIO(result.stdout), skipinitialspace=True):
        if not row:
            continue
        if len(row) != len(fields):
            raise ValueError(f"Unexpected nvidia-smi {kind} CSV format")
        rows.append(dict(zip(fields, (v.strip() for v in row))))
    return rows


def sample(command):
    data = {"interval": INTERVAL, "devices": []}
    try:
        devices = query(command, "gpu", DEVICE_FIELDS)
        for row in devices:
            metrics = {k: number(row[k]) for k in ("utilization.gpu", "memory.used", "memory.total")}
            data["devices"].append({
                "vendor": "nvidia", "id": row["uuid"], "pdev": row["pci.bus_id"].lower(),
                "name": row["name"], "available": True, "metrics": metrics,
                "temp": number(row["temperature.gpu"]), "power": number(row["power.draw"]),
                "fan_percent": number(row["fan.speed"]),
                "clocks": {"graphics": number(row["clocks.current.graphics"])}, "processes": [],
            })
        if devices:
            by_uuid = {g["id"]: g for g in data["devices"]}
            try:
                for row in query(command, "compute-apps", PROCESS_FIELDS):
                    gpu = by_uuid.get(row["gpu_uuid"])
                    if gpu is None or not row["pid"].isdecimal():
                        continue
                    mib = number(row["used_gpu_memory"])
                    gpu["processes"].append({"pid": int(row["pid"]), "comm": os.path.basename(row["process_name"]),
                                             "vram": int(mib * 2**20) if mib is not None else None})
                for gpu in by_uuid.values():
                    gpu["processes"].sort(key=lambda p: p["vram"] or 0, reverse=True)
            except (OSError, ValueError, subprocess.SubprocessError) as err:
                for gpu in by_uuid.values():
                    gpu["processes_problem"] = str(err)
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        data["error"] = str(err)
    data["time"] = time.time()
    return data


def present():
    for path in Path("/sys/bus/pci/devices").glob("*"):
        try:
            if (path/"vendor").read_text().strip() == "0x10de" and (path/"class").read_text().startswith("0x03"):
                return True
        except OSError:
            continue
    return False


def publish(write):
    command = shutil.which("nvidia-smi")
    if not command and not present():
        write("nvidia.json", {"time": time.time(), "interval": INTERVAL, "devices": [], "absent": True})
        return
    while True:
        started = time.monotonic()
        command = command or shutil.which("nvidia-smi")
        data = sample(command) if command else {"time": time.time(), "interval": INTERVAL, "devices": [],
                                                "error": "NVIDIA GPU detected; nvidia-smi is unavailable"}
        write("nvidia.json", data)
        time.sleep(max(.1, INTERVAL - (time.monotonic() - started)))


if __name__ == "__main__":
    import json
    print(json.dumps(sample("nvidia-smi")))

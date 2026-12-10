"""Prometheus text exposition from one complete, already collected web snapshot."""

import math

MAX_SAMPLE_AGE = 30
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# Key in the source snapshot, metric suffix, HELP text, conversion to base units.
CPU_FIELDS = (
    ("total", "cpu_usage_ratio", "Fraction of CPU time spent busy.", 0.01),
    ("count", "cpu_logical_processors", "Number of logical processors.", 1),
    (
        "pkg_temp",
        "cpu_package_temperature_celsius",
        "CPU package temperature in degrees Celsius.",
        1,
    ),
    (
        "core_temp_max",
        "cpu_core_temperature_max_celsius",
        "Highest core temperature in degrees Celsius.",
        1,
    ),
    ("freq_avg", "cpu_frequency_hertz", "Mean CPU frequency in hertz.", 10**9),
    ("freq_max", "cpu_frequency_max_hertz", "Highest sampled CPU frequency in hertz.", 10**9),
)
MEMORY_FIELDS = (
    ("total", "memory_total_bytes", "Total physical memory in bytes.", 1),
    ("available", "memory_available_bytes", "Available physical memory in bytes.", 1),
    ("swap_total", "swap_total_bytes", "Total swap capacity in bytes.", 1),
    ("swap_used", "swap_used_bytes", "Used swap in bytes.", 1),
)
GPU_DEVICE_FIELDS = (
    ("utilization.gpu", "gpu_utilization_ratio", "Fraction of time the GPU is busy.", 0.01),
    ("memory.used", "gpu_memory_used_bytes", "Device-wide used GPU memory in bytes.", 2**20),
    ("memory.total", "gpu_memory_total_bytes", "Device-wide GPU memory capacity in bytes.", 2**20),
)
GPU_SENSOR_FIELDS = (
    ("temp", "gpu_temperature_celsius", "GPU temperature in degrees Celsius.", 1),
    (
        "vram_temp",
        "gpu_memory_temperature_celsius",
        "GPU memory temperature in degrees Celsius.",
        1,
    ),
    ("power", "gpu_power_watts", "GPU power draw in watts.", 1),
    ("fan", "gpu_fan_rotations_per_second", "GPU fan speed in rotations per second.", 1 / 60),
    ("fan_percent", "gpu_fan_speed_ratio", "GPU fan speed as a fraction of maximum speed.", 0.01),
)
FS_FIELDS = (
    ("total", "filesystem_size_bytes", "Filesystem capacity in bytes.", 1),
    ("free", "filesystem_free_bytes", "Filesystem bytes available to an unprivileged user.", 1),
    ("used", "filesystem_used_bytes", "Used filesystem bytes.", 1),
)


def escape_label(value):
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render(status, version, now, interval):
    """Render a completed sample. Scraping does not trigger collection or wake a device."""
    families = {}

    def add(name, help_text, value, labels=None, scale=1, kind="gauge"):
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            return
        family = families.setdefault(name, (help_text, kind, []))
        labelset = tuple(sorted((labels or {}).items()))
        family[2].append((labelset, value * scale))

    def fields(source, definitions, labels=None):
        for key, name, description, scale in definitions:
            add(name, description, source.get(key), labels, scale)

    add("build_info", "Linux System Monitor build information.", 1, {"version": version})
    add("sample_timestamp_seconds", "Unix time of the last completed host sample.", status["time"])
    add("sample_interval_seconds", "Target host sampling interval in seconds.", interval)
    errors = status.get("errors", {})
    problems = {
        name: errors.get(name)
        for name in ("filesystems", "services", "addresses", "top_memory", "top_cpu")
    }
    problems["smart"] = status.get("smart_problem")
    problems["alerts"] = status.get("alerts", {}).get("problem")
    gpus = status.get("gpus", [])
    intel = next((gpu for gpu in gpus if gpu.get("vendor") == "intel"), None)
    if intel:
        # The sampler uses "starting" for a healthy helper in intentional standby.
        problem = intel.get("metrics_problem")
        problems["gpu_intel"] = intel.get("processes_problem") or (
            None if problem == "starting" else problem
        )
    if status.get("nvidia_problem") or any(gpu.get("vendor") == "nvidia" for gpu in gpus):
        problems["gpu_nvidia"] = status.get("nvidia_problem")
    for collector, problem in problems.items():
        add(
            "collector_up",
            "One if the collector reported no problem in the last host sample.",
            int(not problem),
            {"collector": collector},
        )

    if now - status["time"] <= MAX_SAMPLE_AGE:
        add("uptime_seconds", "Host uptime in seconds.", status.get("uptime"))
        cpu = status.get("cpu", {})
        fields(cpu, CPU_FIELDS)
        for package in cpu.get("packages", []):
            description = "CPU temperature by device and kind. AMD control is the fan-control scale."
            for kind, value in ((package["kind"], package["temp"]), ("control", package["control_temp"])):
                add("cpu_temperature_celsius", description, value, {"package": package["id"], "kind": kind})
        fields(status.get("memory", {}), MEMORY_FIELDS)
        for minutes, value in zip((1, 5, 15), status.get("load", [])):
            add(f"load{minutes}", f"System load average over {minutes} minutes.", value)
        pressure = status.get("pressure", {})
        for resource in ("cpu", "memory", "io"):
            for kind in ("some", "full"):
                add(
                    "pressure_ratio",
                    "Fraction of time stalled over the last ten seconds.",
                    pressure.get(f"{resource}_{kind}"),
                    {"resource": resource, "kind": kind},
                    0.01,
                )
        ecc = status.get("ecc") or {}
        for key, error_type in (("ce", "correctable"), ("ue", "uncorrectable")):
            add(
                "memory_ecc_errors_total",
                "ECC errors reported by EDAC since boot.",
                ecc.get(key),
                {"type": error_type},
                kind="counter",
            )
        for gpu in gpus:
            vendor = gpu["vendor"]
            if vendor == "nvidia" and status.get("nvidia_problem"):
                continue
            labels = {"gpu": gpu["id"], "vendor": vendor}
            add(
                "gpu_info",
                "GPU identity as reported by the driver.",
                1,
                {**labels, "name": gpu.get("name") or "", "pci": gpu.get("pdev") or ""},
            )
            if not gpu.get("metrics_problem"):
                fields(gpu.get("metrics") or {}, GPU_DEVICE_FIELDS, labels)
            fields(gpu, GPU_SENSOR_FIELDS, labels)
            if vendor == "intel" and not gpu.get("processes_problem"):
                add(
                    "gpu_process_memory_bytes",
                    "GPU memory attributed to observed processes in bytes.",
                    gpu.get("vram_processes"),
                    labels,
                )
                for engine in ("ccs", "rcs", "vcs", "bcs"):
                    add(
                        "gpu_engine_utilization_ratio",
                        "Observed Intel process engine utilization as a fraction.",
                        gpu.get("engines", {}).get(engine),
                        {**labels, "engine": engine},
                        0.01,
                    )
        if not problems["filesystems"]:
            for fs in status.get("filesystems", []):
                if not fs.get("problem"):
                    fields(fs, FS_FIELDS, {"mountpoint": fs["mount"]})
        for interface in status.get("network", []):
            if interface.get("virtual"):
                continue
            labels = {"device": interface["name"]}
            add(
                "network_receive_bytes_total",
                "Bytes received by the interface.",
                interface.get("rx_total"),
                labels,
                kind="counter",
            )
            add(
                "network_transmit_bytes_total",
                "Bytes transmitted by the interface.",
                interface.get("tx_total"),
                labels,
                kind="counter",
            )

    lines = []
    for name, (description, kind, samples) in sorted(families.items()):
        metric = "sysmon_" + name
        lines.extend((f"# HELP {metric} {description}", f"# TYPE {metric} {kind}"))
        for labels, value in sorted(samples):
            label_text = ",".join(f'{key}="{escape_label(val)}"' for key, val in labels)
            series = f"{metric}{{{label_text}}}" if labels else metric
            lines.append(f"{series} {value}")
    return "\n".join(lines) + "\n"

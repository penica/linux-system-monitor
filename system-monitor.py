#!/usr/bin/env python3
"""Live terminal monitor for Linux systems.

SMART health and per-process GPU memory come from linux-system-monitor-helper.service
through /run/linux-system-monitor; the monitor itself never uses sudo.
See /usr/share/doc/linux-system-monitor/README.md.
"""

import argparse
import curses
from pathlib import Path
import shutil
import socket
import sys
import time

# Shared collectors live next to this script in system-monitor/.
HERE = Path(__file__).resolve().parent        # the source tree (system-monitor.py may be a symlink)
sys.path[:0] = [str(HERE), str(HERE / "system-monitor")]
from linux_system_monitor_collect import *  # noqa: E402,F403
from linux_system_monitor_collect import TopCpu, build_sources  # noqa: E402


def scaled(value, suffix=""):
    if value is None:
        return "-"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}{suffix}"
        value /= 1024


def formatted(value, spec):
    return format(value, spec) if value is not None else "-"


def meter(percent, width):
    if percent is None:
        return "[" + "?" * width + "]"
    filled = round(min(max(percent, 0), 100) * width / 100)
    return "[" + "|" * filled + " " * (width - filled) + "]"


def usage_color(percent, medium=70, high=90):
    if percent is None:
        return "dim"
    if percent >= high:
        return "high"
    if percent >= medium:
        return "medium"
    return "low"


def usage_bar(percent, width):
    return (f"{meter(percent, width)} {formatted(percent, '.1f'):>5}%", usage_color(percent))


def memory_row(name, total, available, width):
    if total is None or available is None:
        return (f"  {name}  unavailable",)
    if total == 0:
        return (f"  {name}  disabled",)
    used = max(0, total - available)
    percent = 100 * used / total
    return (f"  {name:<4} ", usage_bar(percent, width),
            f"  {scaled(used)} / {scaled(total)}")


def state_style(active):
    return {"active": "low", "failed": "high", "activating": "medium",
            "deactivating": "medium", "reloading": "medium"}.get(active, "dim")


def cpu_temperature_rows(thermal, limits):
    rows = []
    measured = thermal["pkg_temp"]
    if measured is not None:
        label = "CPU die " + thermal["temp_label"] if thermal["temp_kind"] == "die" else thermal["temp_label"]
        rows.append((f"  {label} ", (f"{measured:g} C", usage_color(
            measured, limits["cpu_temp_warn"], limits["cpu_temp_alert"]))))
    if thermal["control_temp"] is not None:
        value = thermal["control_temp"]
        threshold = limits["cpu_control_temp_alert"]
        triggered = measured is None and threshold > 0 and value >= threshold
        row = ("  Fan control (Tctl) ", (f"{value:g} C", "high" if triggered else "dim"))
        if measured is None:
            alert_state = f"alert at {threshold:g} C" if threshold else "CPU alert off (enable in Settings)"
            row += (f"  {alert_state}",)
        rows.append(row)
    if measured is None and thermal["control_temp"] is None:
        rows.append(("  CPU temperature unavailable (no readable package or die sensor)",))
    if len(thermal["packages"]) > 1:
        for device in thermal["packages"]:
            readings = []
            if device["temp"] is not None:
                readings.append(f"{device['label']} {device['temp']:g} C")
            if device["control_temp"] is not None:
                readings.append(f"Tctl {device['control_temp']:g} C")
            rows.append((f"    {device['source']} {device['id']}: " + (", ".join(readings) or "unavailable"),))
    if thermal["core_temp_max"] is not None:
        rows.append((f"  Hottest core {thermal['core_temp_max']:g} C",))
    return rows


def dashboard(current, previous, ctx, width):
    """Build screen rows. ctx holds static device info and the background pollers."""
    first = previous is current
    now, before = current["time"], previous["time"]
    elapsed = max(now - before, 0.001)
    old_cpu = {} if first else previous["cpu"]
    old_disks = {} if first else previous["disks"]
    old_network = {} if first else previous["network"]
    rows = []

    def line(*parts):
        rows.append(parts)

    def section(title):
        line((title, "heading"))

    def poll_error(poller, label):
        if poller.error:
            line((f"  {label}: {poller.error}", "high"))

    # CPU
    cpu = current["cpu"]
    total = cpu_load(cpu["cpu"], old_cpu.get("cpu")) if "cpu" in cpu else None
    cores = sorted((name for name in cpu if name != "cpu"), key=lambda name: int(name[3:]))
    line((" CPU  |  ", "heading"), (f"{formatted(total, '.1f')}%", usage_color(total)),
         (f" overall  |  {len(cores)} logical CPUs", "heading"))
    rows.extend(cpu_temperature_rows(current["cpu_temperatures"], load_thresholds()))
    freq_avg, freq_max = current["cpu_frequency"]
    line(f"  Clock {formatted(freq_avg / 1e6 if freq_avg else None, '.2f')} GHz avg"
         f" / {formatted(freq_max / 1e6 if freq_max else None, '.2f')} max")
    columns = max(1, min(4, (width - 1) // 19))
    bar_width = min(16, max(3, (width - 1) // columns - 16))
    for start in range(0, len(cores), columns):
        parts = []
        for name in cores[start:start + columns]:
            percent = cpu_load(cpu[name], old_cpu.get(name))
            parts.extend((f"  {name:<5} ",
                          (f"{meter(percent, bar_width)} {formatted(percent, '4.0f'):>4}%",
                           usage_color(percent))))
        line(*parts)
    # Cooling from HP firmware sensors (hp-wmi-sensors)
    hp = current.get("hp_sensors") or []
    if hp:
        parts = ["  Cooling "]
        for kind, label, value, fault in hp:
            if kind == "temp" and "Ambient" in label:
                ambient = value / 1000 if value is not None else None
                parts.append((f" ambient {formatted(ambient, '.0f')} C ", usage_color(ambient, 30, 35)))
        for kind, label, value, fault in hp:
            if kind == "fan":
                short = label.replace(" Fan0", "").replace(" Fan", "").replace(" Chassis", "")
                parts.append((f" {short} {'FAULT' if fault else formatted(value, 'd')}",
                              "high" if fault or value == 0 else None))
        parts.append(" RPM")
        line(*parts)
    top_cpu = ctx["cpu_top"].value
    if top_cpu:
        line(("  Process         CPU", "heading"))
        for proc in top_cpu:
            line(f"  {proc['comm'][:12]:<12} ", (f"{proc['cpu']:>6.1f}%", usage_color(proc["cpu"])),
                 f"  pid {proc['pid']:<8} {proc['unit'] or proc['user']}")

    # Memory and pressure
    section(" MEMORY & PRESSURE")
    memory = current["memory"]
    bar_width = min(22, max(4, width - 37))
    line(*memory_row("RAM", memory.get("MemTotal"), memory.get("MemAvailable"), bar_width))
    line(*memory_row("Swap", memory.get("SwapTotal"), memory.get("SwapFree"), bar_width))
    psi = current["pressure"]
    if psi:
        parts = ["  PSI 10s "]
        for resource, label in (("cpu", "CPU"), ("memory", "Mem"), ("io", "IO")):
            if width < 80 and resource == "io":
                line(*parts)
                parts = ["         "]
            for kind in ("some", "full"):
                value = psi.get((resource, kind))
                if value is None or (resource == "cpu" and kind == "full"):
                    continue
                medium, high = (10, 25) if kind == "some" else (5, 15)
                parts.extend((f" {label} {kind} ", (f"{value:.1f}%", usage_color(value, medium, high))))
        line(*parts)
    else:
        line("  Pressure stall information unavailable")
    ecc = current.get("ecc")
    if ecc:
        style = "high" if ecc["ue"] else "medium" if ecc["ce"] else "low"
        line("  ECC errors since boot  ", (f"corrected {ecc['ce']}  uncorrected {ecc['ue']}", style),
             f"  ({len(ecc['dimms'])} DIMMs)")
    top = ctx["memory_top"]
    if top.value:
        line(("  Process         RSS        Swap", "heading"))
        for proc in top.value:
            line(f"  {proc['comm'][:12]:<12} {scaled(proc['rss']):>10} ",
                 (f"{scaled(proc['swap']):>10}", "medium" if proc["swap"] >= 1 << 30 else None),
                 f"  pid {proc['pid']:<8} {proc['unit']}")
    poll_error(top, "Process memory scan failed")

    # Filesystems
    section(" FILESYSTEMS")
    fs_poll = ctx["filesystems"]
    fs_bar = min(16, max(4, width - 62))
    for target, network, usage, problem in fs_poll.value or ():
        name = target if len(target) <= 22 else "..." + target[-19:]
        tag = " nfs" if network else ""
        if usage is None:
            line(f"  {name:<22}{tag}  ", (problem, "high"))
            continue
        used, free, total_bytes = usage
        # Same as df: reserved root blocks count as unavailable.
        percent = 100 * used / (used + free) if used + free else None
        size = f" of {scaled(total_bytes)}" if width >= 90 else ""
        line(f"  {name:<22} ", (f"{meter(percent, fs_bar)} {formatted(percent, '.0f'):>3}%",
                                usage_color(percent, 85, 95)),
             f"  {scaled(free):>10} free{size}{tag}")
    if fs_poll.value is None and not fs_poll.error:
        line(("  measuring...", "dim"))
    poll_error(fs_poll, "Filesystem check failed")

    # Services
    section(" SERVICES")
    svc_poll = ctx["services"]
    states = svc_poll.value or {}
    parts, used = [], 0
    for label, unit in SERVICES:
        active, sub = states.get(unit, ("?", "?"))
        text = f"  {label} {active if active != 'active' else sub}"
        if used and used + len(text) > width - 2:
            line(*parts)
            parts, used = [], 0
        parts.append((text, state_style(active)))
        used += len(text)
    if parts:
        line(*parts)
    poll_error(svc_poll, "systemctl query failed")

    # GPU
    nvidia, nv_problem = nvidia_status()
    device = ctx["device"]
    if device:
        section(f" GPU  |  {ctx['gpu_name']}")
        gpu_data, gpu_problem = helper_file("gpu.json")
        metrics = (gpu_data or {}).get("metrics")
        gpu_poll = None
        if metrics and not gpu_problem:
            values = tuple(metrics.get(field) for field in GPU_FIELDS)
        elif gpu_data and gpu_data.get("standby") and not gpu_problem:
            values = None  # helper starts xpu-smi within 2 s of noticing this monitor
        else:
            # Helper unavailable: run xpu-smi locally (about 1.2 s of CPU per call).
            if ctx["gpu"] is None and ctx["xpu_smi"]:
                ctx["gpu"] = Poller(gpu_stats, max(1, ctx["interval"]), ctx["xpu_smi"], device.name)
            gpu_poll = ctx["gpu"]
            values = gpu_poll.value if gpu_poll else None
            line((f"  GPU metrics: local xpu-smi ({gpu_problem or 'no helper metrics'})", "medium"))
        usage, used_mib, capacity, compute, render, media, copy = values or (None,) * len(GPU_FIELDS)
        sensors = current["gpu_sensors"]
        vram_percent = 100 * used_mib / capacity if used_mib is not None and capacity else None
        engine_width = min(bar_width, max(3, (width - 39) // 2))
        line("  Engine  ", usage_bar(usage, engine_width))
        for engines in ((("Compute", compute), ("Render", render)),
                        (("Media", media), ("Copy", copy))):
            parts = []
            for name, percent in engines:
                parts.extend((f"  {name:<7} ", usage_bar(percent, engine_width)))
            line(*parts)
        line("  VRAM    ", usage_bar(vram_percent, engine_width), "  ",
             f"{scaled(used_mib * 1048576 if used_mib is not None else None)} / "
             f"{scaled(capacity * 1048576 if capacity is not None else None)}")
        pcie, pcie_problem = helper_file("pcie.json")
        if pcie_problem or pcie is None:
            line((f"  PCIe: {pcie_problem}", "medium"))
        else:
            parts = ["  PCIe    "]
            for key, label, style in (("in", "to GPU", "rx"), ("out", "from GPU", "tx")):
                parts.append((f"{label} {scaled(pcie['rate'][key], '/s'):>12}   ", style))
            line(*parts)
            line((f"          60 s peak {scaled(pcie['peak']['in'], '/s')} to, "
                  f"{scaled(pcie['peak']['out'], '/s')} from  ({pcie['link']})", "dim"))
        if ctx["xpu_smi"] is None:
            line(("  xpu-smi not found: engine and VRAM metrics unavailable", "medium"))
        if gpu_poll is not None:
            poll_error(gpu_poll, "xpu-smi failed")
        energy = sensors.get("energy")
        old_energy = None if first else previous["gpu_sensors"].get("energy")
        watts = None
        if energy is not None and old_energy is not None and energy >= old_energy:
            watts = (energy - old_energy) / elapsed / 1_000_000
        temp, vram_temp = sensors.get("temp"), sensors.get("vram_temp")
        line(f"  GPU {formatted(temp / 1000 if temp is not None else None, '.0f')} C   "
             f"VRAM {formatted(vram_temp / 1000 if vram_temp is not None else None, '.0f')} C   "
             f"Board {formatted(watts, '.1f')} W   Fan {formatted(sensors.get('fan'), 'd')} RPM")
        clocks = current["clocks"]
        if clocks:
            line("  " + "   ".join(f"{name} {formatted(clock, 'd')} MHz"
                                    for name, clock in clocks.items()))

        procs, problem = helper_file("gpu-procs.json")
        if problem or procs is None:
            if ctx["own_gpu"] is None:
                ctx["own_gpu"] = Poller(own_gpu_processes, 3)
            procs = ctx["own_gpu"].value or {"processes": []}
            line((f"  Processes: own only ({problem})", "medium"))
        pdev = device.name
        listed = [p for p in procs.get("processes", [])
                  if p.get("pdev") == pdev and p.get("comm") != "xpu-smi"
                  and (p.get("vram", 0) > 0 or max(p.get("busy", {}).values(), default=0) > 0)]
        if listed:
            line(("  Process         VRAM   Busy", "heading"))
            for proc in listed[:6]:
                who = proc.get("unit") or proc.get("user", "")
                busy = max(proc["busy"].values(), default=None) if "busy" in proc else None
                line(f"  {proc.get('comm', '?'):<12} {scaled(proc['vram']):>10} ",
                     (f"{formatted(busy, '.0f'):>4}%", usage_color(busy)),
                     f"  pid {proc['pid']:<8} {who}")
            if len(listed) > 6:
                rest = sum(p["vram"] for p in listed[6:])
                line((f"  {len(listed) - 6} more     {scaled(rest):>10}", "dim"))
        else:
            line(("  No process holds VRAM", "dim"))
    for gpu in nvidia:
        section(f" GPU  |  {gpu['name']}  [{gpu['pdev']}]")
        met = gpu["metrics"]
        line("  GPU busy ", usage_bar(met["utilization.gpu"], bar_width),
             f"   VRAM {formatted(met['memory.used'], '.0f')} / {formatted(met['memory.total'], '.0f')} MiB")
        line(f"  Temperature {formatted(gpu['temp'], '.0f')} C   Board {formatted(gpu['power'], '.1f')} W   "
             f"Fan {formatted(gpu['fan_percent'], '.0f')} %   Clock {formatted(gpu['clocks']['graphics'], '.0f')} MHz")
        for proc in gpu["processes"][:6]:
            line(f"  PID {proc['pid']:<8} {proc['comm']}   {scaled(proc['vram'])} VRAM")
        if gpu.get("processes_problem"):
            line((gpu["processes_problem"], "medium"))
    if nv_problem:
        line((f"  NVIDIA telemetry: {nv_problem}", "medium"))
    elif not device and not nvidia:
        line("  No supported GPU detected")

    # Disks
    section(" DISK I/O & SMART")
    smart_data, smart_problem = helper_file("smart.json")
    smart = {d["device"]: d for d in (smart_data or {}).get("drives", []) if d.get("device")}
    if smart_problem:
        line((f"  SMART: {smart_problem}", "high" if smart_data is None else "medium"))
    inline_health = width >= 80
    capacity_heading = f"{'Capacity':>10} " if inline_health else ""
    line(f"  {'Device':<9} {capacity_heading}", (f"{'Read':>11}", "rx"), " ", (f"{'Write':>11}", "tx"),
         " ", (f"{'R/s':>6}", "rx"), " ", (f"{'W/s':>6}", "tx"), f" {'Busy':>5}",
         "  SMART  Temp" if inline_health else "")
    disks = current["disks"]
    for name, (counters, capacity) in sorted(disks.items()):
        old_counters, _ = old_disks.get(name, (None, None))
        read_sectors, write_sectors, reads, writes, busy_ms = deltas(counters, old_counters)
        read_rate = scaled(read_sectors * 512 / elapsed if read_sectors is not None else None, "/s")
        write_rate = scaled(write_sectors * 512 / elapsed if write_sectors is not None else None, "/s")
        read_ops = formatted(reads / elapsed if reads is not None else None, ".0f")
        write_ops = formatted(writes / elapsed if writes is not None else None, ".0f")
        busy = min(100, busy_ms / (elapsed * 10)) if busy_ms is not None else None
        drive = smart.get(name, {})
        health = drive.get("health", "N/A")
        style = {"PASS": "low", "WARN": "medium", "FAIL": "high", "ERR": "high"}.get(health, "dim")
        temperature = drive.get("temperature")
        disk_temp = f"{temperature} C" if temperature is not None else "-"
        short_health = (f"{health:<4}", style)
        health_columns = ("  ", short_health, f"  {disk_temp:>5}") if inline_health else ()
        disk_size = scaled(capacity)
        size_column = f"{disk_size:>10} " if inline_health else ""
        line(f"  {name:<9} {size_column}", (f"{read_rate:>11}", "rx"), " ", (f"{write_rate:>11}", "tx"),
             " ", (f"{read_ops:>6}", "rx"), " ", (f"{write_ops:>6}", "tx"),
             " ", (f"{formatted(busy, '.0f'):>4}%", usage_color(busy)), *health_columns)
        if not inline_health:
            line(f"    {disk_size}  SMART ", short_health, f"  {disk_temp}")
        details = drive.get("error") or drive.get("details")
        if details:
            line(("    " + details, style if health in ("WARN", "FAIL", "ERR") else "dim"))
    if not disks:
        line("  No physical block devices visible")

    # Network
    section(" NETWORK")
    line(f"  {'Interface':<15} ", (f"{'RX':>12}", "rx"), " ", (f"{'TX':>12}", "tx"),
         " ", (f"{'RX total':>12}", "rx"), " ", (f"{'TX total':>12}", "tx"))
    addresses = ctx["addresses"]
    for name, counters in sorted(current["network"].items()):
        rx, tx = deltas(counters, old_network.get(name))
        rx_rate = scaled(rx / elapsed if rx is not None else None, "/s")
        tx_rate = scaled(tx / elapsed if tx is not None else None, "/s")
        line(f"  {name:<15} ", (f"{rx_rate:>12}", "rx"), " ", (f"{tx_rate:>12}", "tx"),
             " ", (f"{scaled(counters[0]):>12}", "rx"),
             " ", (f"{scaled(counters[1]):>12}", "tx"))
        if addresses.value is not None:
            for address in addresses.value.get(name) or ("No IPv4 address assigned",):
                line(f"    {address}")
    if not current["network"]:
        line("  No active network interfaces")
    poll_error(addresses, "Address query failed")
    return rows


# ---------------------------------------------------------------- curses

def terminal_styles():
    styles = {"heading": curses.A_BOLD, "dim": curses.A_DIM}
    if not curses.has_colors():
        return styles
    background = curses.COLOR_BLACK
    try:
        curses.use_default_colors()
        background = -1
    except curses.error:
        pass
    colors = {
        "heading": curses.COLOR_CYAN,
        "low": curses.COLOR_GREEN,
        "medium": curses.COLOR_YELLOW,
        "high": curses.COLOR_RED,
        "rx": curses.COLOR_CYAN,
        "tx": curses.COLOR_MAGENTA,
    }
    for pair, (name, color) in enumerate(colors.items(), start=1):
        curses.init_pair(pair, color, background)
        styles[name] = styles.get(name, curses.A_NORMAL) | curses.color_pair(pair)
    return styles


def draw_row(screen, y, parts, width, styles):
    x = 0
    for part in parts:
        remaining = width - x - 1
        if remaining <= 0:
            break
        content, style = (part, None) if isinstance(part, str) else part
        screen.addnstr(y, x, content, remaining, styles.get(style, curses.A_NORMAL))
        x += len(content)


def build_context(interval):
    device, gpu_name = arc_device()
    xpu_smi = shutil.which("xpu-smi") if device else None
    ctx = {
        "device": device, "gpu_name": gpu_name, "xpu_smi": xpu_smi,
        "filesystems": Poller(Filesystems(), 10),
        "services": Poller(service_states, 5, [unit for _, unit in SERVICES]),
        "addresses": Poller(interface_addresses, 10),
        "memory_top": Poller(top_memory, 5),
        "cpu_top": Poller(TopCpu(5), 5),
        # Started only if the helper's data is unavailable.
        "own_gpu": None, "gpu": None, "interval": interval,
    }
    return ctx, build_sources(device)


def run(screen, interval):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    styles = terminal_styles()
    screen.timeout(250)
    ctx, sources = build_context(interval)
    current = previous = snapshot(sources)
    next_sample = time.monotonic() + interval
    offset, visible, last_offset = 0, 0, 0
    key = -1
    last_draw, last_size = 0.0, None

    while True:
        # Background pollers are daemon threads, so quitting never waits on them.
        if key in (ord("q"), ord("Q"), 27):
            return
        if key in (curses.KEY_DOWN, ord("j")):
            offset += 1
        elif key in (curses.KEY_UP, ord("k")):
            offset -= 1
        elif key == curses.KEY_NPAGE:
            offset += visible
        elif key == curses.KEY_PPAGE:
            offset -= visible
        elif key == curses.KEY_HOME:
            offset = 0
        elif key == curses.KEY_END:
            offset = last_offset

        now = time.monotonic()
        changed = key != -1
        if now >= next_sample:
            previous, current = current, snapshot(sources)
            next_sample = now + interval
            changed = True
        height, width = screen.getmaxyx()
        # Redraw only for new data, a key, a resize, or the once-a-second clock.
        if changed or (height, width) != last_size or now - last_draw >= 1:
            last_draw, last_size = now, (height, width)
            rows = dashboard(current, previous, ctx, width)
            visible = max(0, height - 2)
            last_offset = max(0, len(rows) - visible)
            offset = max(0, min(offset, last_offset))
            screen.erase()
            screen.addnstr(0, 0, f" {socket.gethostname()}  |  System monitor  |  "
                           f"{time.strftime('%H:%M:%S')}", width - 1, styles["heading"])
            for y, parts in enumerate(rows[offset:offset + visible], start=1):
                draw_row(screen, y, parts, width, styles)
            if height >= 2:
                footer = f" q Quit  |  Up/Down Scroll  |  {interval:g}s refresh"
                if last_offset:
                    footer += f"  |  {offset + 1}-{min(offset + visible, len(rows))}/{len(rows)}"
                screen.addnstr(height - 1, 0, footer, width - 1, curses.A_REVERSE)
            screen.refresh()
        key = screen.getch()


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--interval", type=float, default=1.0,
                        help="system refresh interval in seconds (default: 1)")
    args = parser.parse_args()
    if not 0.2 <= args.interval <= 60:
        parser.error("--interval must be between 0.2 and 60 seconds")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("run the monitor in an interactive terminal")
    try:
        curses.wrapper(run, args.interval)
    except KeyboardInterrupt:
        return 0
    except curses.error as error:
        parser.exit(1, f"Terminal error: {error}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

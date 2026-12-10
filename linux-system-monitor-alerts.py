#!/usr/bin/env python3
"""Email alerts for Linux systems, run as linux-system-monitor-alerts.service (unprivileged).

Checks every 60 s. Thresholds come from /etc/linux-system-monitor-thresholds/thresholds.json
(editable on the web page) and are re-read on every check. A problem must be
seen on `alert_confirmations` consecutive checks, and each alert is emailed at
most once per `alert_repeat_hours`, even if it clears and comes back. Send times
persist in $STATE_DIRECTORY/alerts.json. SMART data comes from
linux-system-monitor-helper.service via /run/linux-system-monitor. A short "monitoring is
alive" email goes out every Monday at 09:00.

  --check              print the current problems and exit (sends nothing)
  --test               send one test email and exit
  --unit-failed UNIT   email that a monitoring unit failed (used by OnFailure=)
"""

import argparse
from collections import deque
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import json
import os
from pathlib import Path
import smtplib
import socket
import sqlite3
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.environ.get("COLLECT_PATH", str(Path(__file__).resolve().parent)))
import monitor_hook_queue as webhook
from linux_system_monitor_collect import SERVICES as WATCHED, cpu_temperatures, load_thresholds, nvidia_status, time_to_full  # noqa: E402

ALERT_TO = os.environ.get("ALERT_TO", "")
ALERT_FROM = os.environ.get("ALERT_FROM", "root@" + socket.gethostname())
STATE = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/linux-system-monitor-alerts")) / "alerts.json"
HELPER_RUN = Path("/run/linux-system-monitor")
ACTIVE = Path(os.environ.get("RUNTIME_DIRECTORY", "/run/linux-system-monitor-alerts")) / "active.json"
CHECK_INTERVAL = 60
HEARTBEAT_WEEKDAY, HEARTBEAT_HOUR = 0, 9          # Monday 09:00 local time
SERVICES = tuple(unit for _, unit in WATCHED if unit != "linux-system-monitor-alerts.service")
NETWORK_FS = ("nfs", "nfs4", "cifs", "smb3")
FS_HISTORY = {}                                   # mount -> deque of (time, free bytes)


def log(message):
    print(message, flush=True)


def scaled(value):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
        value /= 1024


def statvfs_with_timeout(target, timeout):
    box = {}

    def probe():
        try:
            box["stat"] = os.statvfs(target)
        except OSError as error:
            box["error"] = error

    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(timeout)
    return box.get("stat")


def read_number(path):
    try:
        return int(Path(path).read_text().strip())
    except (OSError, ValueError):
        return None


def hwmon_by_name(name):
    for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
        try:
            if (hwmon / "name").read_text().strip() == name:
                yield hwmon
        except OSError:
            continue


def labelled(hwmon, prefix):
    """{label: input path} for one hwmon device."""
    found = {}
    for label_file in hwmon.glob(f"{prefix}*_label"):
        try:
            found[label_file.read_text().strip()] = hwmon / label_file.name.replace("_label", "_input")
        except OSError:
            continue
    return found


# ---------------------------------------------------------------- checks

def filesystem_problems(limits):
    problems, seen, now = {}, set(), time.time()
    for line in Path("/proc/self/mounts").read_text().splitlines():
        source, target, fstype = line.split()[:3]
        target = target.replace("\\040", " ")
        if source in seen:
            continue
        network = fstype in NETWORK_FS
        if not network and not (source.startswith("/dev/") and not source.startswith("/dev/loop")):
            continue
        seen.add(source)
        stat = statvfs_with_timeout(target, 3 if network else 10)
        if stat is None or not stat.f_blocks:
            continue  # unreadable or not responding: not a capacity alert
        used = (stat.f_blocks - stat.f_bfree) * stat.f_frsize
        free = stat.f_bavail * stat.f_frsize
        size = stat.f_blocks * stat.f_frsize
        percent = 100 * used / (used + free) if used + free else 0
        if percent >= limits["fs_alert_percent"]:
            problems[f"fs:{target}"] = (f"Filesystem {target} is {percent:.0f}% full "
                                        f"({scaled(free)} available of {scaled(size)})")
        history = FS_HISTORY.setdefault(target, deque(maxlen=180))
        history.append((now, free))
        hours = time_to_full(list(history))
        if limits["fs_hours_to_full"] and hours is not None and hours <= limits["fs_hours_to_full"]:
            problems[f"fs-trend:{target}"] = (
                f"Filesystem {target} is filling up: about {hours:.1f} h until full at the last "
                f"hour's rate ({scaled(free)} available, {percent:.0f}% used)")
    return problems


def memory_problems(limits):
    memory = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, _, value = line.partition(":")
        memory[name] = int(value.split()[0]) * 1024
    pressure = {}
    for line in Path("/proc/pressure/memory").read_text().splitlines():
        kind, *fields = line.split()
        pressure[kind] = dict(field.split("=") for field in fields)
    some60 = float(pressure.get("some", {}).get("avg60", 0))
    full60 = float(pressure.get("full", {}).get("avg60", 0))
    swap_total, swap_free = memory.get("SwapTotal", 0), memory.get("SwapFree", 0)
    swap_percent = 100 * (swap_total - swap_free) / swap_total if swap_total else 0
    available = memory.get("MemAvailable", 0)
    # Full swap alone is harmless; alert when it coincides with real memory stalls.
    if swap_percent >= limits["swap_alert_percent"] and some60 >= limits["memory_psi_alert"]:
        return {"memory:pressure": (
            f"Memory pressure: swap {swap_percent:.0f}% used, tasks stalled on memory "
            f"{some60:.1f}% of the last minute (full stall {full60:.1f}%), "
            f"{scaled(available)} RAM available of {scaled(memory.get('MemTotal', 0))}")}
    return {}


def helper_json(name):
    path = HELPER_RUN / name
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        return None, f"cannot read {path}: {error}"
    age = time.time() - data.get("time", 0)
    if age > 3 * data.get("interval", 60) + 5:
        return data, f"{path} is {age / 60:.0f} min old"
    return data, None


def smart_problems(limits):
    data, problem = helper_json("smart.json")
    if problem:
        return {"helper:smart": f"SMART data unavailable ({problem}); "
                                f"check linux-system-monitor-helper.service"}
    problems = {}
    if data.get("error"):
        problems["helper:smart"] = f"SMART helper error: {data['error']}"
    for drive in data.get("drives", []):
        health = drive.get("health")
        if health in ("WARN", "FAIL", "ERR"):
            detail = drive.get("error") or drive.get("details") or ""
            problems[f"smart:{drive.get('serial')}:{health}"] = (
                f"SMART {health} on {drive.get('model')} serial {drive.get('serial')} "
                f"({drive.get('device')}): {detail}")
    return problems


def service_problems(limits):
    result = subprocess.run(["systemctl", "show", "--property=Id,ActiveState,SubState,Result",
                             "--", *SERVICES], capture_output=True, text=True, timeout=10, check=True)
    problems, current = {}, {}
    for line in result.stdout.splitlines() + [""]:
        if line.strip():
            key, _, value = line.partition("=")
            current[key] = value
            continue
        unit, state = current.get("Id"), current.get("ActiveState")
        if unit and state in ("failed", "inactive"):
            problems[f"service:{unit}"] = (f"Service {unit} is {state} ({current.get('SubState')}, "
                                           f"result {current.get('Result')})")
        current = {}
    return problems


def hardware_problems(limits):
    """ECC memory errors (EDAC counts since boot) and HP firmware fan faults."""
    problems, ce, ue, dimms = {}, 0, 0, []
    for mc in sorted(Path("/sys/devices/system/edac/mc").glob("mc[0-9]*")):
        ce += read_number(mc / "ce_count") or 0
        ue += read_number(mc / "ue_count") or 0
        for dimm in sorted(mc.glob("dimm[0-9]*")):
            counts = [read_number(dimm / f"dimm_{k}_count") or 0 for k in ("ce", "ue")]
            if any(counts):
                dimms.append(f"{(dimm / 'dimm_label').read_text().strip()} "
                             f"(corrected {counts[0]}, uncorrected {counts[1]})")
    where = f" on {'; '.join(dimms)}" if dimms else ""
    if ue:
        problems["memory:ecc:uncorrected"] = (f"{ue} uncorrected ECC memory error(s) since boot{where}. "
                                              "Check journalctl -k | grep -i edac")
    if ce >= limits["ecc_corrected_alert"]:
        problems["memory:ecc:corrected"] = (f"{ce} corrected ECC memory error(s) since boot{where}. "
                                            "A rising count is an early sign of a failing DIMM")
    for hwmon in hwmon_by_name("hp_wmi_sensors"):
        for label, path in labelled(hwmon, "fan").items():
            base = str(path)[:-len("_input")]
            fault = Path(f"{base}_fault")
            rpm = read_number(path)
            if (fault.exists() and fault.read_text().strip() == "1") or rpm == 0:
                problems[f"fan:{label}"] = f"Fan {label} reports a fault ({rpm} RPM)"
    return problems


def temperature_problems(limits):
    """Check measured CPU, optional control-only CPU, GPU and system temperatures."""
    problems = {}
    cpu = cpu_temperatures()
    control_only = cpu["temp_kind"] == "control"
    threshold = limits["cpu_control_temp_alert"] if control_only else limits["cpu_temp_alert"]
    temp = cpu["control_temp"] if control_only else cpu["pkg_temp"]
    if temp is not None and threshold and temp >= threshold:
        key = "temp:cpu_control" if control_only else "temp:cpu"
        problems[key] = (f"CPU {cpu['temp_kind']} temperature ({cpu['temp_label']}, device "
                         f"{cpu['temp_package']}) is {temp:g} °C (alert at {threshold:g} °C)")
    checks = [("xe", "temp", lambda l: l == "pkg", "gpu", "GPU", "gpu_temp_alert"),
              ("hp_wmi_sensors", "temp", lambda l: "Ambient" in l, "ambient", "System ambient", "ambient_alert")]
    for driver, prefix, match, key, name, setting in checks:
        readings = [read_number(path) for hwmon in hwmon_by_name(driver)
                    for label, path in labelled(hwmon, prefix).items() if match(label)]
        readings = [r / 1000 for r in readings if r is not None]
        if readings and max(readings) >= limits[setting]:
            problems[f"temp:{key}"] = (f"{name} temperature is {max(readings):.0f} °C "
                                       f"(alert at {limits[setting]} °C)")
    cards, error = nvidia_status()
    if error:
        problems["gpu:nvidia:telemetry"] = error
    for card in cards:
        temp = card["temp"]
        if temp is not None and temp >= limits["gpu_temp_alert"]:
            problems["temp:" + card["id"]] = f"{card['name']} ({card['pdev']}) temperature is {temp:.0f} °C"
    return problems


CHECKS = (filesystem_problems, memory_problems, smart_problems, service_problems,
          hardware_problems, temperature_problems)


def collect(limits):
    problems = {}
    for check in CHECKS:
        try:
            problems.update(check(limits))
        except Exception as error:
            problems[f"check:{check.__name__}"] = f"Alert check {check.__name__} failed: {error}"
    return problems


# ---------------------------------------------------------------- mail and state

def send(subject, body):
    if not ALERT_TO:
        raise RuntimeError("ALERT_TO is not set")
    message = EmailMessage()
    message["From"] = ALERT_FROM
    message["To"] = ALERT_TO
    message["Subject"] = subject[:200]
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid()
    message.set_content(body)
    with smtplib.SMTP("127.0.0.1", 25, timeout=30) as smtp:
        smtp.send_message(message)


def load_state():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(temporary, STATE)


def publish(problems, streak, state, since, mail, limits):
    """World-readable snapshot of current problems and mail health for the web monitor."""
    data = {"time": time.time(), "interval": CHECK_INTERVAL, "mail": mail,
            "confirmations": limits["alert_confirmations"], "problems": [
                {"key": key, "message": message, "since": since.get(key),
                 "confirmed": streak.get(key, 0) >= limits["alert_confirmations"],
                 "last_sent": state.get(key, {}).get("last_sent")}
                for key, message in sorted(problems.items())]}
    try:
        temporary = ACTIVE.with_suffix(".tmp")
        temporary.write_text(json.dumps(data))
        temporary.chmod(0o644)
        os.replace(temporary, ACTIVE)
    except OSError as error:
        log(f"cannot publish {ACTIVE}: {error}")


def heartbeat_due(state, now):
    """True once per week, at the first check on or after Monday 09:00."""
    local = time.localtime(now)
    days_back = (local.tm_wday - HEARTBEAT_WEEKDAY) % 7
    slot = time.mktime((local.tm_year, local.tm_mon, local.tm_mday - days_back, HEARTBEAT_HOUR, 0, 0, 0, 0, -1))
    if slot > now:
        slot -= 7 * 86400
    return state.get("_heartbeat", {}).get("last_sent", 0) < slot


def heartbeat_body(host, problems, limits):
    lines = [f"{host} monitoring is running. This weekly message confirms that alert email works.", ""]
    lines += ([f"Active problems ({len(problems)}):"] + [f"- {m}" for m in problems.values()]
              if problems else ["No active problems."])
    for target in ("/",):
        stat = statvfs_with_timeout(target, 5)
        if stat:
            lines.append(f"Free on {target}: {scaled(stat.f_bavail * stat.f_frsize)}")
    lines += ["", f"Alert thresholds: filesystem {limits['fs_alert_percent']}%, "
                  f"full within {limits['fs_hours_to_full']} h, CPU {limits['cpu_temp_alert']} °C, "
                  f"GPU {limits['gpu_temp_alert']} °C, ambient {limits['ambient_alert']} °C.",
              "Dashboard: local monitor on port 8098."]
    return "\n".join(lines)


def update_webhook(function, *args):
    try:
        gen = webhook.generation()
        if gen:
            function(*args, gen=gen)
    except (OSError, sqlite3.Error) as error:
        log(f"Webhook queue unavailable ({type(error).__name__})")


def run():
    host = socket.gethostname()
    state = load_state()              # key -> {"last_sent": epoch, "message": str}
    if "_heartbeat" not in state:     # first heartbeat next Monday, not at install time
        state["_heartbeat"] = {"last_sent": time.time(), "message": "baseline"}
        save_state(state)
    streak, since = {}, {}            # consecutive checks seen; first seen in this run
    mail = {"last_ok": state.get("_mail", {}).get("last_ok"), "last_error": None, "error_since": None}
    log(f"Alerting to {ALERT_TO}: check every {CHECK_INTERVAL}s; thresholds from load_thresholds()")
    while True:
        started = time.time()
        limits = load_thresholds()
        confirmations, repeat_after = limits["alert_confirmations"], limits["alert_repeat_hours"] * 3600
        problems = collect(limits)
        update_webhook(webhook.observe, problems, confirmations, repeat_after, started, heartbeat_due)
        for key in list(streak):
            if key not in problems:
                log(f"cleared: {key}")
                del streak[key]
                since.pop(key, None)
        due = {}
        for key, message in problems.items():
            since.setdefault(key, started)
            streak[key] = streak.get(key, 0) + 1
            last = state.get(key, {}).get("last_sent", 0)
            if streak[key] >= confirmations and started - last >= repeat_after:
                due[key] = message
        outgoing = []
        if due:
            first = next(iter(due.values()))
            subject = f"[{host}] {first}" if len(due) == 1 else f"[{host}] {len(due)} alerts: {first}"
            others = sorted(set(problems) - set(due))
            body = "\n".join(
                [f"{host} monitoring alert, {time.strftime('%Y-%m-%d %H:%M %Z')}", ""]
                + [f"- {message}" for message in due.values()]
                + (["", f"Also active, already reported in the last {limits['alert_repeat_hours']} h:"]
                   + [f"- {problems[key]}" for key in others] if others else [])
                + ["", f"Each alert is emailed at most once per {limits['alert_repeat_hours']} hours.",
                   "Dashboard: local monitor on port 8098; runbook "
                   "/usr/share/doc/linux-system-monitor/README.md."])
            outgoing.append((subject, body, list(due)))
        if heartbeat_due(state, started):
            outgoing.append((f"[{host}] Weekly monitoring check: "
                             f"{'no active problems' if not problems else f'{len(problems)} active problem(s)'}",
                             heartbeat_body(host, problems, limits), ["_heartbeat"]))
        for subject, body, keys in (outgoing if ALERT_TO else []):
            try:
                send(subject, body)
            except Exception as error:
                mail["last_error"] = f"{type(error).__name__}: {error}"
                mail["error_since"] = mail["error_since"] or started
                log(f"send failed, will retry next check: {error}")
            else:
                mail.update(last_ok=started, last_error=None, error_since=None)
                for key in keys:
                    state[key] = {"last_sent": started,
                                  "message": problems.get(key, "weekly heartbeat")}
                    log(f"sent: {key}: {state[key]['message']}")
                state["_mail"] = {"last_ok": started}
                save_state(state)
        publish(problems, streak, state, since, mail, limits)
        # Forget send times older than the repeat window to keep the file small.
        expired = [key for key, value in state.items() if not key.startswith("_")
                   and started - value.get("last_sent", 0) >= repeat_after and key not in problems]
        if expired:
            for key in expired:
                del state[key]
            save_state(state)
        time.sleep(max(1, CHECK_INTERVAL - (time.time() - started)))


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="print current problems, send nothing")
    parser.add_argument("--test", action="store_true", help="send a test email")
    parser.add_argument("--unit-failed", metavar="UNIT", help="email that a monitoring unit failed")
    args = parser.parse_args()
    host = socket.gethostname()
    if args.check:
        for key, message in sorted(collect(load_thresholds()).items()):
            print(f"{key}: {message}")
        return 0
    if args.test:
        send(f"[{host}] monitoring test email", "Test message from linux-system-monitor-alerts.\n")
        print(f"Test email sent to {ALERT_TO}")
        return 0
    if args.unit_failed:
        update_webhook(webhook.one_event, "unit_failed", args.unit_failed, f"Monitoring unit failed: {args.unit_failed}")
        if not ALERT_TO:
            return 0
        send(f"[{host}] Monitoring unit failed: {args.unit_failed}",
             f"{args.unit_failed} failed on {host} at {time.strftime('%Y-%m-%d %H:%M %Z')} "
             "after repeated restarts. Monitoring or alerting may be down.\n\n"
             f"Check: systemctl status {args.unit_failed}; journalctl -u {args.unit_failed}\n"
             "Runbook: /usr/share/doc/linux-system-monitor/README.md\n")
        return 0
    run()


if __name__ == "__main__":
    sys.exit(main())

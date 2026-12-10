#!/usr/bin/env python3
"""Build a reproducible Debian binary package from an explicit file list, without root."""

import hashlib
import os
from pathlib import Path
import tempfile
import shutil
import subprocess

SOURCE = Path(__file__).resolve().parent
VERSION = next(
    l.split()[1]
    for l in (SOURCE / "packaging/control").read_text().splitlines()
    if l.startswith("Version:")
)
OUTPUT = SOURCE / "dist" / f"linux-system-monitor_{VERSION}_all.deb"


def build(root):
    if VERSION.rsplit("-", 1)[0] != (SOURCE / "VERSION").read_text().strip():
        raise ValueError("VERSION and Debian upstream version disagree")

    def install(src, dest, mode=0o644):
        target = root / dest
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE / src, target)
        target.chmod(mode)

    for script in (
        "system-monitor.py",
        "linux_system_monitor_collect.py",
        "linux_system_monitor_nvidia.py",
        "linux-system-monitor-helper.py",
        "linux-system-monitor-alerts.py",
        "linux-system-monitor-web.py",
    ):
        install(
            script,
            "usr/lib/linux-system-monitor/" + script,
            0o755 if script == "system-monitor.py" else 0o644,
        )
    install("tools/cold-transfer.py", "usr/lib/linux-system-monitor/cold-transfer.py")
    install("monitor_dns.py", "usr/lib/linux-system-monitor/monitor_dns.py", 0o755)
    install("VERSION", "usr/lib/linux-system-monitor/VERSION")
    install("LICENSE", "usr/share/doc/linux-system-monitor/copyright")
    for script in (
        "monitor_auth.py",
        "monitor_prometheus.py",
        "monitor_hook_queue.py",
        "monitor_webhook.py",
        "monitor_access.py",
        "monitor_access_common.py",
        "monitor_access_nginx.py",
        "monitor_access_caddy.py",
    ):
        install(
            script,
            "usr/lib/linux-system-monitor/" + script,
            0o755 if script in ("monitor_access.py", "monitor_webhook.py") else 0o644,
        )
    (root / "usr/sbin").mkdir()
    (root / "usr/sbin/linux-system-monitor-setup").symlink_to("../lib/linux-system-monitor/monitor_access.py")
    (root / "usr/sbin/linux-system-monitor-webhook").symlink_to("../lib/linux-system-monitor/monitor_webhook.py")
    install("packaging/web-configure", "usr/lib/linux-system-monitor/web-configure", 0o755)
    (root / "usr/bin").mkdir()
    (root / "usr/bin/linux-system-monitor").symlink_to("../lib/linux-system-monitor/system-monitor.py")
    install("backup/linux-system-monitor-backup.sh", "usr/lib/linux-system-monitor/backup.sh", 0o755)
    for d, suffix in (
        ("", "*.service"),
        ("", "*.timer"),
        ("backup", "*.service"),
        ("backup", "*.timer"),
    ):
        for unit in (SOURCE / d).glob(suffix):
            install(unit, "usr/lib/systemd/system/" + unit.name)
    for asset in (
        "index.html",
        "app.js",
        "app.css",
        "account.html",
        "login.html",
        "account.css",
        "account.js",
        "openapi.json",
    ):
        install("web/" + asset, "usr/share/linux-system-monitor/web/" + asset)
    for name in ("services.list", "backup.conf", "nginx-allow.conf", "drives.json"):
        install("packaging/" + name, "etc/linux-system-monitor-system/" + name)
    install("packaging/defaults", "etc/default/linux-system-monitor")
    install("nginx/linux-system-monitor.location", "usr/share/linux-system-monitor/nginx.location")
    install(
        "system/hp-wmi-sensors.conf", "usr/share/doc/linux-system-monitor/examples/hp-wmi-sensors.conf"
    )
    install("system/linux-system-monitor-hwmon.conf", "usr/lib/modprobe.d/linux-system-monitor-hwmon.conf")
    install("README.md", "usr/share/doc/linux-system-monitor/README.md")
    for doc in ("CHANGELOG.md", "docs/API.md", "docs/INSTALL.md", "docs/UPGRADE.md", "docs/ARCHITECTURE.md", "docs/WEBHOOK.md", "docs/PROMETHEUS.md", "docs/webhook.schema.json"):
        install(doc, "usr/share/doc/linux-system-monitor/" + doc)
    for script in ("control", "templates", "preinst", "postinst", "prerm", "postrm"):
        install(
            "packaging/" + script,
            "DEBIAN/" + script,
            0o644 if script in ("control", "templates") else 0o755,
        )
    # dpkg invokes the new preinst before unpacking the package payload.
    # Include the same transfer implementation used by offline restorations.
    for name in ("preinst", "postrm"):
        script = root / "DEBIAN" / name
        script.write_text(script.read_text().replace(
            "# EMBED_TRANSFER_TOOL", (SOURCE / "tools/cold-transfer.py").read_text().rstrip()
        ))
    conf = sorted("/" + str(p.relative_to(root)) for p in (root / "etc").rglob("*") if p.is_file())
    (root / "DEBIAN/conffiles").write_text("\n".join(conf) + "\n")
    sums = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if rel.parts[0] != "DEBIAN" and p.is_file() and not p.is_symlink():
            sums.append(f"{hashlib.md5(p.read_bytes(), usedforsecurity=False).hexdigest()}  {rel}")
    (root / "DEBIAN/md5sums").write_text("\n".join(sums) + "\n")
    OUTPUT.parent.mkdir(exist_ok=True)
    env = dict(os.environ, SOURCE_DATE_EPOCH=os.environ.get("SOURCE_DATE_EPOCH", "1796774400"))
    for d in (root, *root.rglob("*")):
        if d.is_dir():
            d.chmod(0o755)
    subprocess.run(["dpkg-deb", "--root-owner-group", "--build", root, OUTPUT], check=True, env=env)


if __name__ == "__main__":
    os.umask(0o022)
    with tempfile.TemporaryDirectory() as work:
        build(Path(work))

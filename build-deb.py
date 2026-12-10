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
        "hp_z4_monitor_collect.py",
        "hp_z4_monitor_nvidia.py",
        "hp-z4-monitor-helper.py",
        "hp-z4-monitor-alerts.py",
        "hp-z4-monitor-web.py",
    ):
        install(
            script,
            "usr/lib/hp-z4-monitor/" + script,
            0o755 if script == "system-monitor.py" else 0o644,
        )
    install("monitor_dns.py", "usr/lib/hp-z4-monitor/monitor_dns.py", 0o755)
    install("VERSION", "usr/lib/hp-z4-monitor/VERSION")
    install("LICENSE", "usr/share/doc/hp-z4-monitor/copyright")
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
            "usr/lib/hp-z4-monitor/" + script,
            0o755 if script in ("monitor_access.py", "monitor_webhook.py") else 0o644,
        )
    (root / "usr/sbin").mkdir()
    (root / "usr/sbin/hp-z4-monitor-web-setup").symlink_to("../lib/hp-z4-monitor/monitor_access.py")
    (root / "usr/sbin/linux-system-monitor-webhook").symlink_to("../lib/hp-z4-monitor/monitor_webhook.py")
    install("packaging/web-configure", "usr/lib/hp-z4-monitor/web-configure", 0o755)
    (root / "usr/bin").mkdir()
    (root / "usr/bin/hp-z4-monitor").symlink_to("../lib/hp-z4-monitor/system-monitor.py")
    (root / "usr/bin/linux-system-monitor").symlink_to("hp-z4-monitor")
    (root / "usr/sbin/linux-system-monitor-setup").symlink_to("hp-z4-monitor-web-setup")
    install("backup/hp-z4-monitor-backup.sh", "usr/lib/hp-z4-monitor/backup.sh", 0o755)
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
        install("web/" + asset, "usr/share/hp-z4-monitor/web/" + asset)
    for name in ("services.list", "backup.conf", "nginx-allow.conf", "drives.json"):
        install("packaging/" + name, "etc/hp-z4-monitor-system/" + name)
    install("packaging/defaults", "etc/default/hp-z4-monitor")
    install("nginx/hp-z4-monitor.location", "usr/share/hp-z4-monitor/nginx.location")
    install(
        "system/hp-wmi-sensors.conf", "usr/share/doc/hp-z4-monitor/examples/hp-wmi-sensors.conf"
    )
    install("README.md", "usr/share/doc/hp-z4-monitor/README.md")
    for doc in ("CHANGELOG.md", "docs/API.md", "docs/INSTALL.md", "docs/ARCHITECTURE.md", "docs/WEBHOOK.md", "docs/PROMETHEUS.md", "docs/webhook.schema.json"):
        install(doc, "usr/share/doc/hp-z4-monitor/" + doc)
    for script in ("control", "templates", "postinst", "prerm", "postrm"):
        install(
            "packaging/" + script,
            "DEBIAN/" + script,
            0o644 if script in ("control", "templates") else 0o755,
        )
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
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        root.chmod(0o755)
        debian = root / "DEBIAN"
        debian.mkdir(mode=0o755)
        (debian / "control").write_text(
            (SOURCE / "packaging/transition").read_text().replace("@VERSION@", VERSION)
        )
        # Retain an owned file when dpkg transfers the old runtime to the renamed package.
        note = root / "usr/share/doc/hp-z4-monitor-transition/README"
        note.parent.mkdir(parents=True)
        note.write_text(
            "This transitional package upgrades hp-z4-monitor to linux-system-monitor.\n"
        )
        target = OUTPUT.with_name(f"hp-z4-monitor_{VERSION}_all.deb")
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "--build", root, target],
            check=True,
            env={
                **os.environ,
                "SOURCE_DATE_EPOCH": os.environ.get("SOURCE_DATE_EPOCH", "1796774400"),
            },
        )

#!/usr/bin/python3 -I
"""Export a stopped 2.x installation and import it before the first 3.x service start."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import sqlite3
import stat
import subprocess
import tempfile

NAME = "linux-system-monitor"
INCOMING = Path("/var/lib/linux-system-monitor-import")
UNITS = ("helper.service", "web.service", "alerts.service", "webhook.service",
         "access.service", "access.timer", "backup.service", "backup.timer")
# Portable filename, absolute source/destination template, owner, mode.
FILES = (
    ("history.sqlite3", "/var/lib/{}-web/history.sqlite3", NAME, 0o600),
    ("account.sqlite3", "/var/lib/{}-web/account.sqlite3", NAME, 0o600),
    ("queue.sqlite3", "/var/lib/{}-webhook/queue.sqlite3", NAME + "-hook", 0o660),
    ("alerts.json", "/var/lib/{}-alerts/alerts.json", NAME, 0o600),
    ("smart-baseline.json", "/var/lib/{}/smart-baseline.json", "root", 0o600),
    ("thresholds.json", "/etc/{}/thresholds.json", NAME, 0o644),
    ("write.secret", "/etc/{}-web/write.secret", "root", 0o600),
    ("defaults", "/etc/default/{}", "root", 0o644),
    ("backup.conf", "/etc/{}-system/backup.conf", "root", 0o644),
    ("services.list", "/etc/{}-system/services.list", "root", 0o644),
    ("drives.json", "/etc/{}-system/drives.json", "root", 0o644),
    ("nginx-allow.conf", "/etc/{}-system/nginx-allow.conf", "root", 0o644),
    *[(n, "/etc/linux-system-monitor/" + n, "root", mode) for n, mode in
      (("webhook.json", 0o600), ("webhook.applied", 0o600), ("webhook.enabled", 0o644))],
)
CONFFILES = {"defaults", "backup.conf", "services.list", "drives.json", "nginx-allow.conf"}


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def stopped(prefix):
    output = subprocess.check_output([
        "systemctl", "list-units", "--no-legend", "--plain", "--state=active,activating,deactivating,reloading",
        prefix + "-*.service", prefix + "-*.timer",
    ], text=True)
    if output.strip():
        raise ValueError("Stop the monitor services and timers first:\n" + output)


def snapshot_db(source, dest):
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(dest)) as db:
            src.backup(db)
            db.execute("PRAGMA journal_mode=DELETE")
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError(f"SQLite integrity check failed for {source}")


def map_units(file, old):
    names = {old + "-" + s: NAME + "-" + s for s in UNITS}
    if file.name == "services.list":
        lines = []
        for line in file.read_text().splitlines(keepends=True):
            unit = line.partition("#")[0].strip()
            lines.append(line.replace(unit, names[unit], 1) if unit in names else line)
        file.write_text("".join(lines))
    keys = {"service:" + a: "service:" + b for a, b in names.items()}
    if file.name == "alerts.json":
        state = json.loads(file.read_text())
        for a, b in keys.items():
            if a in state:
                if b in state:
                    raise ValueError(f"Conflicting incident identifiers in {file.name}")
                state[b] = state.pop(a)
        file.write_text(json.dumps(state) + "\n")
    if file.name == "queue.sqlite3":
        with closing(sqlite3.connect(file)) as db, db:
            for a, b in keys.items():
                db.execute("UPDATE incidents SET key=? WHERE key=?", (b, a))


def export(folder):
    version = subprocess.check_output(["dpkg-query", "-W", "-f=${Version}", NAME], text=True)
    if not version.startswith("2."):
        raise ValueError("Export requires an installed 2.x package.")
    runtime = Path("/usr/bin/linux-system-monitor").resolve(strict=True)
    if runtime.parent.parent != Path("/usr/lib") or runtime.name != "system-monitor.py":
        raise ValueError("Unexpected packaged CLI location.")
    owner = subprocess.check_output(["dpkg-query", "-S", str(runtime)], text=True)
    if owner.strip() != f"{NAME}: {runtime}":
        raise ValueError("The installed package does not own its CLI implementation.")
    prefix = runtime.parent.name
    stopped(prefix)
    folder.mkdir(mode=0o700)  # Refuse an existing or partial export.
    hashes = {}
    for name, template, _, _ in FILES:
        source = Path(template.format(prefix))
        dest = folder / name
        if source.is_symlink():
            raise ValueError(f"Review symlink before transfer: {source}")
        if not source.exists():
            continue
        if not source.is_file():
            raise ValueError(f"Expected regular file: {source}")
        if name.endswith(".sqlite3"):
            snapshot_db(source, dest)
        else:
            shutil.copyfile(source, dest)
        map_units(dest, prefix)
        hashes[name] = digest(dest)
    # This file is for the operator. Recreate and validate the route with the 3.x wizard.
    desired = Path(f"/var/lib/{prefix}-access/desired.json")
    if desired.is_file():
        shutil.copyfile(desired, folder / "https-plan.json")
    (folder / "manifest.json").write_text(json.dumps({"format": 1, "files": hashes}) + "\n")


def import_state():
    folder = INCOMING
    if not folder.exists():
        return
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise ValueError("Import directory must be root-owned with mode 0700.")
    done = folder.with_name(folder.name + ".applied")
    if done.exists():
        raise ValueError(f"A previous import exists at {done}. Review it first.")
    stopped(NAME)
    for child in folder.iterdir():
        info = child.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Import files must be regular files under root control.")
    manifest = json.loads((folder / "manifest.json").read_text())
    hashes = manifest["files"]
    allowed = {row[0] for row in FILES}
    if manifest["format"] != 1 or not isinstance(hashes, dict) or set(hashes) - allowed:
        raise ValueError("Unsupported import manifest.")
    if {p.name for p in folder.iterdir()} - {"manifest.json", "https-plan.json"} != set(hashes):
        raise ValueError("Import files disagree with manifest.")
    pending = []
    for name, template, user, mode in FILES:
        if name not in hashes:
            continue
        src = folder / name
        dst = Path(template.format(NAME if name != "thresholds.json" else NAME + "-thresholds"))
        if digest(src) != hashes[name]:
            raise ValueError(f"Import checksum failed for {name}.")
        if dst.is_symlink() or dst.parent.resolve() != dst.parent:
            raise ValueError(f"Refusing target symlink: {dst}")
        if dst.exists() and name not in CONFFILES and digest(dst) != hashes[name]:
            raise ValueError(f"Existing data conflicts with import: {dst}")
        if name.endswith(".sqlite3") and any(Path(str(dst) + s).exists() for s in ("-wal", "-shm", "-journal")):
            raise ValueError(f"Review existing SQLite state for {dst}")
        pending.append((src, dst, user, mode))
    for src, dst, user, mode in pending:
        identity = pwd.getpwnam(user)
        if not dst.parent.exists():
            dst.parent.mkdir(mode=0o700)
            os.chown(dst.parent, identity.pw_uid, identity.pw_gid)
        fd, temporary = tempfile.mkstemp(dir=dst.parent)
        try:
            with os.fdopen(fd, "wb") as out, src.open("rb") as source:
                shutil.copyfileobj(source, out)
                out.flush()
                os.fchown(out.fileno(), identity.pw_uid, identity.pw_gid)
                os.fchmod(out.fileno(), mode)
                os.fsync(out.fileno())
            os.replace(temporary, dst)
        finally:
            Path(temporary).unlink(missing_ok=True)
    folder.rename(done)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("export").add_argument("directory", type=Path)
    subs.add_parser("import")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Run as root.")
    os.umask(0o077)
    if args.action == "export":
        export(args.directory)
    else:
        import_state()


if __name__ == "__main__":
    main()

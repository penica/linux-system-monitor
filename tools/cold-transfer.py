#!/usr/bin/python3 -I
"""Export a stopped 2.x installation and import it before the first 3.x service start."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile

NAME = "linux-system-monitor"
INCOMING = Path("/var/lib/linux-system-monitor-import")
JOURNAL = Path("/var/lib/linux-system-monitor-upgrade.json")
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


def installed_prefix():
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
    if prefix == NAME or not re.fullmatch(r"[a-z0-9][a-z0-9-]+", prefix):
        raise ValueError("Unexpected 2.x package directory.")
    return prefix


def export(folder, *, units=None):
    prefix = installed_prefix()
    if Path("/run/systemd/system").is_dir():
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
    if units is not None:
        access = {}
        for file in ("applied.json", "desired.json", "status.json"):
            path = Path(f"/var/lib/{prefix}-access") / file
            if path.exists():
                access[file] = json.loads(path.read_text())
        endpoint = Path(f"/etc/{prefix}-system/web-endpoint.json")
        if endpoint.is_file():
            access["endpoint"] = json.loads(endpoint.read_text())
        elif access.get("applied.json") or access.get("desired.json"):
            plan = access.get("desired.json") or access["applied.json"]["plan"]
            access["endpoint"] = {"host": plan["host"], "path": plan["path"]}
        meta = folder / "apt-upgrade.json"
        meta.write_text(json.dumps({"prefix": prefix, "units": units, "access": access}) + "\n")
        hashes[meta.name] = digest(meta)
    # Also retain the route plan for a manual restore to a replacement server.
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
    if Path("/run/systemd/system").is_dir():
        stopped(NAME)
    for child in folder.iterdir():
        info = child.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Import files must be regular files under root control.")
    manifest = json.loads((folder / "manifest.json").read_text())
    hashes = manifest["files"]
    allowed = {row[0] for row in FILES} | {"apt-upgrade.json"}
    if manifest["format"] != 1 or not isinstance(hashes, dict) or set(hashes) - allowed:
        raise ValueError("Unsupported import manifest.")
    if {p.name for p in folder.iterdir()} - {"manifest.json", "https-plan.json"} != set(hashes):
        raise ValueError("Import files disagree with manifest.")
    meta = folder / "apt-upgrade.json"
    if meta.exists() and digest(meta) != hashes[meta.name]:
        raise ValueError("APT handover checksum failed.")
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
    if meta.exists():
        restore_access(json.loads(meta.read_text()))
    folder.rename(done)


# The pre-install script embeds this module, since dpkg runs it before unpack.
def unit_states(prefix):
    states = {}
    if not Path("/run/systemd/system").is_dir():
        raise ValueError("Boot the installed system before upgrading 2.x, or use the offline transfer guide.")
    for suffix in UNITS:
        unit = prefix + "-" + suffix
        properties = subprocess.check_output(
            ["systemctl", "show", unit, "-p", "LoadState,UnitFileState,ActiveState,DropInPaths,FragmentPath"],
            text=True,
        )
        props = dict(line.split("=", 1) for line in properties.splitlines())
        if props["LoadState"] == "not-found":
            continue
        enabled = props["UnitFileState"]
        if enabled not in ("enabled", "disabled", "static", "masked"):
            raise ValueError(f"Review custom unit state {enabled} for {unit} before upgrading.")
        path = Path(props["FragmentPath"])
        # Released systemd versions can install a global service.d hardening policy.
        if enabled != "masked" and path.resolve().parent != Path("/usr/lib/systemd/system"):
            raise ValueError(f"Review replaced unit {unit} before upgrading. See docs/UPGRADE.md.")
        state = {"enabled": enabled, "active": props["ActiveState"] in ("active", "activating", "reloading")}
        # Host-wide service.d policies apply to the renamed units automatically.
        # Read per-unit files directly so masked units retain their local overrides.
        directory = Path("/etc/systemd/system") / (unit + ".d")
        for dropin in props["DropInPaths"].split():
            if prefix in dropin and Path(dropin).parent != directory:
                raise ValueError(f"Review custom unit drop-in {dropin} before upgrading.")
        for file in sorted(directory.glob("*.conf")):
            info = file.lstat()
            if (file.resolve() != file or not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or info.st_mode & 0o022):
                raise ValueError(f"Review nonstandard unit override {file} before upgrading.")
            content = file.read_text()
            if prefix in content:
                raise ValueError(f"Update legacy paths in {file} before upgrading. See docs/UPGRADE.md.")
            target = directory.with_name(f"{NAME}-{suffix}.d") / file.name
            if target.is_symlink() or target.exists() or target.parent.resolve() != target.parent:
                raise ValueError(f"Review existing unit override target {target} before upgrading.")
            state.setdefault("overrides", {})[file.name] = {"content": content, "mode": stat.S_IMODE(info.st_mode)}
        states[suffix] = state
    return states


def restore_units(prefix, states):
    active = []
    for suffix, state in states.items():
        unit = prefix + "-" + suffix
        enabled = state["enabled"]
        if prefix == NAME:
            for name, override in state.get("overrides", {}).items():
                if Path(name).name != name or not name.endswith(".conf") or suffix not in UNITS:
                    raise ValueError("Invalid unit drop-in in migration snapshot.")
                target = Path("/etc/systemd/system") / (unit + ".d") / name
                private_file(target, override["content"], override["mode"])
        if enabled in ("enabled", "disabled", "masked"):
            verb = {"enabled": "enable", "disabled": "disable", "masked": "mask"}[enabled]
            subprocess.run(["systemctl", "--no-reload", verb, unit], check=True)
        if state["active"] and enabled != "masked" and suffix not in ("backup.service", "access.service"):
            active.append(unit)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    if active:
        subprocess.run(["systemctl", "start", *active], check=True)


def check_free_space(prefix):
    # The source copy stays in place. Account for the private snapshot and the
    # installed copies, including SQLite WAL contents and separate /etc mounts.
    volumes = {}
    for filename, template, _, _ in FILES:
        path = Path(template.format(prefix))
        if path.is_file():
            size = path.stat().st_size
            wal = Path(str(path) + "-wal")
            if filename.endswith(".sqlite3") and wal.is_file():
                size += wal.stat().st_size
            for directory in (INCOMING.parent, Path(template.format(NAME)).parent):
                while not directory.is_dir():
                    directory = directory.parent
                dev = directory.stat().st_dev
                volumes[dev] = (directory, volumes.get(dev, (None, 0))[1] + size)
    for directory, total in volumes.values():
        required = total + 8 * 1024 * 1024
        if shutil.disk_usage(directory).free < required:
            raise ValueError(f"Free at least {required // 1048576 + 1} MiB on the filesystem containing {directory} before upgrading.")


def prepare_upgrade():
    prefix = installed_prefix()
    # Refuse to merge with an independent 3.x installation or a manual import.
    for path in (INCOMING.with_name(INCOMING.name + ".applied"),
                 Path(f"/etc/{NAME}-system/web-endpoint.json"), Path(f"/var/lib/{NAME}-access"),
                 Path(f"/etc/{NAME}-web/write.secret"), Path(f"/etc/{NAME}-thresholds/thresholds.json"),
                 *(Path(template.format(NAME)) for name, template, _, _ in FILES if name.endswith(".sqlite3"))):
        if path.exists() or path.is_symlink():
            raise ValueError(f"Existing migration or 3.x state at {path}. See docs/UPGRADE.md.")
    check_free_space(prefix)
    if JOURNAL.exists():
        saved = json.loads(JOURNAL.read_text())
        if saved["prefix"] != prefix:
            raise ValueError(f"Unrelated upgrade journal at {JOURNAL}")
        states = saved["units"]
        if INCOMING.exists() and not (INCOMING / "apt-upgrade.json").exists():
            raise ValueError(f"Manual import at {INCOMING}. Review it before retrying.")
    else:
        if INCOMING.exists() or INCOMING.is_symlink():
            raise ValueError(f"An import already exists at {INCOMING}. See docs/UPGRADE.md.")
        states = unit_states(prefix)
        private_file(JOURNAL, json.dumps({"prefix": prefix, "units": states}), 0o600)
    with tempfile.TemporaryDirectory(dir=INCOMING.parent, prefix=".monitor-upgrade-") as work:
        staging = Path(work) / "snapshot"
        try:
            # Stop timers before writers, so an already-due timer cannot restart a writer.
            for kind in (".timer", ".service"):
                units = [prefix + "-" + suffix for suffix in states if suffix.endswith(kind)]
                if units:
                    subprocess.run(["systemctl", "stop", *units], check=True)
            export(staging, units=states)
            for suffix, state in states.items():
                if state["enabled"] == "enabled":
                    subprocess.run(["systemctl", "--no-reload", "disable", prefix + "-" + suffix], check=True)
            if INCOMING.exists():
                INCOMING.rename(Path(work) / "previous")
            staging.rename(INCOMING)
        except BaseException:
            abort_upgrade()
            raise


def abort_upgrade():
    # dpkg calls the new postrm if unpack fails and the old package is reinstated.
    if not JOURNAL.exists():
        return
    state = json.loads(JOURNAL.read_text())
    if installed_prefix() != state["prefix"]:
        raise ValueError("Restore the original monitor package before restarting its units.")
    restore_units(state["prefix"], state["units"])
    if (INCOMING / "apt-upgrade.json").is_file():
        with tempfile.TemporaryDirectory(dir=INCOMING.parent, prefix=".aborted-monitor-") as work:
            INCOMING.rename(Path(work) / "snapshot")
    JOURNAL.unlink()


def private_file(path, content, mode):
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise ValueError(f"Refusing target symlink: {path}")
    if path.exists():
        if path.read_text() == content:
            return
        raise ValueError(f"Review existing configuration at {path}.")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def restore_access(state):
    access = state["access"]
    prefix = state["prefix"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]+", prefix):
        raise ValueError("Invalid resource prefix in migration snapshot.")
    # Keep externally managed proxy identifiers, mounted TLS paths and Certbot
    # lineage/hook references stable. All new daemon identities use NAME.
    if access or Path(f"/etc/{prefix}-acme").exists():
        private_file(Path(f"/etc/{NAME}-system/proxy-namespace"), prefix + "\n", 0o644)
    for name in ("applied.json", "desired.json", "status.json"):
        if name in access:
            private_file(Path(f"/var/lib/{NAME}-access") / name, json.dumps(access[name]) + "\n", 0o600)
    if "endpoint" in access:
        private_file(Path(f"/etc/{NAME}-system/web-endpoint.json"), json.dumps(access["endpoint"]) + "\n", 0o644)


def finish_upgrade():
    done = INCOMING.with_name(INCOMING.name + ".applied")
    meta = done / "apt-upgrade.json"
    if not meta.exists():
        return
    state = json.loads(meta.read_text())
    restore_units(NAME, state["units"])
    JOURNAL.unlink(missing_ok=True)
    (done / "units-restored").touch(mode=0o600)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("export").add_argument("directory", type=Path)
    subs.add_parser("import")
    for action in ("prepare-upgrade", "abort-upgrade", "finish-upgrade"):
        subs.add_parser(action)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Run as root.")
    os.umask(0o077)
    if args.action == "export":
        export(args.directory)
    else:
        {"import": import_state, "prepare-upgrade": prepare_upgrade, "abort-upgrade": abort_upgrade,
         "finish-upgrade": finish_upgrade}[args.action]()


if __name__ == "__main__":
    main()

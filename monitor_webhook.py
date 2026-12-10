#!/usr/bin/python3 -I
"""Send queued alerts and administer one optional webhook destination."""

import argparse
from datetime import timezone
from email.utils import parsedate_to_datetime
import fcntl
import http.client
import ipaddress
import json

import os
from pathlib import Path
import pwd
import random
import signal

import ssl
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import monitor_hook_queue as queue

UNIT = "linux-system-monitor-webhook.service"
IDENTITY = "linux-system-monitor-hook"
APPLIED = queue.CONFIG.with_name("webhook.applied")
MAX_DELAY = 1800


class ConfigError(ValueError):
    pass


def read_config(path, root_owned=False):
    """Validate before activation. Diagnostics deliberately contain no input values."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_size > 8192:
                raise ConfigError("Expected a regular configuration file of at most 8 KiB.")
            if root_owned and (meta.st_uid != 0 or stat.S_IMODE(meta.st_mode) != 0o600):
                raise ConfigError("The configuration must be owned by root with mode 0600.")
            data = json.loads(stream.read(8193))
        if not isinstance(data, dict) or set(data) - {"url", "authorization"}:
            raise ConfigError("Expected an object with url and optional authorization.")
        url = data["url"]
        auth = data.get("authorization", "")
        if (
            not isinstance(url, str)
            or not url.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)
        ):
            raise ConfigError("Use an ASCII URL with percent-encoded special characters.")
        target = urlsplit(url)
        if (
            not target.hostname
            or target.username is not None
            or target.password is not None
            or "#" in url
            or "\\" in url
        ):
            raise ConfigError("Use an absolute URL without userinfo or a fragment.")
        if target.port == 0:
            raise ConfigError("Invalid destination port.")
        if target.scheme != "https":
            try:
                local = ipaddress.ip_address(target.hostname).is_loopback
            except ValueError:
                local = False
            if target.scheme != "http" or not local:
                raise ConfigError("HTTPS is required except for a literal loopback IP.")
        if (
            not isinstance(auth, str)
            or (auth and not auth.isascii())
            or any(ord(c) < 32 or ord(c) == 127 for c in auth)
        ):
            raise ConfigError("Authorization must be a single printable ASCII header value.")
        return target, auth
    except ConfigError:
        raise
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        raise ConfigError("Cannot read a valid webhook configuration.") from None


def retry_after(value, now):
    if not value:
        return 0
    try:
        if value.isascii() and value.isdigit():
            return min(MAX_DELAY, int(value))
        t = parsedate_to_datetime(value)
        return min(
            MAX_DELAY, max(0, (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp() - now)
        )
    except (ValueError, TypeError, OverflowError):
        return 0


def expired_attempt(*_):
    raise TimeoutError()


def deliver(config, row):
    """One direct HTTP exchange. The sender runs in a single main thread on Linux."""
    target, auth = config
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Linux-System-Monitor/" + queue.VERSION,
        "Idempotency-Key": row["id"],
    }
    if auth:
        headers["Authorization"] = auth
    path = (target.path or "/") + ("?" + target.query if target.query else "")
    connection_type = (
        http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    )
    conn = connection_type(target.hostname, target.port, timeout=10)
    handler = signal.signal(signal.SIGALRM, expired_attempt)
    signal.setitimer(signal.ITIMER_REAL, 10)
    attempts = row["attempts"]
    delay = min(MAX_DELAY, 60 * 2 ** min(attempts, 5) * random.uniform(1, 1.15))
    try:
        conn.request("POST", path, body=row["payload"].encode(), headers=headers)
        response = conn.getresponse()
        code = response.status
        if 200 <= code < 300:
            return None, None
        error = f"HTTP {code}"
        if code in (401, 403, 404, 410):
            return error, MAX_DELAY
        if code in (408, 429) or 500 <= code < 600:
            return error, max(delay, retry_after(response.getheader("Retry-After"), time.time()))
        if code in (400, 413, 415, 422) and attempts < 2:
            return error, delay
        return error, None
    except ssl.SSLError:
        return "TLS verification or handshake failed", delay
    except TimeoutError:
        return "Delivery timed out", delay
    except (OSError, http.client.HTTPException, ValueError):
        return "Connection failed", delay
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, handler)
        conn.close()


def atomic(path, value, mode):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(value)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def serve():
    config = read_config(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "destination")
    gen = queue.generation()
    loaded = time.time()

    def publish():
        with queue.transaction() as db:
            status = dict(queue.snapshot(db, time.time()), loaded_at=loaded)
        atomic(queue.STATUS, json.dumps(status), 0o644)

    publish()
    while gen and queue.generation() == gen:
        with queue.transaction() as db:
            if not queue.matches(db, gen):
                return
            event = queue.head(db, time.time())
        if event is not None:
            error, delay = deliver(config, event)
            with queue.transaction() as db:
                if queue.matches(db, gen):
                    queue.finish(db, event, time.time(), error, delay)
        publish()
        time.sleep(1)


def as_sender(*arguments):
    return subprocess.run(
        [
            "/usr/sbin/runuser",
            "-u",
            IDENTITY,
            "--",
            "/usr/bin/python3",
            "-I",
            str(Path(__file__).resolve()),
            *arguments,
        ],
        check=False,
    ).returncode


def internal(command, generation):
    if os.geteuid() != pwd.getpwnam(IDENTITY).pw_uid:
        raise ConfigError("Queue operations require the webhook service identity.")
    os.umask(0o007)
    if command == "_prepare":
        queue.initialize(queue.DATABASE, generation, time.time())
        # SQLite initially creates the main DB with a maximum mode of 0644.
        queue.DATABASE.chmod(0o660)
        return 0
    ident = queue.one_event("test", "_test", "Webhook delivery test", generation)
    if not ident:
        print("Webhook inactive.")
        return 2
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with queue.transaction() as db:
            row = db.execute("SELECT result FROM tests WHERE id=?", (ident,)).fetchone()
            if row and row[0]:
                print(row[0])
                return 0 if row[0] == "delivered" else 1
        time.sleep(0.25)
    print("No confirmation within 15 seconds.")
    return 1


def admin(command):
    if os.geteuid() != 0:
        raise ConfigError("Run this command as root.")
    if command == "status":
        report = queue.public_status()
        source = APPLIED if report["enabled"] else queue.CONFIG
        if source.is_file():
            report["destination_host"] = read_config(source, root_owned=True)[0].hostname
        print(json.dumps(report, indent=2))
        return 0
    if command == "test":
        gen = queue.generation()
        if not gen:
            print("Webhook is disabled or not configured.")
            return 2
        return as_sender("_test", gen)
    with (queue.CONFIG.parent / ".webhook.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        gen = queue.generation()
        if command == "disable":
            queue.ENABLED.unlink(missing_ok=True)
            subprocess.run(["systemctl", "disable", "--now", UNIT], check=True)
            APPLIED.unlink(missing_ok=True)
            if gen and as_sender("_prepare", ""):
                raise ConfigError("Could not clear the webhook queue.")
            print("Webhook disabled.")
            return 0
        target, authorization = read_config(queue.CONFIG, root_owned=True)
        previous = read_config(APPLIED, root_owned=True)[0] if APPLIED.exists() else None
        if not gen or target != previous:
            queue.ENABLED.unlink(missing_ok=True)
            gen = str(uuid.uuid4())
        # Stop any in-flight use of the old credential before releasing retry backoff.
        subprocess.run(["systemctl", "stop", UNIT], check=True)
        if as_sender("_prepare", gen):
            raise ConfigError("Could not prepare webhook storage.")
        atomic(APPLIED, json.dumps({"url": target.geturl(), "authorization": authorization}), 0o600)
        atomic(queue.ENABLED, gen, 0o644)
        subprocess.run(["systemctl", "enable", UNIT], check=True)
        started = time.time()
        subprocess.run(["systemctl", "restart", UNIT], check=True)
        for _ in range(40):
            if (queue.public_status()["loaded_at"] or 0) >= started:
                break
            time.sleep(0.25)
        else:
            raise ConfigError(
                "The sender did not confirm configuration loading. Check service status."
            )
        print("Webhook enabled.")
        return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("enable", "disable", "status", "test", "serve", "_prepare", "_test")
    )
    parser.add_argument("generation", nargs="?")
    args = parser.parse_args()
    try:
        if args.command in ("_prepare", "_test"):
            return internal(args.command, args.generation or "")
        if args.command == "serve":
            serve()
            return 0
        return admin(args.command)
    except (ConfigError, OSError, subprocess.SubprocessError) as error:
        print(
            (
                str(error)
                if isinstance(error, ConfigError)
                else "Webhook operation failed. Check service status."
            ),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())

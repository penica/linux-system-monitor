"""Transactional alert occurrences, outgoing events and sanitized webhook status."""

from contextlib import contextmanager, closing
import json
import os
import stat
from pathlib import Path
import socket
import sqlite3
import time
import uuid

DATABASE = Path("/var/lib/linux-system-monitor-webhook/queue.sqlite3")
CONFIG = Path("/etc/linux-system-monitor/webhook.json")
ENABLED = CONFIG.with_name("webhook.enabled")
STATUS = Path("/run/linux-system-monitor-webhook/status.json")
VERSION = (Path(__file__).resolve().parent / "VERSION").read_text().strip()
LIMIT = 200
MAX_AGE = 86400
EMPTY = {
    "loaded_at": None,
    "last_success": None,
    "last_failure": None,
    "last_error": None,
    "failing_since": None,
    "pending": 0,
    "dropped": 0,
}


def generation():
    try:
        return ENABLED.read_text().strip()
    except FileNotFoundError:
        return ""


def public_status():
    gen = generation()
    result = dict(EMPTY, enabled=bool(gen), configured=CONFIG.is_file(), sender_active=False)
    if gen:
        try:
            fd = os.open(STATUS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
                    return result
                row = json.loads(stream.read(8193))
            if row["generation"] == gen:
                result.update({k: row[k] for k in EMPTY})
                result["sender_active"] = time.time() - row["updated"] < 35
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return result


@contextmanager
def transaction(path=DATABASE):
    # BEGIN IMMEDIATE serializes the read/modify/write sequence for producers and sender.
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def initialize(path, gen, now):
    with transaction(path) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1),
            generation TEXT, heartbeat REAL, last_success REAL, last_failure REAL,
            last_error TEXT, failing_since REAL, retry_at REAL NOT NULL DEFAULT 0, dropped INTEGER NOT NULL DEFAULT 0)"""
        )
        db.execute("""CREATE TABLE IF NOT EXISTS incidents (key TEXT PRIMARY KEY, message TEXT,
            occurrence TEXT, since REAL, hits INTEGER, misses INTEGER, queued REAL)""")
        db.execute(
            """CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT UNIQUE, kind TEXT, created REAL, next_try REAL, attempts INTEGER, payload TEXT)"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS tests (id TEXT PRIMARY KEY, created REAL, result TEXT)"""
        )
        row = db.execute("SELECT generation FROM state").fetchone()
        if row and row[0] == gen:
            db.execute("UPDATE state SET retry_at=0")
            db.execute("UPDATE events SET next_try=? WHERE next_try>?", (now, now))
            return
        for table in ("events", "incidents", "tests", "state"):
            db.execute("DELETE FROM " + table)
        db.execute("INSERT INTO state(id,generation,heartbeat) VALUES(1,?,?)", (gen, now))


def matches(db, gen):
    row = db.execute("SELECT generation FROM state WHERE id=1").fetchone()
    return bool(gen and row and row[0] == gen)


def discard(db, event_id, reason):
    db.execute("DELETE FROM events WHERE id=?", (event_id,))
    db.execute("UPDATE state SET dropped=dropped+1 WHERE id=1")
    db.execute("UPDATE tests SET result=? WHERE id=?", (reason, event_id))


def enqueue(db, kind, key, message, now, since=None, occurrence=None, reminder=False):
    count = db.execute("SELECT count(*) FROM events").fetchone()[0]
    if count >= LIMIT:
        discard(
            db, db.execute("SELECT id FROM events ORDER BY seq LIMIT 1").fetchone()[0], "queue full"
        )
    ident = str(uuid.uuid4())
    host = socket.gethostname()
    event = {
        "schema_version": 1,
        "event_id": ident,
        "occurrence_id": occurrence or ident,
        "type": kind,
        "key": key,
        "message": message,
        "host": host,
        "since": now if since is None else since,
        "time": now,
        "reminder": reminder,
        "monitor_version": VERSION,
        "text": " ".join(f"[{host}] {kind}: {message}".splitlines()),
    }
    db.execute(
        "INSERT INTO events(id,kind,created,next_try,attempts,payload) VALUES(?,?,?,?,0,?)",
        (ident, kind, now, now, json.dumps(event)),
    )
    if kind == "test":
        db.execute("INSERT INTO tests VALUES(?,?,NULL)", (ident, now))
        db.execute(
            "DELETE FROM tests WHERE id IN (SELECT id FROM tests ORDER BY created DESC,rowid DESC LIMIT -1 OFFSET ?)",
            (LIMIT,),
        )
    return ident


def one_event(kind, key, message, gen, path=DATABASE):
    with transaction(path) as db:
        if matches(db, gen):
            return enqueue(db, kind, key, message, time.time())


def observe(problems, confirmations, repeat, now, heartbeat_due, gen, path=DATABASE):
    with transaction(path) as db:
        if not matches(db, gen):
            return
        incidents = {row["key"]: row for row in db.execute("SELECT * FROM incidents")}
        for key, message in problems.items():
            previous = incidents.get(key)
            hits = previous["hits"] + 1 if previous else 1
            occurrence = previous["occurrence"] if previous else str(uuid.uuid4())
            since = previous["since"] if previous else now
            queued = previous["queued"] if previous else None
            if hits >= confirmations and (queued is None or now - queued >= repeat):
                enqueue(
                    db, "alert", key, message, now, since, occurrence, reminder=queued is not None
                )
                queued = now
            db.execute(
                "INSERT OR REPLACE INTO incidents VALUES(?,?,?,?,?,0,?)",
                (key, message, occurrence, since, min(hits, confirmations), queued),
            )
        for key in incidents.keys() - problems.keys():
            row = incidents[key]
            misses = row["misses"] + 1
            if row["queued"] is not None and misses < confirmations:
                db.execute("UPDATE incidents SET misses=?,hits=0 WHERE key=?", (misses, key))
            else:
                if row["queued"] is not None:
                    enqueue(
                        db, "resolved", key, row["message"], now, row["since"], row["occurrence"]
                    )
                db.execute("DELETE FROM incidents WHERE key=?", (key,))
        last = db.execute("SELECT heartbeat FROM state WHERE id=1").fetchone()[0]
        if heartbeat_due({"_heartbeat": {"last_sent": last}}, now):
            enqueue(
                db,
                "heartbeat",
                "_heartbeat",
                f"Weekly monitoring check: {len(problems)} active problem(s)",
                now,
            )
            db.execute("UPDATE state SET heartbeat=? WHERE id=1", (now,))


def head(db, now):
    for (ident,) in db.execute(
        "SELECT id FROM events WHERE created<=? OR (kind='test' AND created<=?) OR (kind='heartbeat' AND created<=?)",
        (now - MAX_AGE, now - 15, now - 3600),
    ).fetchall():
        discard(db, ident, "expired")
    db.execute("DELETE FROM tests WHERE created<?", (now - MAX_AGE,))
    row = db.execute("SELECT * FROM events ORDER BY (kind='test') DESC, seq LIMIT 1").fetchone()
    if (
        row
        and row["kind"] != "test"
        and db.execute("SELECT retry_at FROM state").fetchone()[0] > now
    ):
        return None
    return row if row and row["next_try"] <= now else None


def finish(db, row, now, error, delay):
    if not db.execute("SELECT 1 FROM events WHERE id=?", (row["id"],)).fetchone():
        return
    if error is None:
        db.execute(
            "UPDATE state SET last_success=?,last_error=NULL,failing_since=NULL,retry_at=0", (now,)
        )
        db.execute("UPDATE tests SET result='delivered' WHERE id=?", (row["id"],))
        db.execute("DELETE FROM events WHERE id=?", (row["id"],))
        if row["kind"] == "test":
            db.execute("UPDATE events SET next_try=? WHERE next_try>?", (now, now))
    else:
        db.execute(
            "UPDATE state SET last_failure=?,last_error=?,failing_since=coalesce(failing_since,?)",
            (now, error, now),
        )
        if delay is None or row["kind"] == "test":
            discard(db, row["id"], error)
        else:
            db.execute("UPDATE state SET retry_at=?", (now + delay,))
            db.execute(
                "UPDATE events SET next_try=?,attempts=attempts+1 WHERE id=?",
                (now + delay, row["id"]),
            )
            db.execute("UPDATE tests SET result=? WHERE id=?", ("retrying: " + error, row["id"]))


def snapshot(db, now):
    state = db.execute(
        "SELECT generation,last_success,last_failure,last_error,failing_since,dropped FROM state WHERE id=1"
    ).fetchone()
    return dict(state, pending=db.execute("SELECT count(*) FROM events").fetchone()[0], updated=now)

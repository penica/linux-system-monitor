"""Webhook contracts with a disposable database, synthetic clocks and loopback HTTP."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from test_monitor import alerts
import monitor_hook_queue as q
import monitor_webhook as hook


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, dict(self.headers), body))
        self.send_response(self.server.code)
        self.send_header("Location", "/should-not-follow")
        self.send_header("Retry-After", "90")
        self.end_headers()


@contextmanager
def receiver():
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        server.calls = []
        server.code = 200
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "queue.sqlite3"
        self.now = 1000000
        self.gen = "fixture"
        q.initialize(self.path, self.gen, self.now)

    def poll(self, problems, now):
        q.observe(problems, 2, 3600, now, lambda *_: False, self.gen, self.path)

    def events(self):
        with q.transaction(self.path) as db:
            return [
                json.loads(row[0]) for row in db.execute("SELECT payload FROM events ORDER BY seq")
            ]

    def test_confirm_remind_resolve_across_restart(self):
        problem = {"heat": "warm"}
        self.poll(problem, self.now)
        self.poll({}, self.now + 1)
        self.assertEqual(self.events(), [])
        self.poll(problem, self.now + 60)
        self.poll(problem, self.now + 120)
        q.initialize(self.path, self.gen, self.now + 121)
        for i in range(1, 60):
            self.poll(problem, self.now + 120 + i * 60)
        self.assertEqual(len(self.events()), 1)
        self.poll(problem, self.now + 3720)
        self.poll({}, self.now + 3780)
        self.poll(problem, self.now + 3840)
        self.poll({}, self.now + 3900)
        self.poll({}, self.now + 3960)
        events = self.events()
        self.assertEqual([e["type"] for e in events], ["alert", "alert", "resolved"])
        self.assertEqual([e["reminder"] for e in events], [False, True, False])
        self.assertEqual(len({e["occurrence_id"] for e in events}), 1)
        self.assertEqual(len({e["event_id"] for e in events}), 3)
        self.assertEqual({e["since"] for e in events}, {self.now + 60})

    def test_weekly_slot_generations_and_expiration(self):
        q.observe(
            {},
            2,
            3600,
            self.now + 100,
            lambda state, now: state["_heartbeat"]["last_sent"] < now,
            self.gen,
            self.path,
        )
        self.assertEqual(self.events()[0]["type"], "heartbeat")
        with q.transaction(self.path) as db:
            self.assertIsNone(q.head(db, self.now + 3701))
            self.assertEqual(q.snapshot(db, self.now)["dropped"], 1)
        with patch.object(q.time, "time", return_value=self.now):
            q.one_event("unit_failed", "unit", "Unit failed", self.gen, self.path)
        with q.transaction(self.path) as db:
            self.assertIsNone(q.head(db, self.now + q.MAX_AGE))
        q.initialize(self.path, "other", self.now)
        self.assertIsNone(q.one_event("test", "test", "test", self.gen, self.path))
        self.poll({"test": "old writer"}, self.now)
        self.assertEqual(self.events(), [])

    def test_queue_bound_test_priority_and_deduplication(self):
        with q.transaction(self.path) as db:
            for i in range(q.LIMIT + 1):
                q.enqueue(db, "alert", str(i), "message", self.now)
            status = q.snapshot(db, self.now)
            self.assertEqual((status["dropped"], status["pending"]), (1, q.LIMIT))
            first = q.head(db, self.now)
            self.assertEqual(json.loads(first["payload"])["key"], "1")
            q.finish(db, first, self.now, "HTTP 503", 90)
            self.assertIsNone(q.head(db, self.now + 20))
            at_retry = q.head(db, self.now + 90)
            self.assertEqual(at_retry["id"], first["id"])
            q.finish(db, at_retry, self.now + 90, None, None)
            ident = q.enqueue(db, "test", "_test", "Test", self.now + 91)
            test = q.head(db, self.now + 91)
            self.assertEqual(test["id"], ident)
            q.finish(db, test, self.now + 91, "HTTP 503", 60)
            self.assertEqual(
                db.execute("SELECT result FROM tests WHERE id=?", (ident,)).fetchone()[0],
                "HTTP 503",
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM events WHERE id=?", (ident,)).fetchone()[0], 0
            )

    def test_http_and_secret_hygiene(self):
        with receiver() as server, q.transaction(self.path) as db:
            marker = "fixture-private-marker"
            url = f"http://127.0.0.1:{server.server_port}/{marker}"
            config = (hook.urlsplit(url), "Bearer " + marker)
            q.enqueue(db, "alert", "heat", "Warm host", self.now)
            row = q.head(db, self.now)
            for code, expected in (
                (302, None),
                (429, "retry"),
                (403, 1800),
                (400, "retry"),
                (503, "retry"),
                (204, None),
            ):
                with self.subTest(code=code):
                    server.code = code
                    before = len(server.calls)
                    error, delay = hook.deliver(config, row)
                    self.assertEqual(len(server.calls) - before, 1)
                    self.assertEqual(error, None if code == 204 else f"HTTP {code}")
                    if expected == "retry":
                        self.assertGreaterEqual(delay, 90 if code == 429 else 60)
                    else:
                        self.assertEqual(delay, expected)
                    if code == 400:
                        self.assertEqual(
                            hook.deliver(config, dict(row, attempts=2)), ("HTTP 400", None)
                        )
            self.assertEqual({v[1]["Idempotency-Key"] for v in server.calls}, {row["id"]})
            self.assertTrue(all(v[1]["Authorization"] == "Bearer " + marker for v in server.calls))
            q.finish(db, row, self.now, "HTTP 403", 1800)
            self.assertNotIn(marker, json.dumps(q.snapshot(db, self.now)))
            self.assertNotIn(marker, row["payload"])
            self.assertEqual(hook.retry_after("99999", self.now), 1800)
            self.assertEqual(hook.retry_after("bad", self.now), 0)
            self.assertEqual(hook.retry_after("Mon, 12 Jan 1970 13:47:10 GMT", self.now), 30)

    def test_producer_does_not_depend_on_email(self):
        with patch.object(alerts, "ALERT_TO", ""), patch.object(
            q, "generation", return_value=self.gen
        ), patch.object(q, "one_event") as record, patch(
            "sys.argv", ["alerts", "--unit-failed", "example.service"]
        ), patch.object(
            alerts, "send"
        ) as mail:
            self.assertEqual(alerts.main(), 0)
            record.assert_called_once_with(
                "unit_failed",
                "example.service",
                "Monitoring unit failed: example.service",
                gen=self.gen,
            )
            mail.assert_not_called()
        with patch.object(q, "generation", return_value=""), patch.object(q, "observe") as observe:
            alerts.update_webhook(observe, {}, 2, 3600, self.now, lambda *_: False)
            observe.assert_not_called()

    def test_status_omits_secrets_and_detects_stopped_sender(self):
        cfg = self.path.with_name("config")
        flag = self.path.with_name("enabled")
        status = self.path.with_name("status")
        with patch.object(q, "CONFIG", cfg), patch.object(q, "ENABLED", flag), patch.object(
            q, "STATUS", status
        ), patch.object(q.time, "time", return_value=self.now):
            self.assertFalse(q.public_status()["configured"])
            cfg.write_text("fixture-private-value")
            flag.write_text(self.gen)
            state = dict(
                q.EMPTY, generation=self.gen, updated=self.now, url="secret", authorization="secret"
            )
            status.write_text(json.dumps(state))
            self.assertTrue(q.public_status()["sender_active"])
            self.assertNotIn("secret", json.dumps(q.public_status()))
            status.write_text(json.dumps(dict(state, updated=self.now - 36)))
            self.assertFalse(q.public_status()["sender_active"])
            flag.unlink()
            self.assertFalse(q.public_status()["enabled"])
            self.assertTrue(q.public_status()["configured"])


class ConfigTests(unittest.TestCase):
    def test_destinations_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config"
            for url in (
                "http://example.test/secret",
                "http://localhost/secret",
                "https://u:secret@example.test/",
                "https://example.test/#secret",
                "http://127.0.0.1:0/secret",
                "https://example.test/\nsecret",
            ):
                with self.subTest(url=url):
                    p.write_text(json.dumps({"url": url}))
                    with self.assertRaises(hook.ConfigError) as raised:
                        hook.read_config(p)
                    self.assertNotIn("secret", str(raised.exception))
            for url in (
                "https://example.test/a?token=secret",
                "http://127.0.0.1:8080/a",
                "http://[::1]:8099/",
            ):
                p.write_text(json.dumps({"url": url, "authorization": "Bearer secret"}))
                self.assertEqual(hook.read_config(p)[0].geturl(), url)
            p.chmod(0o644)
            with self.assertRaises(hook.ConfigError):
                hook.read_config(p, root_owned=True)
            p.write_text(
                json.dumps(
                    {"url": "https://example.test", "authorization": "Bearer secret\r\nX: bad"}
                )
            )
            with self.assertRaises(hook.ConfigError):
                hook.read_config(p)


class IntegrationContracts(unittest.TestCase):
    def test_email_and_webhook_failures_are_independent(self):
        class EndOfCheck(Exception):
            pass

        for fail_email in (True, False):
            with self.subTest(fail_email=fail_email), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                db_path = folder / "queue.sqlite3"
                q.initialize(db_path, "gen", 9000)
                original = q.observe

                def simulate(*args, gen):
                    if fail_email:
                        return original(*args, gen=gen, path=db_path)
                    raise q.sqlite3.OperationalError("fixture failure")

                limits = dict(
                    alerts.load_thresholds(), alert_confirmations=1, alert_repeat_hours=24
                )
                with patch.object(alerts, "STATE", folder / "email.json"), patch.object(
                    alerts, "ACTIVE", folder / "active.json"
                ), patch.object(
                    alerts, "collect", return_value={"example": "Example"}
                ), patch.object(
                    alerts, "load_thresholds", return_value=limits
                ), patch.object(
                    alerts, "ALERT_TO", "operator@example.test"
                ), patch.object(
                    alerts, "heartbeat_due", return_value=False
                ), patch.object(
                    q, "generation", return_value="gen"
                ), patch.object(
                    q, "observe", side_effect=simulate
                ), patch.object(
                    alerts, "send", side_effect=OSError("test mail failure") if fail_email else None
                ) as send, patch.object(
                    alerts, "log"
                ), patch.object(
                    alerts.time, "sleep", side_effect=EndOfCheck
                ):
                    with self.assertRaises(EndOfCheck):
                        alerts.run()
                send.assert_called_once()
                active = json.loads((folder / "active.json").read_text())
                self.assertEqual(active["problems"][0]["last_sent"] is None, fail_email)
                self.assertNotIn("webhook", active)
                with q.transaction(db_path) as db:
                    self.assertEqual(
                        db.execute("SELECT count(*) FROM events").fetchone()[0], int(fail_email)
                    )

    def test_event_field_contract(self):
        import uuid

        schema = json.loads(
            (Path(__file__).resolve().parents[1] / "docs/webhook.schema.json").read_text()
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "queue.sqlite3"
            q.initialize(path, "gen", 1)
            with q.transaction(path) as db:
                for kind in schema["properties"]["type"]["enum"]:
                    q.enqueue(db, kind, "example", "Something\nhappened", 2)
                for row in db.execute("SELECT payload FROM events"):
                    event = json.loads(row[0])
                    self.assertEqual(set(event), set(schema["required"]))
                    self.assertEqual(event["schema_version"], 1)
                    self.assertEqual(event["monitor_version"], q.VERSION)
                    self.assertNotIn("\n", event["text"])
                    uuid.UUID(event["event_id"])
                    uuid.UUID(event["occurrence_id"])

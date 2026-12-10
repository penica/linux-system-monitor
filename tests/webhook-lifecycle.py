"""Integration rehearsal on the dedicated package lifecycle VM with a loopback-only receiver."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from urllib.request import urlopen


def root(*cmd, **kwargs):
    return subprocess.run(["sudo", "-n", *cmd], check=True, **kwargs)


def write(path, text, mode="0644"):
    root("install", "-m", mode, "/dev/null", path)
    root("tee", path, input=text, text=True, stdout=subprocess.DEVNULL)


def until(f, seconds=35):
    limit = time.monotonic() + seconds
    while time.monotonic() < limit:
        value = f()
        if value:
            return value
        time.sleep(0.5)
    raise AssertionError(f"Timed out waiting for {f.__name__}")


def health():
    with urlopen("http://127.0.0.1:8098/api/status", timeout=3) as response:
        return json.load(response).get("alerts", {}).get("webhook", {})


def main():
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    config_path = "/etc/linux-system-monitor/webhook.json"
    cli = "/usr/sbin/linux-system-monitor-webhook"
    name = "webhook-lifecycle-fixture.service"
    key = "service:" + name
    requests = []
    rejected = False

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            event = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.headers["Idempotency-Key"] == event["event_id"]
            assert self.headers["Authorization"].startswith("Bearer fixture")
            assert self.path == "/private-fixture", "Sender used an unapplied destination"
            requests.append((self.headers["Authorization"], event))
            self.send_response(403 if rejected else 204)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        config = {
            "url": f"http://127.0.0.1:{server.server_port}/private-fixture",
            "authorization": "Bearer fixture-one",
        }
        write(config_path, json.dumps(config), "0600")
        root(cli, "enable")
        root(cli, "test")
        until(lambda: health().get("last_success"))
        assert [e["type"] for _, e in requests].count("test") == 1

        # The installed alert process observes a real systemd unit on the VM.
        write(
            "/run/systemd/system/" + name,
            "[Unit]\nDescription=Webhook test\n[Service]\nExecStart=/bin/sleep infinity\n",
        )
        write("/etc/linux-system-monitor-system/services.list", name + "\n")
        write("/etc/linux-system-monitor-thresholds/thresholds.json", '{"alert_confirmations":1}\n')
        root("systemctl", "daemon-reload")
        # Edits are drafts. Restarting the service must still use the applied URL.
        draft = dict(config, url=f"http://127.0.0.1:{server.server_port}/different-target")
        write(config_path, json.dumps(draft), "0600")
        root("systemctl", "restart", "linux-system-monitor-webhook")
        root(cli, "test")
        assert requests[-1][1]["type"] == "test"
        rejected = True
        root("systemctl", "restart", "linux-system-monitor-alerts")

        def opening():
            return next((e for _, e in requests if e["key"] == key and e["type"] == "alert"), None)

        first = until(opening)
        until(lambda: health().get("last_error") == "HTTP 403")
        # A failed operator test bypasses the rejected incident and is consumed.
        failed = subprocess.run(["sudo", "-n", cli, "test"], capture_output=True, text=True)
        assert failed.returncode == 1 and "403" in failed.stdout
        config["authorization"] = "Bearer fixture-two"
        write(config_path, json.dumps(config), "0600")
        rejected = False
        root(cli, "enable")
        until(
            lambda: any(
                auth == "Bearer fixture-two" and e["event_id"] == first["event_id"]
                for auth, e in requests
            )
        )
        root("systemctl", "start", name)
        root("systemctl", "restart", "linux-system-monitor-alerts")
        until(
            lambda: any(
                e["key"] == key
                and e["type"] == "resolved"
                and e["occurrence_id"] == first["occurrence_id"]
                for _, e in requests
            )
        )
        root("systemctl", "start", "linux-system-monitor-notify@fixture-monitor.service")
        until(lambda: any(e["type"] == "unit_failed" for _, e in requests))
        assert not any(auth == "Bearer fixture-two" and e["type"] == "test" for auth, e in requests)
        current = health()
        assert "private-fixture" not in json.dumps(current) and "Bearer" not in json.dumps(current)
        root(cli, "disable")
        until(lambda: health().get("enabled") is False)
        assert subprocess.run(["sudo", "-n", cli, "test"]).returncode == 2
        root(cli, "enable")
        assert root(cli, "status", capture_output=True).returncode == 0
        # The package-removal checks will run with an enabled, configured sender.
        server.shutdown()
    print(
        "Verified alert, resolution, unit failure, CLI tests, rotation, retry and independent email-disabled delivery."
    )


if __name__ == "__main__":
    main()

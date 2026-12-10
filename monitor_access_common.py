"""Shared discovery and validation for the monitor's optional HTTPS endpoint."""

import base64
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from monitor_dns import PROXY_NAMESPACE

STATE = Path("/var/lib/linux-system-monitor-access")
DESIRED = STATE / "desired.json"
APPLIED = STATE / "applied.json"
REPORT = STATE / "status.json"
ENDPOINT = Path("/etc/linux-system-monitor-system/web-endpoint.json")
SECRET = Path("/etc/linux-system-monitor-web/write.secret")
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
HOST = re.compile(rf"(?:{LABEL}\.)+{LABEL}\Z")
ROUTE_ID = PROXY_NAMESPACE.replace("-", "_") + "_access"
DEFAULT_NETS = "127.0.0.0/8 ::1/128 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 fc00::/7"


class SetupError(Exception):
    pass


def require(ok, message):
    if not ok:
        raise SetupError(message)


def command(*args, check=True, timeout=15):
    try:
        p = subprocess.run(
            list(map(str, args)),
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SetupError(f"Unable to run {args[0]}: {exc}") from exc
    if check:
        require(
            p.returncode == 0, f"{args[0]} failed (exit {p.returncode}). Check its service log."
        )
    return p


def atomic(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".monitor-")
    try:
        if path.exists():
            st = path.stat()
            os.fchown(fd, st.st_uid, st.st_gid)
            mode = st.st_mode & 0o7777
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), mode)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def save(path, data):
    atomic(path, json.dumps(data, indent=2) + "\n")


def load(path):
    return json.loads(path.read_text()) if path.exists() else {}


def url_parts(value):
    u = urlsplit(value)
    host = u.hostname or ""
    require(
        u.scheme == "https"
        and u.netloc.lower() in (host, host + ":443")
        and len(host) <= 253
        and HOST.fullmatch(host)
        and not host.split(".")[-1].isdigit()
        and not u.query
        and not u.fragment,
        "Enter an HTTPS FQDN on port 443, for example https://host.example.net/monitor/.",
    )
    path = (u.path or "/").rstrip("/") + "/"
    require(
        re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*", path),
        "Use simple slash-separated URL path components.",
    )
    return host, path


def networks(text):
    try:
        nets = [
            str(ipaddress.ip_network(n, strict=True))
            for n in re.split(r"[,\s]+", text.strip())
            if n
        ]
    except ValueError as exc:
        raise SetupError(f"Invalid client network: {exc}") from exc
    require(nets, "Enter at least one client network.")
    return list(dict.fromkeys(["127.0.0.1/32", "::1/128", *nets]))


def setup_code(secret):
    return (
        base64.urlsafe_b64encode(
            hmac.digest(secret.encode(), b"linux-system-monitor/https-login/v1", "sha256")
        )
        .decode()
        .rstrip("=")
    )


def probe_proof(secret, nonce):
    return hmac.digest(secret.encode(), b"monitor-health-v2:"+nonce.encode("ascii"), "sha256").hex()


def matches(pattern, host):
    pattern = pattern.lower().rstrip(".")
    return pattern == host or (
        pattern.startswith("*.")
        and host.count(".") == pattern.count(".")
        and host.endswith(pattern[1:])
    )


def certificate(path, key, host):
    if not path.is_file() or not key.is_file():
        return None
    p = command(
        "openssl", "x509", "-in", path, "-noout", "-dates", "-ext", "subjectAltName", check=False
    )
    names = re.findall(r"DNS:([^,\s]+)", p.stdout)
    dates = dict(re.findall(r"^(notBefore|notAfter)=(.+)$", p.stdout, re.M))
    if p.returncode or not all(k in dates for k in ("notAfter", "notBefore")):
        return None
    if (
        not ssl.cert_time_to_seconds(dates["notBefore"])
        <= time.time()
        < ssl.cert_time_to_seconds(dates["notAfter"])
    ):
        return None
    matching = [n for n in names if matches(n, host)]
    if not matching:
        return None
    # Compare public keys; encrypted/unreadable and mismatched private keys are unusable.
    leaf = command("openssl", "x509", "-in", path, "-noout", "-pubkey", check=False)
    private = command("openssl", "pkey", "-in", key, "-passin", "pass:", "-pubout", check=False)
    if private.returncode or leaf.returncode or private.stdout != leaf.stdout:
        return None
    return {
        "cert": str(path),
        "key": str(key),
        "san": sorted(matching, key=lambda n: n.startswith("*"))[0],
        "expires": dates["notAfter"],
    }


def active(service):
    return (
        shutil.which("systemctl")
        and command("systemctl", "is-active", "--quiet", service, check=False).returncode == 0
    )


def listeners(port):
    """Report only local addresses, owner names and PIDs for the requested listener."""
    output = command("ss", "-H", "-ltnp", f"sport = :{port}").stdout
    return [
        (line.split()[3].rsplit(":", 1)[0].strip("[]"), re.findall(r'"([^"]+)",pid=(\d+)', line))
        for line in output.splitlines()
        if len(line.split()) >= 4
    ]


def suggested(hosts):
    local = socket.gethostname().split(".")[0].lower()
    for name in [socket.getfqdn().lower(), *sorted(hosts)]:
        parts = name.split(".")
        if local in parts:
            candidate = ".".join(parts[parts.index(local) :])
            if HOST.fullmatch(candidate):
                return "https://" + candidate + "/monitor/"
    name = next((h for h in sorted(hosts) if HOST.fullmatch(h)), None)
    if name:
        return "https://" + name + "/monitor/"
    return "https://" + local + ".example.net/monitor/"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

#!/usr/bin/python3 -I
"""Discover, deploy and verify the optional monitor HTTPS route."""

import argparse
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import ssl
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import monitor_dns
import monitor_access_caddy as caddy
import monitor_access_nginx as nginx
from monitor_access_common import (
    STATE,
    DESIRED,
    APPLIED,
    REPORT,
    SECRET,
    DEFAULT_NETS,
    HOST,
    SetupError,
    active,
    ENDPOINT,
    atomic,
    probe_proof,
    certificate,
    command,
    digest,
    listeners,
    load,
    networks,
    setup_code,
    require,
    save,
    suggested,
    url_parts,
)

PROXIES = {"nginx": nginx, "caddy": caddy}


def discover():
    info = {}
    sites = set()
    for name in PROXIES:
        installed = bool(shutil.which(name))
        running = bool(active(name))
        try:
            if name == "caddy":
                try:
                    config, _ = caddy.api()
                    running = True
                except SetupError:
                    config = caddy.file_config() if installed else {}
                for server in caddy.servers(config).values():
                    scheme = (
                        "https"
                        if any(s.endswith(":443") for s in server.get("listen", []))
                        else "http"
                    )
                    sites.update((scheme, h) for h in caddy.hosts(server.get("routes", [])))
            elif installed:
                _, blocks = nginx.inventory()
                for _, _, _, names, tls in blocks:
                    sites.update(("https" if tls else "http", h) for h in names)
        except (SetupError, ValueError):
            pass
        info[name] = (
            "running" if running else ("installed, stopped" if installed else "not installed")
        )
    hosts = {
        h for _, h in sites if HOST.fullmatch(h) or (h.startswith("*.") and HOST.fullmatch(h[2:]))
    }
    owners = {p for port in (80, 443) for _, entries in listeners(port) for p, _ in entries}
    for name in PROXIES.keys() & owners:
        if info[name] != "running":
            info[name] = "running (check local service/admin access)"
    return {
        "proxies": info,
        "urls": sorted(f"{s}://{h}/" for s, h in sites if h in hosts),
        "suggestion": suggested(hosts),
        "listeners": sorted(owners),
        "preferred": next(
            (n for n in ("caddy", "nginx") if info[n].startswith("running")),
            next((n for n in ("nginx", "caddy") if info[n].startswith("installed")), "nginx"),
        ),
    }


def find_cert(proxy, host):
    """Prefer a configured key pair and prioritize an exact SAN over a wildcard."""
    candidates = []
    if proxy == "caddy":
        try:
            config, _ = caddy.api()
        except SetupError:
            config = caddy.file_config()
        mounts = caddy.docker_mounts()
        candidates.extend(caddy.pairs(config, mounts))
        for directory in (
            "/data/caddy/certificates",
            "/var/lib/caddy/.local/share/caddy/certificates",
        ):
            base = caddy.translate(directory, mounts)
            if base and base.is_dir():
                candidates.extend(
                    (c, c.with_suffix(".key")) for c in sorted(base.glob("*/*/*.crt"))
                )
    else:
        files, _ = nginx.inventory()
        candidates.extend(nginx.pairs(files))
    candidates.extend(
        (c, c.parent / "privkey.pem")
        for c in sorted(Path("/etc/letsencrypt/live").glob("*/fullchain.pem"))
    )
    usable = []
    for c, k in dict.fromkeys(candidates):
        if proxy == "caddy" and (
            not caddy.translate(c, mounts, False) or not caddy.translate(k, mounts, False)
        ):
            continue
        result = certificate(c, k, host)
        if result:
            usable.append(result)
    return min(usable, key=lambda x: x["san"].startswith("*"), default=None)


def request(args):
    host, path = url_parts(args.url)
    plan = {
        "proxy": args.proxy,
        "host": host,
        "path": path,
        "url": f"https://{host}{path}",
        "networks": networks(args.networks),
        "tls": args.tls,
        "install": args.install,
    }
    if args.tls == "files":
        require(
            all(p and Path(p).is_absolute() for p in (args.cert, args.key)),
            "Enter absolute PEM file paths.",
        )
        require(
            certificate(Path(args.cert), Path(args.key), host),
            "Certificate or key failed SAN, validity or key-pair checks.",
        )
        plan.update(cert=args.cert, key=args.key)
    if args.tls == "existing":
        require(find_cert(args.proxy, host), "No usable existing certificate covers this hostname.")
    if args.tls == "cloudflare-dns":
        require(
            (monitor_dns.CONFIG / (host + ".json")).is_file(),
            "Configure the Cloudflare credential first.",
        )
    if args.tls in ("letsencrypt-http", "cloudflare-dns"):
        require(
            args.agree_tos,
            "Accept the Let’s Encrypt subscriber agreement to request a certificate.",
        )
    if args.tls in ("letsencrypt-http", "cloudflare-dns") or (
        args.tls == "automatic" and args.proxy == "nginx"
    ):
        require(
            args.email and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", args.email),
            "Enter a contact email to request a Let's Encrypt certificate.",
        )
        plan["email"] = args.email
    save(DESIRED, plan)
    report("queued", plan["url"])


def report(status, message):
    save(
        REPORT, {"status": status, "detail": message, "time": time.strftime("%Y-%m-%d %H:%M:%S %Z")}
    )


def optional_packages(names, plan):
    require(
        plan["install"],
        "Installation of additional packages was not approved. Run dpkg-reconfigure linux-system-monitor.",
    )
    command(
        "env",
        "DEBIAN_FRONTEND=noninteractive",
        "apt-get",
        "-o",
        "DPkg::Lock::Timeout=300",
        "-y",
        "--no-remove",
        "--no-install-recommends",
        "install",
        *names,
        timeout=900,
    )


def ensure_proxy(plan):
    name = plan["proxy"]
    for port in (80, 443):
        for _, owners in listeners(port):
            require(
                owners and all(p == name for p, _ in owners),
                f"Port {port} is owned by a different or unidentified service. Resolve the listener conflict first.",
            )
    if name == "caddy":
        try:
            caddy.api()
            return
        except SetupError:
            require(
                not (listeners(443) or listeners(80)),
                "Running Caddy needs its loopback admin API at 127.0.0.1:2019.",
            )
    if active(name):
        return
    require(plan["install"], f"Starting {name} was not approved.")
    if not shutil.which(name):
        optional_packages([name], plan)
    command("systemctl", "enable", "--now", name, timeout=90)


def select_cert(plan):
    if plan["tls"] == "files":
        cert = certificate(Path(plan["cert"]), Path(plan["key"]), plan["host"])
        require(cert, "The selected TLS files no longer match or are invalid.")
        return cert
    if plan["tls"] == "cloudflare-dns":
        lineage = monitor_dns.PROXY_NAMESPACE + "-" + plan["host"]
        live = Path("/etc/letsencrypt/live") / lineage
        cert = certificate(live / "fullchain.pem", live / "privkey.pem", plan["host"])
        if not cert:
            import importlib.util

            if not shutil.which("certbot") or importlib.util.find_spec("dns") is None:
                optional_packages(["certbot", "python3-dnspython"], plan)
            # Certbot retains renewal configuration across removal of the monitor.
            hook = Path(f"/var/lib/{monitor_dns.PROXY_NAMESPACE}-acme/dns-hook")
            hook.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic(hook, Path(monitor_dns.__file__).read_text(), 0o700)
            hook = str(hook)
            command(
                "certbot",
                "certonly",
                "--non-interactive",
                "--agree-tos",
                "--email",
                plan["email"],
                "--server",
                "https://acme-v02.api.letsencrypt.org/directory",
                "--cert-name",
                lineage,
                "--manual",
                "--preferred-challenges",
                "dns",
                "--manual-auth-hook",
                hook + " auth",
                "--manual-cleanup-hook",
                hook + " cleanup",
                "-d",
                plan["host"],
                timeout=1200,
            )
            cert = certificate(live / "fullchain.pem", live / "privkey.pem", plan["host"])
        require(cert, "Could not verify the issued DNS-01 certificate.")
        return cert
    if plan["tls"] in ("automatic", "letsencrypt-http") and plan["proxy"] == "caddy":
        return None
    cert = find_cert(plan["proxy"], plan["host"])
    if not cert and plan["tls"] in ("automatic", "letsencrypt-http"):
        if (
            not shutil.which("certbot")
            or not Path("/usr/lib/python3/dist-packages/certbot_nginx").is_dir()
        ):
            optional_packages(["certbot", "python3-certbot-nginx"], plan)
        command(
            "certbot",
            "certonly",
            "--nginx",
            "--non-interactive",
            "--agree-tos",
            "-m",
            plan["email"],
            "-d",
            plan["host"],
            timeout=300,
        )
        cert = find_cert("nginx", plan["host"])
    require(cert, "No usable certificate covers " + plan["host"])
    return cert


def probe(plan, local=False):
    """Verify the sign-in page, protected API and a fresh proof from this backend."""
    ctx = ssl.create_default_context() if not local else None

    def fetch(resource):
        con = http.client.HTTPConnection("127.0.0.1", 8098 if local else 443, timeout=5)
        try:
            con.connect()
            if ctx:
                con.sock = ctx.wrap_socket(con.sock, server_hostname=plan["host"])
                if plan["tls"] == "files":
                    pem = (
                        Path(plan["cert"]).read_text().split("-----END CERTIFICATE-----", 1)[0]
                        + "-----END CERTIFICATE-----"
                    )
                    require(
                        con.sock.getpeercert(binary_form=True) == ssl.PEM_cert_to_DER_cert(pem),
                        "This vhost presents a different certificate from the selected PEM file.",
                    )
            headers = {"Host": plan["host"]}
            if local:
                headers["X-Monitor-Proxy"] = "managed"
            path = "/" if local else plan["path"]
            con.request("GET", path + resource, headers=headers)
            res = con.getresponse()
            return res.status, res.getheader("WWW-Authenticate"), res.read(1024 * 1024)
        finally:
            con.close()

    status, _, page = fetch("")
    require(
        status == 200 and b'id="monitor-signin"' in page, "The monitor sign-in page is unavailable."
    )
    status, realm, _ = fetch("api/config")
    require(status == 401 and not realm, "Expected the protected monitor API to require a session.")
    nonce = secrets.token_hex(24)
    status, _, body = fetch("auth/probe?nonce=" + nonce)
    require(
        status == 200
        and json.loads(body).get("proof") == probe_proof(SECRET.read_text().strip(), nonce),
        "Monitor identity check failed.",
    )


def wait_for_monitor(plan, local=False):
    # A backend restart or an Nginx reload can briefly leave the previous workers serving.
    deadline = time.monotonic() + 8
    while True:
        try:
            probe(plan, local)
            return
        except (OSError, SetupError, http.client.HTTPException):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.35)


def remove(applied):
    if applied.get("deployment"):
        PROXIES[applied["plan"]["proxy"]].remove(applied["deployment"])
    APPLIED.unlink(missing_ok=True)
    ENDPOINT.unlink(missing_ok=True)


def publish(plan, previous):
    endpoint = {"host": plan["host"], "path": plan["path"]}
    if load(ENDPOINT) != endpoint:
        atomic(ENDPOINT, json.dumps(endpoint) + "\n", 0o644)
    wait_for_monitor(plan, local=True)
    ensure_proxy(plan)
    cert = select_cert(plan)
    adapter = PROXIES[plan["proxy"]]
    state = {"plan": plan}
    if cert:
        state["cert_hash"] = digest(Path(cert["cert"]))

    def journal(deployment):
        state["deployment"] = deployment
        save(APPLIED, state)

    changed_cert = previous and state.get("cert_hash") != previous.get("cert_hash")
    if plan["proxy"] == "caddy":
        adapter.install(
            plan,
            cert,
            journal,
            previous.get("deployment", {}),
        )
        if changed_cert and cert:
            cfg, etag = caddy.api()
            require(etag, "Caddy reload requires an ETag.")
            caddy.api("POST", cfg, etag, force=True)
    elif not previous:
        adapter.install(plan, cert, journal)
    else:
        deployment = previous["deployment"]
        site = Path(deployment["file"])
        require(
            nginx.LOC.is_file()
            and digest(nginx.LOC) == deployment["loc_hash"]
            and site.is_file()
            and nginx.MARK in site.read_text(),
            "Managed Nginx configuration has drifted. Review the site and location.",
        )
        if changed_cert:
            nginx.check_reload()
        journal(deployment)
    wait_for_monitor(plan)
    state["verified"] = True
    save(APPLIED, state)
    report("ready", plan["url"])


def apply(manual):
    plan = load(DESIRED)
    previous = load(APPLIED)
    if not plan:
        remove(previous)
        report("disabled", "Local dashboard only.")
        return
    last = load(REPORT)
    if (
        not manual
        and last.get("status") == "failed"
        and time.time() - REPORT.stat().st_mtime < 3600
    ):
        return
    if previous and not (previous.get("verified") or previous.get("pending_since")):
        # An interrupted setup has a write-ahead record. Clean up before a retry.
        remove(previous)
        previous = {}
    switching = previous and previous["plan"] != plan
    if switching:
        remove(previous)
    try:
        publish(plan, {} if switching else previous)
    except Exception as exc:
        attempted = load(APPLIED)
        # Keep a Caddy automatic route available for ACME validation while issuance is pending.
        if (
            isinstance(exc, ssl.SSLError)
            and plan["proxy"] == "caddy"
            and plan["tls"] in ("automatic", "letsencrypt-http")
        ):
            if attempted and attempted["plan"] == plan:
                since = previous.get("pending_since", time.time()) if previous else time.time()
                if time.time() - since < 900:
                    attempted["pending_since"] = since
                    save(APPLIED, attempted)
                    report("pending TLS", f"{plan['url']} — {exc}")
                    return
        if switching or not previous:
            remove(attempted)
            if switching:
                publish(previous["plan"], {})
        elif previous:
            # Keep the last working ownership record so transient failures do not delete a deployed route.
            save(APPLIED, previous)
        raise


def cli():
    p = argparse.ArgumentParser(description=__doc__)
    subs = p.add_subparsers(dest="cmd", required=True)
    for name in (
        "discover",
        "wizard-defaults",
        "status",
        "credentials",
        "setup-code",
        "disable",
        "apply",
        "reconcile",
        "deactivate",
    ):
        subs.add_parser(name)
    cert = subs.add_parser("cert-info")
    cert.add_argument("proxy", choices=PROXIES)
    cert.add_argument("url")
    config = subs.add_parser("request", help="save deployment choices, for debconf or provisioning")
    config.add_argument("--proxy", choices=PROXIES, required=True)
    config.add_argument("--url", required=True)
    config.add_argument("--networks", default=DEFAULT_NETS)
    config.add_argument(
        "--tls",
        choices=["existing", "automatic", "files", "letsencrypt-http", "cloudflare-dns"],
        required=True,
    )
    config.add_argument("--cert")
    config.add_argument("--key")
    config.add_argument("--email")
    config.add_argument("--agree-tos", action="store_true")
    config.add_argument(
        "--install", action="store_true", help="permit proxy startup and required APT packages"
    )
    cf = subs.add_parser(
        "cloudflare-credential", help="read a Cloudflare token or API key from standard input"
    )
    cf.add_argument("--url", required=True)
    cf.add_argument("--zone", required=True)
    cf.add_argument("--resolvers", default="1.1.1.1 8.8.8.8")
    cf.add_argument("--key-email", default="")
    args = p.parse_args()
    require(os.geteuid() == 0, "Run this command with sudo.")
    if args.cmd == "cloudflare-credential":
        host, _ = url_parts(args.url)
        zone = args.zone.strip().lower().rstrip(".")
        require(HOST.fullmatch(zone), "Enter the DNS zone containing the public challenge target.")
        require(
            not args.key_email or re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", args.key_email),
            "Invalid Cloudflare account email.",
        )
        monitor_dns.CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
        monitor_dns.CONFIG.chmod(0o700)
        path = monitor_dns.CONFIG / (host + ".json")
        secret = sys.stdin.readline(4097).strip()
        if not secret:
            old = load(path)
            require(
                old and old.get("key_email", "") == args.key_email,
                "Supply a credential for this account.",
            )
            secret = old["secret"]
        require(re.fullmatch(r"[!-~]{12,512}", secret), "Enter a valid Cloudflare credential.")
        save(
            path,
            {
                "zone": zone,
                "resolvers": monitor_dns.resolvers(args.resolvers),
                "timeout": 600,
                "key_email": args.key_email,
                "secret": secret,
            },
        )
        path.chmod(0o600)
        return
    if args.cmd in ("discover", "wizard-defaults"):
        d = discover()
        if args.cmd == "discover":
            print(json.dumps(d, indent=2))
        else:
            states = ", ".join(f"{n}: {s}" for n, s in d["proxies"].items())
            print(states + ". Listeners on 80/443: " + (", ".join(d["listeners"]) or "(none)"))
            print(", ".join(d["urls"]) or "(none found)")
            print(d["suggestion"])
            print(d["preferred"])
        return
    if args.cmd == "cert-info":
        host, _ = url_parts(args.url)
        c = find_cert(args.proxy, host)
        if c:
            print(f"{c['san']}  ({c['cert']}, expires {c['expires']})")
        else:
            print(f"No valid matching certificate and key found for {host}.")
        return
    if args.cmd in ("setup-code", "credentials"):
        print("First-time setup code: " + setup_code(SECRET.read_text().strip()))
        return
    if args.cmd == "status":
        print(json.dumps(load(REPORT) or {"status": "disabled"}, indent=2))
        return
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.cmd == "request":
            request(args)
        elif args.cmd == "deactivate":
            DESIRED.unlink(missing_ok=True)
        else:
            try:
                if args.cmd == "disable":
                    DESIRED.unlink(missing_ok=True)
                apply(args.cmd != "reconcile")
            except Exception as exc:
                report("failed", str(exc))
                raise


if __name__ == "__main__":
    try:
        cli()
    except (OSError, ValueError, SetupError, http.client.HTTPException) as exc:
        sys.exit(str(exc))

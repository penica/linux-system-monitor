#!/usr/bin/python3 -I
"""Certbot manual DNS hooks for a scoped Cloudflare zone with independent TXT verification."""

import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlencode

# Certbot can execute this file as a standalone hook after package removal.
def proxy_namespace():
    path = Path("/etc/linux-system-monitor-system/proxy-namespace")
    if not path.exists():
        return "linux-system-monitor"
    name = path.read_text().strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]+", name):
        raise ValueError(f"Invalid managed resource identifier in {path}")
    return name


PROXY_NAMESPACE = proxy_namespace()
CONFIG = Path(f"/etc/{PROXY_NAMESPACE}-acme")


def resolvers(value):
    addresses = list(
        dict.fromkeys(str(ipaddress.ip_address(s)) for s in value.replace(",", " ").split())
    )
    if len(addresses) < 2 or not all(ipaddress.ip_address(s).is_global for s in addresses):
        raise ValueError("Enter at least two distinct public DNS resolver IP addresses.")
    return addresses


def cloudflare(cfg, method, path, body=None):
    con = http.client.HTTPSConnection("api.cloudflare.com", timeout=15)
    headers = {"Content-Type": "application/json"}
    if cfg.get("key_email"):
        headers.update({"X-Auth-Email": cfg["key_email"], "X-Auth-Key": cfg["secret"]})
    else:
        headers["Authorization"] = "Bearer " + cfg["secret"]
    try:
        con.request(method, "/client/v4" + path, json.dumps(body) if body else None, headers)
        response = con.getresponse()
        data = json.loads(response.read(1048576))
        if response.status // 100 != 2 or not data.get("success"):
            raise ValueError(
                f"Cloudflare {method} returned HTTP {response.status}. Check zone and DNS token permissions."
            )
        return data["result"]
    finally:
        con.close()


def query(address, name, kind):
    import dns.resolver

    resolver = dns.resolver.Resolver(configure=False)
    resolver.nameservers = [address]
    try:
        result = resolver.resolve(name + ".", kind, search=False, lifetime=5)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    if kind == "CNAME":
        return [r.target.to_text().rstrip(".").lower() for r in result]
    return [b"".join(r.strings) for r in result]


def target(address, name):
    seen = set()
    for _ in range(8):
        if name in seen:
            break
        seen.add(name)
        aliases = query(address, name, "CNAME")
        if not aliases:
            return name
        name = aliases[0]
    raise ValueError("Invalid ACME challenge CNAME chain.")


def visible(cfg, name, value):
    import dns.exception

    deadline = time.monotonic() + cfg["timeout"]
    while time.monotonic() < deadline:
        try:
            if all(value.encode() in query(ip, name, "TXT") for ip in cfg["resolvers"]):
                return
        except dns.exception.DNSException:
            pass
        time.sleep(3)
    raise ValueError("Timed out waiting for the challenge TXT value on all external resolvers.")


def authenticate(cfg, host, value):
    source = "_acme-challenge." + host
    names = {target(ip, source) for ip in cfg["resolvers"]}
    if len(names) != 1:
        raise ValueError("External resolvers disagree about the challenge CNAME.")
    name = names.pop()
    zone = cfg["zone"]
    if name != zone and not name.endswith("." + zone):
        raise ValueError("The public challenge target is outside the configured Cloudflare zone.")
    zones = cloudflare(cfg, "GET", "/zones?" + urlencode({"name": zone, "status": "active"}))
    if len(zones) != 1 or zones[0]["name"] != zone:
        raise ValueError(
            "No matching active Cloudflare zone is visible to the supplied credential."
        )
    zone_id = zones[0]["id"]
    path = f"/zones/{zone_id}/dns_records"
    record = cloudflare(
        cfg, "POST", path, {"type": "TXT", "name": name, "content": value, "ttl": 60}
    )
    receipt = {"zone": zone_id, "id": record["id"], "name": name}
    try:
        visible(cfg, source, value)
    except BaseException:
        cleanup(cfg, receipt, value)
        raise
    return receipt


def cleanup(cfg, receipt, value):
    if not all(re.fullmatch(r"[a-fA-F0-9]{32}", receipt[key]) for key in ("zone", "id")):
        raise ValueError("Invalid DNS record receipt.")
    path = "/zones/{zone}/dns_records/{id}".format(**receipt)
    record = cloudflare(cfg, "GET", path)
    if (
        record.get("type") != "TXT"
        or record.get("name") != receipt["name"]
        or record.get("content", "").strip('"') != value
    ):
        raise ValueError("Challenge record changed; the record was preserved.")
    cloudflare(cfg, "DELETE", path)


def main():
    host = os.environ.get("CERTBOT_IDENTIFIER") or os.environ["CERTBOT_DOMAIN"]
    value = os.environ["CERTBOT_VALIDATION"]
    if not re.fullmatch(r"[a-z0-9.-]{1,253}", host) or not re.fullmatch(
        r"[A-Za-z0-9_-]{20,128}", value
    ):
        raise ValueError("Invalid Certbot challenge.")
    cfg = json.loads((CONFIG / (host + ".json")).read_text())
    if sys.argv[1:] == ["auth"]:
        print(json.dumps(authenticate(cfg, host, value)))
    elif sys.argv[1:] == ["cleanup"]:
        output = os.environ.get("CERTBOT_AUTH_OUTPUT", "").strip()
        if output:
            cleanup(cfg, json.loads(output), value)
    else:
        raise ValueError("Expected auth or cleanup.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit(f"Monitor DNS hook: {exc}")

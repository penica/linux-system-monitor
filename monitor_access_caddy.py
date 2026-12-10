"""Manage one named Caddy route using the live local admin API, including host-network Docker."""

import copy
import subprocess
import tempfile
import json
import os
import pwd
import secrets
from pathlib import Path
import re
import shutil

from monitor_access_common import PROXY_NAMESPACE, ROUTE_ID, SetupError, atomic, command, listeners, matches, require

CERT_ID = ROUTE_ID + "_certificate"
STAGED_TLS = Path(f"/etc/caddy/{PROXY_NAMESPACE}-managed-tls")


def container_id(pid):
    try:
        cgroup = (Path("/proc") / str(pid) / "cgroup").read_text()
    except FileNotFoundError:
        return None
    match = re.search(r"(?:docker-|/docker/)([a-f0-9]{64})", cgroup)
    return match[1] if match else None


def verify_admin():
    # The unprivileged admin port alone is insufficient to identify a trusted proxy.
    owners = {pid for _, entries in listeners(2019) for name, pid in entries if name == "caddy"}
    require(owners, "Caddy's local admin API is unavailable.")
    main = command(
        "systemctl", "show", "--property=MainPID", "--value", "caddy.service", check=False
    ).stdout.strip()
    if main in owners:
        return
    for pid in owners:
        ident = container_id(pid)
        if ident and shutil.which("docker"):
            init = command(
                "docker", "inspect", "--format", "{{.State.Pid}}", ident, check=False
            ).stdout.strip()
            if init.isdigit() and init != "0":
                if (Path("/proc") / pid / "ns/mnt").stat().st_ino == (
                    Path("/proc") / init / "ns/mnt"
                ).stat().st_ino and (Path("/proc") / pid / "ns/net").stat().st_ino == Path(
                    "/proc/self/ns/net"
                ).stat().st_ino:
                    return ident
    raise SetupError("Caddy admin must belong to caddy.service or a host-network Docker container.")


def api(method="GET", data=None, etag=None, force=False):
    verify_admin()
    # Caddy can return the ETag in an HTTP trailer. curl retains trailers in the header dump.
    with tempfile.NamedTemporaryFile() as headers:
        args = [
            "curl",
            "--disable",
            "--noproxy",
            "*",
            "--silent",
            "--show-error",
            "--fail",
            "--max-time",
            "25",
            "--dump-header",
            headers.name,
            "--request",
            method,
            "http://127.0.0.1:2019/config/",
        ]
        if etag:
            args.extend(["-H", "If-Match: " + etag])
        if force:
            args.extend(["-H", "Cache-Control: must-revalidate"])
        if data is not None:
            args.extend(["-H", "Content-Type: application/json", "--data-binary", "@-"])
        p = subprocess.run(
            args,
            input=json.dumps(data) if data is not None else None,
            text=True,
            capture_output=True,
        )
        require(
            p.returncode == 0,
            "Caddy's local admin API is unavailable or rejected the update. Check the Caddy log.",
        )
        tag = re.search(r"(?im)^etag:[ \t]*(.+?)\s*$", headers.read().decode("latin-1"))
        return (json.loads(p.stdout) if p.stdout.strip() else {}, tag[1] if tag else None)


def file_config():
    file = Path("/etc/caddy/Caddyfile")
    if shutil.which("caddy") and file.is_file():
        return json.loads(
            command("caddy", "adapt", "--config", file, "--adapter", "caddyfile").stdout
        )
    return {}


def servers(config):
    return config.get("apps", {}).get("http", {}).get("servers", {})


def hosts(routes):
    result = set()
    for r in routes:
        for m in r.get("match", []):
            result.update(m.get("host", []))
        for handler in r.get("handle", []):
            result.update(hosts(handler.get("routes", [])))
    return result


def docker_mounts():
    """Only inspect the Caddy process that owns the public listener, not other containers."""
    for _, owners in listeners(443) + listeners(80):
        for name, pid in owners:
            if name != "caddy":
                continue
            proc = Path("/proc") / pid
            ident = container_id(pid)
            if not ident:
                return None
            require(
                shutil.which("docker"),
                "Cannot map this Docker proxy's TLS paths without docker inspect.",
            )
            fmt = "{{json .Mounts}}"
            mounts = json.loads(command("docker", "inspect", "--format", fmt, ident).stdout)
            require(
                (proc / "ns/net").stat().st_ino == Path("/proc/self/ns/net").stat().st_ino,
                "Caddy must be able to reach host loopback. This container uses a separate network namespace.",
            )
            return sorted(
                [(Path(m["Source"]), Path(m["Destination"])) for m in mounts],
                key=lambda m: len(m[1].parts),
                reverse=True,
            )
    return None


def translate(path, mounts, to_host=True):
    path = Path(path)
    if not path.is_absolute():
        return None
    if mounts is None:
        return path
    for host, container in sorted(
        mounts, key=lambda m: len(m[1 if to_host else 0].parts), reverse=True
    ):
        src, dest = (container, host) if to_host else (host, container)
        if path.is_relative_to(src):
            return dest / path.relative_to(src)
    return None


def certfiles(config):
    return config.get("apps", {}).get("tls", {}).get("certificates", {}).get("load_files", [])


def pairs(config, mounts):
    for entry in certfiles(config):
        if entry.get("@id") == CERT_ID:
            continue
        c = translate(entry.get("certificate", ""), mounts)
        k = translate(entry.get("key", ""), mounts)
        if c and k:
            yield c, k


def server_for(config, host):
    options = [
        (name, s)
        for name, s in servers(config).items()
        if any(v.rsplit(":", 1)[-1] == "443" for v in s.get("listen", []))
    ]
    matching = [v for v in options if any(matches(h, host) for h in hosts(v[1].get("routes", [])))]
    choices = matching or options
    if not choices:  # distribution default is an HTTP-only server
        return PROXY_NAMESPACE.replace("-", "_") + "_https"
    require(
        len(choices) == 1,
        "Multiple Caddy HTTPS listeners match. Choose a hostname on one unambiguous listener.",
    )
    return choices[0][0]


def claims(routes, host, path, applicable=True):
    for r in routes:
        matchers = r.get("match") or [{}]
        relevant = [
            m for m in matchers if not m.get("host") or any(matches(h, host) for h in m["host"])
        ]
        if not applicable or not relevant:
            continue
        for m in relevant:
            for p in m.get("path", []):
                stem = p.rstrip("*").rstrip("/")
                if stem and (
                    path.rstrip("/") == stem or path.startswith(stem + "/") or stem.startswith(path)
                ):
                    return True
        if any(claims(h.get("routes", []), host, path) for h in r.get("handle", [])):
            return True
    return False


def route(plan):
    host, path = plan["host"], plan["path"]
    stem = path.rstrip("/")

    def respond(code, headers=None):
        h = {"handler": "static_response", "status_code": code}
        if headers:
            h["headers"] = headers
        return h

    proxy = {
        "handler": "reverse_proxy",
        "upstreams": [{"dial": "127.0.0.1:8098"}],
        "headers": {
            "request": {
                "set": {"X-Monitor-Proxy": ["managed"]},
                "delete": ["X-Monitor-Write", "X-Remote-User"],
            }
        },
    }
    inner = []
    if stem:
        inner.append(
            {
                "match": [{"path": [stem]}],
                "handle": [respond(308, {"Location": [path]})],
                "terminal": True,
            }
        )
    handlers = ([{"handler": "rewrite", "strip_path_prefix": stem}] if stem else []) + [proxy]
    inner.extend(
        [
            {
                "match": [{"remote_ip": {"ranges": plan["networks"]}}],
                "handle": handlers,
                "terminal": True,
            },
            {"handle": [respond(403)]},
        ]
    )
    return {
        "@id": ROUTE_ID,
        "match": [{"host": [host], "path": [stem, path + "*"] if stem else ["/*"]}],
        "handle": [{"handler": "subroute", "routes": inner}],
        "terminal": True,
    }


def change(edit):
    config, etag = api()
    previous = copy.deepcopy(config)
    edit(config)
    if config == previous:
        return
    require(etag, "Caddy's admin API must support ETags to update a running configuration safely.")
    api("POST", config, etag)


def stage_tls(cert):
    # Certbot keeps private keys under root-only directories. Give only the service
    # group access to the package copy, including after the source renews.
    user = command("systemctl", "show", "-p", "User", "--value", "caddy").stdout.strip() or "root"
    gid = pwd.getpwnam(user).pw_gid
    STAGED_TLS.mkdir(mode=0o750, exist_ok=True)
    require(
        not STAGED_TLS.is_symlink() and STAGED_TLS.stat().st_uid == 0,
        "The managed Caddy TLS directory must be owned by root.",
    )
    os.chown(STAGED_TLS, 0, gid)
    STAGED_TLS.chmod(0o750)
    for field, name in (("cert", "fullchain.pem"), ("key", "privkey.pem")):
        dest = STAGED_TLS / name
        source = Path(cert[field])
        require(not dest.is_symlink(), "Unexpected symlink in managed TLS directory.")
        if not dest.exists() or dest.read_bytes() != source.read_bytes():
            atomic(dest, source.read_text(), 0o640)
        os.chown(dest, 0, gid)
        dest.chmod(0o640)


def container_lineage(cert, previous, state, record):
    """Stream only the validated pair into a private directory on Caddy's persistent /data."""
    ident = verify_admin()
    require(ident, "Expected a verified host-network Caddy container.")
    owner = previous.get("container_tls") or secrets.token_hex(16)
    require(re.fullmatch(r"[a-f0-9]{32}", owner), "Invalid managed TLS directory.")
    directory = f"/data/{PROXY_NAMESPACE}-{owner}"
    state["container_tls"] = owner
    record(state)
    for field, name in (("cert", "fullchain.pem"), ("key", "privkey.pem")):
        result = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                ident,
                "sh",
                "-ec",
                'umask 077; test ! -L "$1"; mkdir -p "$1"; t=$(mktemp "$1/.pem.XXXXXX"); '
                'trap \'unlink "$t" 2>/dev/null || true\' EXIT; cat > "$t"; mv -f "$t" "$1/$2"',
                "linux-system-monitor",
                directory,
                name,
            ],
            input=Path(cert[field]).read_bytes(),
            capture_output=True,
            timeout=20,
        )
        require(
            result.returncode == 0,
            "Caddy needs a writable persistent /data mount for the issued certificate.",
        )
    return Path(directory) / "fullchain.pem", Path(directory) / "privkey.pem"


def install(plan, cert, record, previous):
    host, path = plan["host"], plan["path"]
    expected = route(plan)
    state = {"proxy": "caddy", "route": expected, "server": None, "cert_entry": None}

    def edit(cfg):
        name = server_for(cfg, host)
        state["server"] = name
        http = cfg.setdefault("apps", {}).setdefault("http", {}).setdefault("servers", {})
        state["created_server"] = name not in http or previous.get("created_server", False)
        server = http.setdefault(
            name, {"listen": [":443"], "routes": [], "tls_connection_policies": [{}]}
        )
        routes = server.setdefault("routes", [])
        ours = [r for r in routes if r.get("@id") == ROUTE_ID]
        if ours and ours != [expected]:
            require(ours == [previous.get("route")], "A different managed Caddy route already exists.")
            routes[routes.index(ours[0])] = expected
        other = [r for r in routes if r.get("@id") != ROUTE_ID]
        require(not claims(other, host, path), "An existing Caddy route already uses this path.")
        require(
            path != "/" or not any(matches(h, host) for h in hosts(other)),
            "An existing Caddy site owns the root. Select a subpath or a dedicated hostname.",
        )
        if plan["tls"] == "letsencrypt-http":
            policies = (
                cfg["apps"]
                .setdefault("tls", {})
                .setdefault("automation", {})
                .setdefault("policies", [])
            )
            policy = {
                "@id": ROUTE_ID + "_le_http",
                "subjects": [host],
                "issuers": [
                    {
                        "module": "acme",
                        "ca": "https://acme-v02.api.letsencrypt.org/directory",
                        "email": plan["email"],
                        "challenges": {"tls-alpn": {"disabled": True}},
                    }
                ],
            }
            own = [item for item in policies if item.get("@id") == policy["@id"]]
            require(not own or own == [policy], "Managed Caddy ACME policy was edited.")
            state["acme_policy"] = policy
            if not own:
                policies.insert(0, policy)
        if cert:
            existing = certfiles(cfg)
            mounts = docker_mounts()
            c = translate(cert["cert"], mounts, False)
            k = translate(cert["key"], mounts, False)
            if (not c or not k) and mounts and plan["tls"] == "cloudflare-dns":
                require(
                    any(target == Path("/data") for _, target in mounts),
                    "Caddy DNS-01 needs a persistent /data mount.",
                )
                c, k = container_lineage(cert, previous, state, record)
            require(
                c and k,
                "This certificate pair is outside Caddy's mounted directories. Choose a visible pair or automatic TLS.",
            )
            if not any(
                x.get("certificate") == str(c)
                and x.get("key") == str(k)
                and x.get("@id") != CERT_ID
                for x in existing
            ):
                if mounts is None:
                    require(
                        previous.get("staged") or not STAGED_TLS.exists(),
                        f"Unowned TLS directory already exists: {STAGED_TLS}",
                    )
                    state["staged"] = True
                    record(state)
                    stage_tls(cert)
                    c, k = STAGED_TLS / "fullchain.pem", STAGED_TLS / "privkey.pem"
                entry = {"@id": CERT_ID, "certificate": str(c), "key": str(k)}
                state["cert_entry"] = entry
                loaders = (
                    cfg["apps"]
                    .setdefault("tls", {})
                    .setdefault("certificates", {})
                    .setdefault("load_files", [])
                )
                same = [x for x in loaders if x.get("@id") == CERT_ID]
                require(
                    not same or same == [entry], "Conflicting managed Caddy certificate loader."
                )
                if not same:
                    loaders.append(entry)
        if not ours:
            routes.insert(0, expected)
        record(state)

    change(edit)
    return state


def remove(state):
    def edit(cfg):
        http = servers(cfg)
        s = http.get(state["server"], {})
        routes = s.get("routes", [])
        for r in list(routes):
            if r.get("@id") == ROUTE_ID:
                require(
                    r == state["route"],
                    "Managed Caddy route was edited. Review the active configuration.",
                )
                routes.remove(r)
        if state.get("created_server") and s == {
            "listen": [":443"],
            "routes": [],
            "tls_connection_policies": [{}],
        }:
            del http[state["server"]]
        if state.get("acme_policy"):
            policies = cfg.get("apps", {}).get("tls", {}).get("automation", {}).get("policies", [])
            for policy in list(policies):
                if policy.get("@id") == ROUTE_ID + "_le_http":
                    require(policy == state["acme_policy"], "Managed Caddy ACME policy was edited.")
                    policies.remove(policy)
        for c in list(certfiles(cfg)):
            if c.get("@id") == CERT_ID:
                require(c == state.get("cert_entry"), "Managed Caddy TLS loader was edited.")
                certfiles(cfg).remove(c)

    change(edit)
    if state.get("staged") and STAGED_TLS.is_dir():
        (STAGED_TLS / "privkey.pem").unlink(missing_ok=True)
        (STAGED_TLS / "fullchain.pem").unlink(missing_ok=True)
        STAGED_TLS.rmdir()
    if state.get("container_tls"):
        owner = state["container_tls"]
        require(re.fullmatch(r"[a-f0-9]{32}", owner), "Invalid Caddy certificate ownership record.")
        ident = verify_admin()
        require(ident, "Expected the Caddy container for cleanup.")
        command(
            "docker",
            "exec",
            ident,
            "sh",
            "-ec",
            'test ! -L "$1"; if test -d "$1"; then rm -f "$1/fullchain.pem" "$1/privkey.pem"; rmdir "$1"; fi',
            "linux-system-monitor",
            f"/data/{PROXY_NAMESPACE}-{owner}",
        )

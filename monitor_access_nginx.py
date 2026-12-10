"""Install a scoped location in the effective Nginx configuration."""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import shutil

from monitor_access_common import PROXY_NAMESPACE, active, atomic, command, digest, matches, require

CONF = Path("/etc/nginx")
LOC = CONF / f"{PROXY_NAMESPACE}-managed.locations"
SITE = CONF / f"{PROXY_NAMESPACE}-managed.site"
SITE_MARK = (
    f"\n    # {PROXY_NAMESPACE} managed site\n    include /etc/nginx/{PROXY_NAMESPACE}-managed.site;\n"
)
MARK = f"\n    # {PROXY_NAMESPACE} managed access\n    include /etc/nginx/{PROXY_NAMESPACE}-managed.locations;\n"
TOKEN = re.compile(
    r"""\s+|\#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{};]|(?:\\.|\$\{[^}]*\}|[^\s{};\#"'])+"""
)


@dataclass
class Directive:
    args: list
    children: list
    end: int


def parse(text):
    root, stack, words = [], [], []
    current = root
    for m in TOKEN.finditer(text):
        t = m.group()
        if t.isspace() or t.startswith("#"):
            continue
        if t in ("{", ";"):
            require(words, "Unrecognized Nginx configuration layout")
            item = Directive(words, [], m.start())
            current.append(item)
            words = []
            if t == "{":
                stack.append((current, item))
                current = item.children
        elif t == "}":
            require(stack and not words, "Unbalanced Nginx configuration")
            current, item = stack.pop()
            item.end = m.start()
        else:
            words.append(t.strip("\"'"))
    require(not stack and not words, "Incomplete Nginx configuration")
    return root


def walk(nodes):
    for n in nodes:
        yield n
        yield from walk(n.children)


def inventory():
    if not shutil.which("nginx"):
        return {}, []
    output = command("nginx", "-T").stdout
    parts = re.split(r"^# configuration file (.+):\n", output, flags=re.M)
    files = {Path(p).resolve(): parse(Path(p).read_text()) for p in parts[1::2]}
    sites = []

    def expanded(nodes, seen=()):
        for n in nodes:
            if n.args[0] == "include" and len(n.args) == 2:
                pat = str(CONF / n.args[1])
                for path in (CONF / n.args[1]).parent.glob(Path(pat).name):
                    path = path.resolve()
                    if path in files and path not in seen:
                        yield from expanded(files[path], (*seen, path))
            else:
                yield n

    for path, nodes in files.items():
        for n in walk(nodes):
            if n.args != ["server"]:
                continue
            fields = list(expanded(n.children))
            names = [name for f in fields if f.args[0] == "server_name" for name in f.args[1:]]
            listens = [f.args[1:] for f in fields if f.args[0] == "listen"]
            https = any(re.search(r"(?:^|:)443$", a[0]) and "ssl" in a for a in listens if a)
            sites.append((path, n, fields, names, https))
    return files, sites


def pairs(files):
    for nodes in files.values():
        level = list(walk(nodes))
        certs = [n.args[1] for n in level if n.args[0] == "ssl_certificate" and len(n.args) == 2]
        keys = [n.args[1] for n in level if n.args[0] == "ssl_certificate_key" and len(n.args) == 2]
        for c, k in zip(certs, keys):
            if "$" not in c + k:
                yield CONF / c, CONF / k


def location(path, nets):
    policy = "\n".join(f"    allow {n};" for n in nets)
    stem = path.rstrip("/")
    redirect = f"location = {stem} {{ return 308 {path}; }}\n" if stem else ""
    return (
        redirect + f"location ^~ {path} {{\n{policy}\n    deny all;\n"
        '    proxy_set_header X-Monitor-Proxy managed;\n    proxy_set_header X-Monitor-Write "";\n'
        '    proxy_set_header X-Remote-User "";\n    proxy_set_header Authorization $http_authorization;\n'
        "    proxy_http_version 1.1;\n    proxy_pass http://127.0.0.1:8098/;\n}\n"
    )


def check_reload():
    command("nginx", "-t")
    command("systemctl", "reload", "nginx")


def install(plan, cert, record):
    files, sites = inventory()
    host, path = plan["host"], plan["path"]
    exact = [s for s in sites if s[4] and host in s[3]]
    require(
        len(exact) <= 1,
        "Several HTTPS Nginx blocks declare this hostname; select a dedicated hostname.",
    )
    require(
        not LOC.exists() and not SITE.exists(),
        "A monitor-managed Nginx filename is already in use.",
    )
    original = None
    if exact:
        file, n, fields, names, _ = exact[0]
        require(
            set(names) == {host},
            "This Nginx block serves aliases as well. Choose a dedicated hostname or split the virtual host.",
        )
        require(
            path != "/" and not any(f.args[0] in ("return", "rewrite") for f in fields),
            "Existing Nginx vhost owns the root or redirects before locations; select a dedicated hostname.",
        )
        for f in fields:
            if f.args[0] == "location":
                existing = f.args[-1]
                require(
                    existing == "/"
                    or not (
                        existing.rstrip("/") == path.rstrip("/")
                        or path.startswith(existing.rstrip("/") + "/")
                        or existing.startswith(path)
                    ),
                    "An existing Nginx location claims this path.",
                )
        original = file.read_text()
        # Comments and whitespace in nginx -T are preserved by reading the actual include file.
        require(
            original[n.end] == "}" and MARK not in original,
            "Nginx source changed during discovery.",
        )
        new = original[: n.end] + MARK + original[n.end :]
    else:
        for _, _, _, names, tls in sites:
            if tls:
                require(
                    not any(
                        matches(name, host)
                        or name.startswith("~")
                        or (name.startswith(".") and (host.endswith(name) or host == name[1:]))
                        for name in names
                    ),
                    "An existing wildcard or regex Nginx vhost may serve this hostname. Configure an exact-name vhost before sharing the path.",
                )
        file = SITE
        # Append the new server after the existing HTTP configuration, preserving the
        # first (implicit default) virtual host even when conf.d is loaded before sites-enabled.
        blocks = [
            (source, d) for source, nodes in files.items() for d in nodes if d.args == ["http"]
        ]
        require(
            len(blocks) == 1, "Cannot identify one HTTP block in the active Nginx configuration."
        )
        parent, block = blocks[0]
        parent_text = parent.read_text()
        require(
            parent_text[block.end] == "}" and SITE_MARK not in parent_text,
            "The Nginx HTTP block changed.",
        )
        for val in (cert["cert"], cert["key"]):
            require(re.fullmatch(r"/[\w/ .:+@-]+", val), "Unsupported character in TLS file path.")
        new = (
            f"server {{\n    listen 443 ssl;\n    listen [::]:443 ssl;\n    server_name {host};\n"
            f'    ssl_certificate "{cert["cert"]}";\n    ssl_certificate_key "{cert["key"]}";\n'
            + f"    if ($host != {host}) {{ return 421; }}\n"
            + MARK
            + ("    location / { return 404; }\n" if path != "/" else "")
            + "}\n"
        )
    loc = location(path, plan["networks"])
    state = {
        "proxy": "nginx",
        "file": str(file),
        "created": original is None,
        "file_hash": hashlib.sha256(new.encode()).hexdigest(),
        "loc_hash": hashlib.sha256(loc.encode()).hexdigest(),
    }
    if original is None:
        state["parent"] = str(parent)
    record(state)  # journal ownership before the first mutation
    atomic(LOC, loc, 0o644)
    if original is not None:
        require(file.read_text() == original, "Nginx vhost changed during installation.")
    atomic(file, new, 0o644)
    if original is None:
        require(
            parent.read_text() == parent_text,
            "Nginx HTTP configuration changed during installation.",
        )
        atomic(parent, parent_text[: block.end] + SITE_MARK + parent_text[block.end :])
    check_reload()
    return state


def drop_include(file, marker, included):
    if file.exists():
        old = file.read_text()
        if marker in old:
            require(old.count(marker) == 1, "Ambiguous managed Nginx include.")
            atomic(file, old.replace(marker, "", 1))
        else:
            require(str(included) not in old, f"Managed include was edited. Review {file}.")


def remove(state):
    file = Path(state["file"])
    if LOC.exists():
        require(digest(LOC) == state["loc_hash"], f"Managed location was edited. Review {LOC}.")
    if state["created"]:
        if file.exists():
            require(digest(file) == state["file_hash"], f"Managed site was edited. Review {file}.")
        drop_include(Path(state["parent"]), SITE_MARK, SITE)
    else:
        drop_include(file, MARK, LOC)
    if shutil.which("nginx"):
        command("nginx", "-t")
        if active("nginx"):
            command("systemctl", "reload", "nginx")
    if state["created"]:
        file.unlink(missing_ok=True)
    LOC.unlink(missing_ok=True)

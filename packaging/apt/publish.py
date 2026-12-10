#!/usr/bin/env python3
"""Add a built package to an apt branch checkout and sign a consistent index."""

import argparse
from datetime import datetime, timezone
from email.utils import format_datetime
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

parser = argparse.ArgumentParser()
parser.add_argument("archive", type=Path)
parser.add_argument("packages", type=Path, nargs="+")
args = parser.parse_args()
root = args.archive.resolve()
for package in args.packages:
    source = package.resolve()
    name = subprocess.check_output(["dpkg-deb", "-f", source, "Package"], text=True).strip()
    if name != "linux-system-monitor":
        raise SystemExit("Unexpected package in release.")
    version = subprocess.check_output(["dpkg-deb", "-f", source, "Version"], text=True).strip()
    if not version.startswith("3."):
        raise SystemExit("The v3 suite accepts only major version 3.")
    pool = root / "pool" / "v3" / "main" / name[0] / name
    pool.mkdir(parents=True, exist_ok=True)
    dest = pool / source.name
    if dest.exists() and dest.read_bytes() != source.read_bytes():
        raise SystemExit("Package version already exists with different contents.")
    shutil.copyfile(source, dest)


def update_transition():
    # 2.x sometimes installed an empty compatibility package with an exact
    # dependency. Lift that constraint once, keeping manual/automatic APT marks.
    for source in (root / "pool/main").glob("*/*/*_2.3.1-1_all.deb"):
        fields = subprocess.check_output(["dpkg-deb", "-f", source], text=True)
        if "Depends: linux-system-monitor (= 2.3.1-1)\n" not in fields:
            continue
        name = next(line[9:] for line in fields.splitlines() if line.startswith("Package: "))
        dest = source.with_name(f"{name}_2.3.2-1_all.deb")
        if dest.exists():
            return
        with tempfile.TemporaryDirectory() as work:
            package = Path(work) / "package"
            subprocess.run(["dpkg-deb", "--raw-extract", source, package], check=True)
            control = package / "DEBIAN/control"
            control.write_text(fields.replace("Version: 2.3.1-1\n", "Version: 2.3.2-1\n").replace(
                "Depends: linux-system-monitor (= 2.3.1-1)", "Depends: linux-system-monitor (>= 2.3.1-1)"
            ))
            preinst = package / "DEBIAN/preinst"
            preinst.write_text("""#!/bin/sh
set -eu
if [ "$1" = upgrade ] && dpkg --compare-versions "$2" lt 2.0; then
    echo "Install the signed 2.3.1-1 packages first to migrate a standalone 1.x installation." >&2
    exit 1
fi
""")
            preinst.chmod(0o755)
            subprocess.run(["dpkg-deb", "--root-owner-group", "--build", package, dest], check=True,
                           env={**os.environ, "SOURCE_DATE_EPOCH": "1796774400"})
        return
    raise SystemExit("Missing archived 2.3.1 compatibility package.")


def scan(pool):
    return subprocess.check_output(["dpkg-scanpackages", "--multiversion", pool, "/dev/null"], cwd=root)


def publish(suite_name, index):
    suite = root / "dists" / suite_name
    files = []
    for arch in ("amd64", "arm64"):
        directory = suite / "main" / ("binary-" + arch)
        directory.mkdir(parents=True, exist_ok=True)
        for name, data in (("Packages", index), ("Packages.gz", gzip.compress(index, mtime=0))):
            (directory / name).write_bytes(data)
            sha = hashlib.sha256(data).hexdigest()
            byhash = directory / "by-hash/SHA256" / sha
            byhash.parent.mkdir(parents=True, exist_ok=True)
            byhash.write_bytes(data)
            files.append(f" {sha} {len(data)} {(directory/name).relative_to(suite)}")
    release = "\n".join(
        [
            "Origin: Linux System Monitor",
            "Label: Linux System Monitor",
            f"Suite: {suite_name}",
            f"Codename: {suite_name}",
            "Date: " + format_datetime(datetime.now(timezone.utc), usegmt=True),
            "Architectures: amd64 arm64",
            "Components: main",
            "Acquire-By-Hash: yes",
            "SHA256:",
            *files,
            "",
        ]
    )
    (suite / "Release").write_text(release)
    fingerprint = (Path(__file__).parent / "fingerprint").read_text().strip()
    for flag, name in (("--clearsign", "InRelease"), ("--detach-sign", "Release.gpg")):
        subprocess.run(
            [
                "gpg",
                "--batch",
                "--yes",
                "--armor",
                "--local-user",
                fingerprint,
                "--output",
                name,
                flag,
                "Release",
            ],
            cwd=suite,
            check=True,
        )

update_transition()
v3 = scan("pool/v3")
publish("v3", v3)
# 3.0.0 requires manual export. Only later builds support stable upgrades.
safe = [entry for entry in v3.strip().split(b"\n\n") if b"Version: 3.0.0-1" not in entry.splitlines()]
publish("stable", scan("pool/main") + b"\n\n".join(safe) + b"\n\n")

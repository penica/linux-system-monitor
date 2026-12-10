#!/usr/bin/env python3
"""Add a built package to an apt branch checkout and sign a consistent index."""

import argparse
from datetime import datetime, timezone
from email.utils import format_datetime
import gzip
import hashlib
from pathlib import Path
import shutil
import subprocess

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
index = subprocess.check_output(
    ["dpkg-scanpackages", "--multiversion", "pool/v3", "/dev/null"], cwd=root
)
suite = root / "dists/v3"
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
        "Suite: v3",
        "Codename: v3",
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

#!/usr/bin/env python3
"""Nightly backup of Teleport's state on the server (sprawl-worker-3).

What a rebuilt server needs so every host and user still trusts it: the
cluster's database (users, roles, certificate authorities), this host's own
identity, and teleport.yaml. Not the session recordings. The databases are
copied with SQLite's online backup and integrity-checked; the tar is
encrypted with age (the private key isn't on any host). One copy stays here
and one goes to --remote-host through Teleport, on a certificate minted for
the purpose that lasts minutes. Metrics go to node-exporter's textfile
collector.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime
from pathlib import Path

DATABASES = ("backend/sqlite.db", "proc/sqlite.db")
PROXY = "teleport.brick.nozdormu.cloud:3080"
USER = "teleport-backup"  # in Teleport and on the remote host
PATTERN = "teleport-*.tar.gz.age"
CERT = Path("/etc/teleport-tls/teleport.crt")


def snapshot(source: Path, target: Path) -> None:
    """Copy a live SQLite database consistently, and check the copy."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)) as live, \
            closing(sqlite3.connect(target)) as copy:
        live.backup(copy)
        copy.execute("PRAGMA journal_mode=DELETE")
        (result,) = copy.execute("PRAGMA integrity_check").fetchone()
    if result != "ok":
        raise RuntimeError(f"the copy of {source} fails its integrity check: {result}")


def stage(data_dir: Path, config: Path, staging: Path) -> None:
    for name in DATABASES:
        snapshot(data_dir / name, staging / name)
    for path in (data_dir / "host_uuid", config):
        (staging / path.name).write_bytes(path.read_bytes())


def seal(staging: Path, archive: Path, encrypt: Sequence[str]) -> None:
    """Write staging as an encrypted tar; a failed one never gets the final name."""
    partial = archive.with_name(archive.name + ".partial")
    try:
        with partial.open("wb") as sink, subprocess.Popen(encrypt, stdin=subprocess.PIPE, stdout=sink) as proc:
            try:
                with tarfile.open(fileobj=proc.stdin, mode="w|gz") as tar:
                    tar.add(staging, arcname="teleport")
                proc.stdin.close()
            except BrokenPipeError as error:  # the encryptor died: its exit code says more
                raise RuntimeError(f"{encrypt[0]} exited {proc.wait()}") from error
        if proc.returncode:
            raise RuntimeError(f"{encrypt[0]} exited {proc.returncode}")
        partial.replace(archive)
    finally:
        partial.unlink(missing_ok=True)


def positive(text: str) -> int:
    """An argparse type: `--keep 0` would delete the copy just made."""
    if (value := int(text)) < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def prune(dest: Path, keep: int) -> None:
    for old in sorted(dest.glob(PATTERN))[:-keep]:
        old.unlink()


def push(archive: Path, host: str, keep: int, staging: Path) -> None:
    """Copy the archive to host as USER, and keep the newest `keep` there."""
    identity = staging / "identity"
    subprocess.run(["tctl", "auth", "sign", f"--user={USER}", "--format=file", "--ttl=5m", f"--out={identity}"],
                   check=True, timeout=60, stdout=subprocess.DEVNULL)
    env = {**os.environ, "TELEPORT_HOME": str(staging / "tsh")}
    tsh = ["tsh", "-i", str(identity), f"--proxy={PROXY}"]
    subprocess.run([*tsh, "scp", "--quiet", str(archive), f"{USER}@{host}:{archive.name}"],
                   check=True, timeout=300, env=env)
    tidy = f"ls -1 {PATTERN} | sort | head -n -{keep} | xargs -r rm --"
    subprocess.run([*tsh, "ssh", f"{USER}@{host}", tidy], check=True, timeout=60, env=env)


def cert_expiry(cert: Path) -> float:
    end = subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-enddate", "-dateopt", "iso_8601"],
                         check=True, capture_output=True, text=True).stdout.strip().removeprefix("notAfter=")
    return datetime.fromisoformat(end).timestamp()


def write_metric(textfile_dir: Path, name: str, value: float) -> None:
    full = f"brick_teleport_{name}"
    partial = textfile_dir / f"{full}.tmp"
    partial.write_text(f"# TYPE {full} gauge\n{full} {value}\n")
    partial.chmod(0o644)  # node-exporter isn't root
    partial.replace(textfile_dir / f"{full}.prom")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dest", type=Path, default=Path("/srv/ssd1/backups/teleport"))
    parser.add_argument("--keep", type=positive, default=30)
    parser.add_argument("--remote-host")
    parser.add_argument("--data-dir", type=Path, default=Path("/var/lib/teleport"))
    parser.add_argument("--config", type=Path, default=Path("/etc/teleport.yaml"))
    parser.add_argument("--recipients", default="/etc/teleport-backup/recipients.txt")
    parser.add_argument("--textfile-dir", type=Path, default=Path("/var/lib/node-exporter-textfile"))
    args = parser.parse_args(argv)

    archive = args.dest / f"teleport-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.tar.gz.age"
    with tempfile.TemporaryDirectory(prefix="teleport-backup-", dir="/run") as scratch:
        staging = Path(scratch) / "state"
        staging.mkdir()
        stage(args.data_dir, args.config, staging)
        seal(staging, archive, ["age", "-R", args.recipients])
        prune(args.dest, args.keep)
        write_metric(args.textfile_dir, "backup_last_success_timestamp_seconds", time.time())
        write_metric(args.textfile_dir, "certificate_expiry_timestamp_seconds", cert_expiry(CERT))
        print(f"{archive} ({archive.stat().st_size} bytes)")
        if args.remote_host:
            push(archive, args.remote_host, args.keep, Path(scratch))
            write_metric(args.textfile_dir, "backup_offsite_last_success_timestamp_seconds", time.time())
            print(f"copied to {args.remote_host}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

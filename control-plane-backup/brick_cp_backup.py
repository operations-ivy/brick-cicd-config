#!/usr/bin/env python3
"""Nightly backup of the k3s control plane's config (brick-cicd-config#29).

Runs on the control plane itself (sprawl-control-1), from a systemd timer, so it
works when the cluster doesn't. Config, never PVC data:

- k3s' SQLite datastore, copied with SQLite's online backup (consistent while
  k3s writes; the WAL is folded in) and integrity-checked;
- the rest of /var/lib/rancher/k3s/server (TLS, tokens, manifests) and
  /etc/rancher/k3s;
- the Sealed Secrets keys, read through the API when it's up (they are in the
  datastore too: the export only makes a restore simpler);
- the host's boot config, SSH host keys, k3s units, network profiles.

The archive is a gzipped tar, encrypted with age to the recipients file (the
private key is not on this host). The newest --keep stay in --dest, and each
new one is pushed to --remote over an SSH key that may only write there.
Metrics go to node-exporter's textfile collector.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shlex
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing
from pathlib import Path

SERVER_DIR = Path("/var/lib/rancher/k3s/server")
REQUIRED = (SERVER_DIR, Path("/etc/rancher/k3s"))
# Kept when present; a missing one is noted in the manifest.
OPTIONAL = (
    Path("/etc/systemd/system/k3s.service"),
    Path("/etc/systemd/system/k3s.service.env"),
    Path("/etc/systemd/system/k3s.service.d"),
    Path("/etc/systemd/journald.conf.d"),
    Path("/etc/NetworkManager/system-connections"),
    Path("/etc/netplan"),
    Path("/etc/fstab"),
    Path("/etc/hostname"),
    Path("/boot/firmware/config.txt"),
    Path("/boot/firmware/cmdline.txt"),
)
SSH_HOST_KEYS = Path("/etc/ssh")
# Under SERVER_DIR: db/ is snapshotted instead; kine.sock is a socket.
SERVER_SKIP = frozenset({"db", "kine.sock"})
SUFFIX = ".tar.gz.age"
METRIC_PREFIX = "brick_cp_backup"


def snapshot_db(db: Path, out: Path) -> int:
    """Copy a live SQLite database consistently and check the copy; return kine's row count."""
    with closing(sqlite3.connect(db, timeout=30)) as src, closing(sqlite3.connect(out)) as dst:
        with dst:
            src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        (result,) = dst.execute("PRAGMA integrity_check").fetchone()
        if result != "ok":
            raise RuntimeError(f"the datastore copy fails its integrity check: {result}")
        (rows,) = dst.execute("SELECT count(*) FROM kine").fetchone()
    return rows


def export_sealing_keys(out: Path, kubectl: Sequence[str]) -> int:
    """Write the Sealed Secrets keys as a List kubectl can apply; return how many (0 if the API is down)."""
    try:
        proc = subprocess.run(
            [*kubectl, "get", "secrets", "--all-namespaces",
             "-l", "sealedsecrets.bitnami.com/sealed-secrets-key", "-o", "json"],
            capture_output=True, check=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as err:
        print(f"sealing keys not exported (they're still in the datastore): {err}", file=sys.stderr)
        return 0
    items = json.loads(proc.stdout).get("items", [])
    for item in items:
        meta = item["metadata"]
        for volatile in ("uid", "resourceVersion", "creationTimestamp", "managedFields"):
            meta.pop(volatile, None)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"apiVersion": "v1", "kind": "List", "items": items}, f, indent=1)
    return len(items)


def host_paths(root: Path = Path("/")) -> tuple[list[Path], list[Path]]:
    """The paths to archive under root, and the optional ones that are missing."""
    def at(p: Path) -> Path:
        return root / p.relative_to("/")

    missing = [p for p in REQUIRED if not at(p).exists()]
    if missing:
        raise FileNotFoundError(f"required paths missing: {', '.join(map(str, missing))}")
    present = [at(p) for p in REQUIRED]
    present += [at(p) for p in OPTIONAL if at(p).exists()]
    absent = [p for p in OPTIONAL if not at(p).exists()]
    present += sorted(at(SSH_HOST_KEYS).glob("ssh_host_*"))
    return present, absent


def skip_server_files(server: Path) -> Callable[[tarfile.TarInfo], tarfile.TarInfo | None]:
    """A tar filter dropping db/ and the kine socket from the server dir, and anything not a file, dir or link."""
    top = server.as_posix().lstrip("/")

    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if not (info.isfile() or info.isdir() or info.issym()):
            return None
        name = info.name.removeprefix("files/")
        if name.startswith(top + "/") and name[len(top) + 1:].split("/")[0] in SERVER_SKIP:
            return None
        return info

    return keep


def write_archive(out: Path, encrypt: Sequence[str], paths: Iterable[Path], root: Path,
                  snapshot_dir: Path, manifest: str) -> None:
    """Stream a gzipped tar of paths (as files/<path from root>) and snapshot_dir (as snapshot/) through encrypt into out."""
    server = root / SERVER_DIR.relative_to("/")
    keep = skip_server_files(SERVER_DIR)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as sink, subprocess.Popen(encrypt, stdin=subprocess.PIPE, stdout=sink) as proc:
        try:
            with tarfile.open(fileobj=proc.stdin, mode="w|gz") as tar:
                data = manifest.encode()
                info = tarfile.TarInfo("MANIFEST.txt")
                info.size, info.mtime, info.mode = len(data), int(time.time()), 0o600
                tar.addfile(info, io.BytesIO(data))
                for p in paths:
                    arc = "files/" + p.relative_to(root).as_posix()
                    tar.add(p, arcname=arc, filter=keep if p == server else None)
                tar.add(snapshot_dir, arcname="snapshot")
            proc.stdin.close()
        except BrokenPipeError as err:  # the encryptor died: its exit code says more
            raise RuntimeError(f"{encrypt[0]} exited {proc.wait()}") from err
    if proc.returncode:
        raise RuntimeError(f"{encrypt[0]} exited {proc.returncode}")


def prune(dest: Path, keep: int) -> list[Path]:
    """Delete all but the newest `keep` archives in dest; return the deleted ones."""
    archives = sorted(dest.glob(f"*{SUFFIX}"), key=lambda p: p.name)
    doomed = archives[:-keep] if keep > 0 else archives
    for p in doomed:
        p.unlink()
    return doomed


def write_metrics(textfile_dir: Path, name: str, values: dict[str, float]) -> None:
    """Write metrics for node-exporter's textfile collector, atomically."""
    lines = []
    for metric, value in values.items():
        full = f"{METRIC_PREFIX}_{metric}"
        lines += [f"# TYPE {full} gauge", f"{full} {value}"]
    final = textfile_dir / f"{name}.prom"
    tmp = final.with_suffix(".prom.tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.chmod(0o644)  # node-exporter isn't root; the unit's umask is 077
    tmp.replace(final)


def push(archive: Path, remote: str, ssh_key: Path) -> None:
    ssh = shlex.join(["ssh", "-i", str(ssh_key), "-o", "BatchMode=yes",
                      "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20"])
    subprocess.run(["rsync", "-t", "--timeout=300", "-e", ssh, str(archive), remote],
                   check=True, timeout=1800)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--dest", type=Path, default=Path("/var/backups/brick-cp"))
    p.add_argument("--keep", type=int, default=7, help="archives kept in --dest")
    p.add_argument("--recipients", type=Path, default=Path("/etc/brick-cp-backup/recipients.txt"))
    p.add_argument("--remote", help="rsync destination for each new archive (e.g. zaphod@10.77.0.23:)")
    p.add_argument("--ssh-key", type=Path, default=Path("/root/.ssh/brick-cp-backup"))
    p.add_argument("--textfile-dir", type=Path, default=Path("/var/lib/node-exporter-textfile"))
    p.add_argument("--root", type=Path, default=Path("/"), help=argparse.SUPPRESS)
    p.add_argument("--kubectl", default="k3s kubectl", help=argparse.SUPPRESS)
    p.add_argument("--encrypt", help=argparse.SUPPRESS)  # tests: a stand-in for age
    p.add_argument("--staging", type=Path, default=Path("/run"), help=argparse.SUPPRESS)
    return p.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    started = time.time()
    host = socket.gethostname()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(started))
    out = args.dest / f"{host}-k3s-{stamp}{SUFFIX}"
    encrypt = args.encrypt.split() if args.encrypt else ["age", "-R", str(args.recipients)]
    args.dest.mkdir(mode=0o700, parents=True, exist_ok=True)

    ok = False
    try:
        paths, absent = host_paths(args.root)
        with tempfile.TemporaryDirectory(prefix="brick-cp-backup-", dir=args.staging) as staging:
            snap = Path(staging) / "snapshot"
            snap.mkdir(mode=0o700)
            rows = snapshot_db(args.root / SERVER_DIR.relative_to("/") / "db/state.db", snap / "state.db")
            keys = export_sealing_keys(snap / "sealed-secrets-keys.json", args.kubectl.split())
            manifest = "\n".join([
                f"host: {host}",
                f"created: {stamp}",
                f"datastore rows (kine): {rows}",
                f"sealing keys exported: {keys}",
                "missing optional paths: " + (", ".join(map(str, absent)) or "none"),
                "restore: brick-cicd-config README, 'The control plane's backup'",
            ]) + "\n"
            write_archive(out, encrypt, paths, args.root, snap, manifest)
        deleted = prune(args.dest, args.keep)
        ok = True
        write_metrics(args.textfile_dir, METRIC_PREFIX, {
            "last_success_timestamp_seconds": time.time(),
            "size_bytes": out.stat().st_size,
            "datastore_rows": rows,
            "sealing_keys": keys,
            "duration_seconds": time.time() - started,
        })
        print(f"{out} ({out.stat().st_size} bytes, {rows} rows, {keys} sealing keys); pruned {len(deleted)}")
    except Exception as err:  # noqa: BLE001 - reported, then the unit fails
        out.unlink(missing_ok=True)
        print(f"backup failed: {err}", file=sys.stderr)
    finally:
        write_metrics(args.textfile_dir, f"{METRIC_PREFIX}_run", {
            "last_run_timestamp_seconds": started, "last_run_success": int(ok)})
    if not ok:
        return 1

    if not args.remote:
        return 0
    try:
        push(out, args.remote, args.ssh_key)
    except (OSError, subprocess.SubprocessError) as err:
        print(f"offsite copy failed (the local one is kept): {err}", file=sys.stderr)
        return 1
    write_metrics(args.textfile_dir, f"{METRIC_PREFIX}_offsite",
                  {"offsite_last_success_timestamp_seconds": time.time()})
    print(f"copied to {args.remote}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

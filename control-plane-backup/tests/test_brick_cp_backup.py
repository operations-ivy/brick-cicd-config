"""control-plane-backup/brick_cp_backup.py against a fake root (stdlib unittest; `cat` stands in for age)."""

import io
import json
import shutil
import socket
import sqlite3
import stat
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import brick_cp_backup as cp

SERVER = "var/lib/rancher/k3s/server"


def make_db(path: Path, rows: int) -> None:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE kine (id INTEGER PRIMARY KEY, name TEXT, value BLOB)")
    con.executemany("INSERT INTO kine (name, value) VALUES (?, ?)",
                    [(f"/registry/x/{i}", b"v") for i in range(rows)])
    con.commit()
    con.close()


def fake_kubectl(tmp: Path, items: list[dict] | None, fail: bool = False) -> str:
    """A kubectl stand-in printing a secrets List (or failing)."""
    script = tmp / "kubectl"
    body = "exit 3" if fail else f"cat <<'EOF'\n{json.dumps({'items': items or []})}\nEOF"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return str(script)


class Run(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / "root"
        server = self.root / SERVER
        (server / "db").mkdir(parents=True)
        (server / "tls").mkdir()
        (server / "tls/server-ca.crt").write_text("ca")
        (server / "token").write_text("t")
        make_db(server / "db/state.db", rows=25)
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(str(server / "kine.sock"))
        self.addCleanup(sock.close)
        (self.root / "etc/rancher/k3s").mkdir(parents=True)
        (self.root / "etc/rancher/k3s/config.yaml").write_text("node-ip: 10.77.0.20\n")
        (self.root / "etc/ssh").mkdir()
        (self.root / "etc/ssh/ssh_host_ed25519_key").write_text("k")
        (self.root / "etc/ssh/sshd_config").write_text("not a host key")
        (self.root / "etc/fstab").write_text("fstab")
        for d in ("dest", "textfile", "staging"):
            (self.tmp / d).mkdir()
        self.key = {"metadata": {"name": "sealed-secrets-keyabc", "namespace": "sealed-secrets",
                                 "uid": "u", "resourceVersion": "9"}, "data": {"tls.key": "x"}}

    def run_backup(self, *extra: str, kubectl: str | None = None) -> tuple[int, str]:
        argv = ["--root", str(self.root), "--dest", str(self.tmp / "dest"),
                "--textfile-dir", str(self.tmp / "textfile"), "--staging", str(self.tmp / "staging"),
                "--encrypt", "cat", "--kubectl", kubectl or fake_kubectl(self.tmp, [self.key]), *extra]
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cp.main(argv)
        return code, err.getvalue()

    def archives(self) -> list[Path]:
        return sorted((self.tmp / "dest").glob("*" + cp.SUFFIX))

    def metrics(self, name: str) -> dict[str, float]:
        lines = (self.tmp / "textfile" / f"{name}.prom").read_text().splitlines()
        return {k: float(v) for k, v in (ln.split() for ln in lines if not ln.startswith("#"))}

    def test_archive_contents(self):
        code, err = self.run_backup()
        self.assertEqual(code, 0, err)
        (archive,) = self.archives()
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        with tarfile.open(archive, "r:gz") as tar:
            names = set(tar.getnames())
            manifest = tar.extractfile("MANIFEST.txt").read().decode()
            keys = json.load(tar.extractfile("snapshot/sealed-secrets-keys.json"))
            tar.extract("snapshot/state.db", self.tmp / "out", filter="data")
        self.assertIn(f"files/{SERVER}/tls/server-ca.crt", names)
        self.assertIn(f"files/{SERVER}/token", names)
        self.assertIn("files/etc/rancher/k3s/config.yaml", names)
        self.assertIn("files/etc/ssh/ssh_host_ed25519_key", names)
        self.assertNotIn("files/etc/ssh/sshd_config", names)
        self.assertIn("files/etc/fstab", names)
        self.assertFalse([n for n in names if n.startswith(f"files/{SERVER}/db")], names)
        self.assertNotIn(f"files/{SERVER}/kine.sock", names)
        self.assertIn("datastore rows (kine): 25", manifest)
        self.assertIn("sealing keys exported: 1", manifest)
        self.assertIn("/boot/firmware/config.txt", manifest)  # missing, noted
        self.assertEqual(keys["kind"], "List")
        self.assertNotIn("uid", keys["items"][0]["metadata"])
        con = sqlite3.connect(self.tmp / "out/snapshot/state.db")
        self.assertEqual(con.execute("SELECT count(*) FROM kine").fetchone(), (25,))
        self.assertEqual(con.execute("PRAGMA journal_mode").fetchone(), ("delete",))
        con.close()
        m = self.metrics("brick_cp_backup")
        self.assertEqual(m["brick_cp_backup_datastore_rows"], 25)
        self.assertEqual(m["brick_cp_backup_sealing_keys"], 1)
        self.assertEqual(self.metrics("brick_cp_backup_run")["brick_cp_backup_last_run_success"], 1)
        self.assertEqual(list((self.tmp / "staging").iterdir()), [])  # staging cleaned up
        for prom in (self.tmp / "textfile").iterdir():
            self.assertEqual(stat.S_IMODE(prom.stat().st_mode), 0o644, prom.name)

    def test_snapshot_includes_uncheckpointed_wal(self):
        db = self.root / SERVER / "db/state.db"
        writer = sqlite3.connect(db)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO kine (name, value) VALUES ('/registry/late', 'v')")
        writer.commit()  # held open: the row is only in the WAL
        self.addCleanup(writer.close)
        self.assertEqual(cp.snapshot_db(db, self.tmp / "copy.db"), 26)

    def test_api_down_still_backs_up(self):
        code, err = self.run_backup(kubectl=fake_kubectl(self.tmp, None, fail=True))
        self.assertEqual(code, 0, err)
        self.assertIn("sealing keys not exported", err)
        self.assertEqual(self.metrics("brick_cp_backup")["brick_cp_backup_sealing_keys"], 0)

    def test_corrupt_db_fails_and_leaves_nothing(self):
        db = self.root / SERVER / "db/state.db"
        for p in db.parent.iterdir():
            p.unlink()
        db.write_bytes(b"not a database" * 100)
        code, err = self.run_backup()
        self.assertEqual(code, 1)
        self.assertIn("backup failed", err)
        self.assertEqual(self.archives(), [])
        self.assertFalse((self.tmp / "textfile/brick_cp_backup.prom").exists())
        self.assertEqual(self.metrics("brick_cp_backup_run")["brick_cp_backup_last_run_success"], 0)

    def test_missing_required_path_fails(self):
        (self.root / "etc/rancher/k3s/config.yaml").unlink()
        (self.root / "etc/rancher/k3s").rmdir()
        code, err = self.run_backup()
        self.assertEqual(code, 1)
        self.assertIn("required paths missing: /etc/rancher/k3s", err)

    def test_encrypt_failure_removes_partial(self):
        code, err = self.run_backup("--encrypt", "false")
        self.assertEqual(code, 1)
        self.assertIn("false exited 1", err)
        self.assertEqual(self.archives(), [])

    def test_offsite_failure_keeps_local_and_fails(self):
        code, err = self.run_backup("--remote", str(self.tmp / "no/such/dir") + "/")
        self.assertEqual(code, 1)
        self.assertIn("offsite copy failed", err)
        self.assertEqual(len(self.archives()), 1)
        self.assertFalse((self.tmp / "textfile/brick_cp_backup_offsite.prom").exists())

    # Jenkins' test pod has no rsync; the hosts and the laptop do.
    @unittest.skipUnless(shutil.which("rsync"), "rsync isn't installed")
    def test_offsite_copy(self):
        remote = self.tmp / "remote"
        remote.mkdir()
        # rsync to a local path stands in for the SSH push.
        code, err = self.run_backup("--remote", str(remote) + "/")
        self.assertEqual(code, 0, err)
        self.assertEqual([p.name for p in remote.iterdir()], [self.archives()[0].name])
        self.assertIn("brick_cp_backup_offsite_last_success_timestamp_seconds",
                      self.metrics("brick_cp_backup_offsite"))


class Metrics(unittest.TestCase):
    def test_timestamps_keep_full_precision(self):
        d = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cp.write_metrics(d, "m", {"t": 1796594123.25, "n": 3949})
        self.assertIn("brick_cp_backup_t 1796594123.25\n", (d / "m.prom").read_text())
        self.assertIn("brick_cp_backup_n 3949\n", (d / "m.prom").read_text())


class Prune(unittest.TestCase):
    def test_keeps_newest_by_name(self):
        dest = Path(self.enterContext(tempfile.TemporaryDirectory()))
        names = [f"h-k3s-2026120{d}T034000Z{cp.SUFFIX}" for d in range(1, 10)]
        for n in names:
            (dest / n).write_text("x")
        (dest / "notes.txt").write_text("kept")
        deleted = cp.prune(dest, 3)
        self.assertEqual(sorted(p.name for p in deleted), names[:6])
        self.assertEqual(sorted(p.name for p in dest.iterdir()), sorted([*names[6:], "notes.txt"]))


if __name__ == "__main__":
    unittest.main()

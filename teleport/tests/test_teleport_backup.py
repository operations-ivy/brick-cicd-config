"""teleport_backup.py's local half, against real SQLite files and `cat` for age."""

import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import teleport_backup as backup  # noqa: E402


class Backup(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        self.data = self.tmp / "data"
        for name in backup.DATABASES:
            (self.data / name).parent.mkdir(parents=True)
            with closing(sqlite3.connect(self.data / name)) as db, db:
                db.execute("CREATE TABLE kv (key TEXT)")
                db.execute("INSERT INTO kv VALUES (?)", (name,))
        (self.data / "host_uuid").write_text("uuid")
        self.config = self.tmp / "teleport.yaml"
        self.config.write_text("version: v3\n")
        self.staging = self.tmp / "staging"
        self.staging.mkdir()

    def test_an_archive_holds_everything_a_restore_needs(self) -> None:
        backup.stage(self.data, self.config, self.staging)
        archive = self.tmp / "teleport-1.tar.gz.age"
        backup.seal(self.staging, archive, ["cat"])
        with tarfile.open(archive) as tar:
            tar.extractall(self.tmp / "out", filter="data")
        restored = self.tmp / "out/teleport"
        for name in backup.DATABASES:
            with closing(sqlite3.connect(restored / name)) as db:
                self.assertEqual(db.execute("SELECT key FROM kv").fetchall(), [(name,)])
        self.assertEqual((restored / "host_uuid").read_text(), "uuid")
        self.assertEqual((restored / "teleport.yaml").read_text(), "version: v3\n")

    def test_a_failed_encryption_leaves_no_archive(self) -> None:
        archive = self.tmp / "teleport-1.tar.gz.age"
        with self.assertRaises(RuntimeError):
            backup.seal(self.staging, archive, ["false"])
        self.assertEqual(list(self.tmp.glob("teleport-*")), [])

    def test_the_certificate_date_is_utc(self) -> None:
        cert = self.tmp / "cert.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                        "-keyout", str(self.tmp / "key.pem"), "-out", str(cert), "-subj", "/CN=test",
                        "-not_before", "20260101000000Z", "-not_after", "20260701120000Z"],
                       check=True, capture_output=True)
        self.assertEqual(backup.cert_expiry(cert), datetime(2026, 7, 1, 12, tzinfo=UTC).timestamp())

    def test_prune_keeps_the_newest(self) -> None:
        for day in range(1, 6):
            (self.tmp / f"teleport-2026010{day}T000000Z.tar.gz.age").touch()
        (self.tmp / "unrelated").touch()
        backup.prune(self.tmp, 2)
        self.assertEqual([path.name[:17] for path in sorted(self.tmp.glob("teleport-*.age"))],
                         ["teleport-20260104", "teleport-20260105"])
        self.assertTrue((self.tmp / "unrelated").exists())


if __name__ == "__main__":
    unittest.main()

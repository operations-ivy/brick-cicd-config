"""brick-ssh-open, run for real against a fake systemctl that logs its calls."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "brick-ssh-open"


class SshOpen(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.bin = Path(scratch.name)
        self.log = self.bin / "log"
        self.log.touch()

    def run_open(self, *args: str, enabled: bool, timer_works: bool = True) -> subprocess.CompletedProcess[str]:
        fakes = {
            "systemctl": f'echo "systemctl $*" >>"{self.log}"\n[ "$1" != is-enabled ] || exit {0 if enabled else 1}\n',
            "systemd-run": f'echo "systemd-run $*" >>"{self.log}"\nexit {0 if timer_works else 1}\n',
            "logger": "exit 0\n",
        }
        for name, body in fakes.items():
            fake = self.bin / name
            fake.write_text("#!/bin/sh\n" + body)
            fake.chmod(0o755)
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}"}
        return subprocess.run(["sh", str(SCRIPT), *args], env=env, capture_output=True, text=True)

    def test_leaves_an_always_on_host_alone(self) -> None:
        result = self.run_open(enabled=True)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("stop", self.log.read_text())
        self.assertNotIn("systemd-run", self.log.read_text())

    def test_sets_the_close_before_opening(self) -> None:
        self.assertEqual(self.run_open("15", enabled=False).returncode, 0)
        calls = self.log.read_text()
        self.assertIn("--on-active=15m", calls)
        self.assertLess(calls.index("systemd-run"), calls.index("systemctl start ssh.service"))

    def test_stays_shut_without_a_close_timer(self) -> None:
        self.assertNotEqual(self.run_open(enabled=False, timer_works=False).returncode, 0)
        self.assertNotIn("start ssh.service", self.log.read_text())

    def test_refuses_bad_times(self) -> None:
        for minutes in ("0", "-5", "481", "99999999999999999999", "1h", "5;id"):
            with self.subTest(minutes=minutes):
                self.assertEqual(self.run_open(minutes, enabled=False).returncode, 2)
        self.assertEqual(self.log.read_text(), "")


if __name__ == "__main__":
    unittest.main()

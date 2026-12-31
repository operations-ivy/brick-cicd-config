"""necromancer.py: who may run what, with real keys, and what the report says."""

import json
import re
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "host"))
import necromancer  # noqa: E402


class Commands(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        self.sticks = self.tmp / "sticks"
        self.sticks.mkdir()
        self.enrolled, self.stranger = self.new_key("enrolled"), self.new_key("stranger")
        subprocess.run(["openssl", "pkey", "-in", self.enrolled, "-pubout", "-out", self.sticks / "stick-1.pem"], check=True)
        self.guard = necromancer.Guard("host-1", self.sticks)

    def new_key(self, name: str) -> Path:
        path = self.tmp / f"{name}.key"
        subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", path],
                       check=True, capture_output=True)
        return path

    def request(self, nonce: str, command: str = "open-ssh", host: str = "host-1", key: Path | None = None) -> dict[str, object]:
        signature = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key or self.enrolled],
                                   input=f"necromancer|{host}|{nonce}|{command}".encode(), check=True, capture_output=True).stdout
        return {"type": "command", "command": command, "nonce": nonce, "signature": signature.hex()}

    def allowed(self, request: dict[str, object]) -> bool:
        return self.guard.allow(request)[0] is not None

    def test_an_enrolled_stick_may(self) -> None:
        argv, stick = self.guard.allow(self.request(self.guard.fresh_nonce()))
        self.assertEqual((argv, stick), (necromancer.COMMANDS["open-ssh"], "stick-1"))

    def test_a_request_works_once(self) -> None:
        request = self.request(self.guard.fresh_nonce())
        self.assertTrue(self.allowed(request))
        self.assertFalse(self.allowed(request))

    def test_an_old_nonce_expires(self) -> None:
        request = self.request(self.guard.fresh_nonce())
        self.guard.fresh_nonce()
        self.guard.fresh_nonce()
        self.assertFalse(self.allowed(request))

    def test_refusals(self) -> None:
        cases = {
            "a stick nobody enrolled": lambda nonce: self.request(nonce, key=self.stranger),
            "a signature for another host": lambda nonce: self.request(nonce, host="host-2"),
            "another command's signature": lambda nonce: {**self.request(nonce, "restart-teleport"), "command": "reboot"},
            "a command not on the list": lambda nonce: self.request(nonce, "rm -rf /"),
            "a nonce that was never sent": lambda _: self.request("0" * 32),
            "no signature": lambda nonce: {"type": "command", "command": "open-ssh", "nonce": nonce},
            "a signature that isn't hex": lambda nonce: {**self.request(nonce), "signature": "zz"},
        }
        for name, make in cases.items():
            with self.subTest(name):
                self.assertFalse(self.allowed(make(self.guard.fresh_nonce())))


class Report(unittest.TestCase):
    def test_remount_ro_is_not_read_only(self) -> None:
        self.assertFalse(necromancer.root_is_read_only("/dev/sda2 / ext4 rw,relatime,errors=remount-ro 0 0\n/dev/loop0 /snap squashfs ro 0 0\n"))
        self.assertTrue(necromancer.root_is_read_only("/dev/sda2 / ext4 ro,relatime 0 0\n"))

    def test_secrets_are_masked(self) -> None:
        for line in ("login password=hunter2 failed", 'api_key: "hunter2 x"', "Authorization: Bearer hunter2"):
            with self.subTest(line):
                self.assertNotIn("hunter2", necromancer.SECRETISH.sub(r"\1<hidden>", line))

    def test_it_fits_the_stick(self) -> None:
        report = necromancer.make_report("host-1", "00")
        for page in report["pages"]:
            self.assertLessEqual(len(page["rows"]), necromancer.ROWS)
            for row in page["rows"]:
                self.assertLessEqual(len(row["text"]), necromancer.COLUMNS)
                self.assertTrue(row["text"].isascii())
                self.assertLessEqual(set(row), {"text", "level", "icon", "mark", "fill"})
                if "fill" in row:
                    self.assertTrue(0 <= row["fill"] <= 100)
        self.assertLess(len(json.dumps(report)), 30000)  # the firmware drops longer lines

    def test_fill_is_clamped_and_optional(self) -> None:
        self.assertEqual(necromancer.Row("x", fill=250).for_screen()["fill"], 100)
        self.assertEqual(necromancer.Row("x", fill=-5).for_screen()["fill"], 0)
        self.assertNotIn("fill", necromancer.Row("x").for_screen())

    def test_the_stick_has_every_icon(self) -> None:
        drawn = set(re.findall(r'^    \{"(\w+)"', (Path(__file__).parent.parent / "firmware/src/icons.h").read_text(), re.MULTILINE))
        rows = [row for page in necromancer.make_report("host-1", "00")["pages"] for row in page["rows"]]
        used = {name for row in rows for name in (row["icon"], row["mark"]) if name}
        self.assertLessEqual(used | {"wifi", "cable", "power", "yes", "no"}, drawn)

    def test_the_full_text_keeps_the_words(self) -> None:
        report = necromancer.make_report("host-1", "00")
        self.assertIn("memory ", report["text"])
        self.assertNotIn("memory", " ".join(row["text"] for row in report["pages"][0]["rows"]))

    def test_a_broken_check_leaves_the_rest(self) -> None:
        def broken() -> necromancer.Page:
            raise OSError("disk gone")
        broken.__name__ = "health"
        with mock.patch.object(necromancer, "health", broken):
            report = necromancer.make_report("host-1", "00")
        self.assertEqual(report["level"], "bad")
        self.assertEqual([page["title"] for page in report["pages"]], ["Health", "Services", "Network", "Last errors"])

    def test_not_being_able_to_look_is_not_all_clear(self) -> None:
        with mock.patch.object(necromancer, "output", return_value=None):
            report = necromancer.make_report("host-1", "00")
        self.assertNotIn("none since boot", report["text"])
        self.assertNotIn("no failed units", report["text"])
        self.assertEqual(report["level"], "bad")


class Logs(unittest.TestCase):
    class Stub:
        def __init__(self, replies: list[dict[str, object]]) -> None:
            self.sent: list[dict[str, object]] = []
            self.replies = replies

        def send(self, message: dict[str, object]) -> None:
            self.sent.append(message)

        def messages(self, seconds: float) -> Iterator[dict[str, object]]:
            yield from self.replies
            raise OSError("stop")

    def logs(self, port: "Logs.Stub") -> list[str]:
        return [message["text"] for message in port.sent if message.get("type") == "log"]

    def test_it_logs_that_it_started_read_only(self) -> None:
        port = self.Stub([])
        with self.assertRaises(OSError):
            necromancer.serve(port, necromancer.Guard("host-1", Path("/nope")), rescue=False, dry_run=False)
        self.assertTrue(any("read-only" in line for line in self.logs(port)))

    def test_read_only_refuses_a_command(self) -> None:
        port = self.Stub([{"type": "command", "command": "reboot"}])
        with mock.patch.object(necromancer, "run_rescue") as run, self.assertRaises(OSError):
            necromancer.serve(port, necromancer.Guard("host-1", Path("/nope")), rescue=False, dry_run=False)
        run.assert_not_called()
        self.assertIn("only reads", " ".join(str(message.get("text", "")) for message in port.sent))

    def test_a_rescue_outcome_is_logged(self) -> None:
        port = self.Stub([{"type": "command", "command": "reboot", "nonce": "x", "signature": "00"}])
        with self.assertRaises(OSError):
            necromancer.serve(port, necromancer.Guard("host-1", Path("/nope")), rescue=True, dry_run=True)
        self.assertIn("reboot: Refused: that request is too old. Try again.", self.logs(port))


class RunsSafely(unittest.TestCase):
    def test_find_port_prefers_the_stable_name(self) -> None:
        with mock.patch.object(necromancer.glob, "glob", side_effect=[["/dev/serial/by-id/usb-Espressif_USB_JTAG-x"], ["/dev/ttyACM0"]]):
            self.assertEqual(necromancer.find_port(), "/dev/serial/by-id/usb-Espressif_USB_JTAG-x")

    def test_no_stick_is_a_clean_failure_not_a_crash(self) -> None:
        with mock.patch.object(necromancer, "find_port", return_value=None):
            self.assertEqual(necromancer.main([]), 1)


if __name__ == "__main__":
    unittest.main()

"""jenkins/bin/flash-torgo-bubble, run for real with ssh replaced: it sends
torgo a request jenkins-gate allows, with the image itself on stdin."""

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from functional.helpers import ROOT, fake_commands, jenkins_gate as gate

SCRIPT = ROOT / "jenkins/bin/flash-torgo-bubble"


class FlashTorgoBubble(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sent, self.words = self.tmp / "sent.bin", self.tmp / "words"
        # ssh <host> <words...>: note them and what came on stdin.
        self.path = fake_commands(self.tmp / "bin", {
            "ssh": f'printf "%s\\n" "$@" > {self.words}; cat > {self.sent}\n',
        })

    def flash(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True,
                              env={**os.environ, "PATH": self.path, "JENKINS_HOME": ""})

    def test_the_image_goes_on_stdin_with_a_request_the_gate_allows(self):
        image = self.tmp / "torgo-bubble.bin"
        image.write_bytes(b"\xe9" + bytes(range(256)) * 3)
        result = self.flash(str(image))
        self.assertEqual(result.returncode, 0, result.stderr)
        host, *words = self.words.read_text().splitlines()
        self.assertEqual(host, "torgo")
        digest = hashlib.sha256(image.read_bytes()).hexdigest()
        self.assertEqual(words, ["jenkins-gate", "flash-bubble", digest, str(image.stat().st_size)])
        self.assertTrue(callable(gate.plan(words)))
        self.assertEqual(self.sent.read_bytes(), image.read_bytes())

    def test_no_image_sends_nothing(self):
        for args in ((), (str(self.tmp / "missing.bin"),)):
            with self.subTest(args=args):
                self.assertEqual(self.flash(*args).returncode, 2)
                self.assertFalse(self.words.exists())


if __name__ == "__main__":
    unittest.main()

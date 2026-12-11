"""The shutter against a fake systemctl and rpicam-still, over real HTTP."""

import importlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent

FAKE_SYSTEMCTL = """#!/bin/sh
# systemctl [is-active -q] VERB UNIT: logs the call, keeps the unit's state in a file.
echo "$*" >> "$STATE_DIR/systemctl.log"
case "$1" in
    stop) echo inactive > "$STATE_DIR/unit" ;;
    start) echo active > "$STATE_DIR/unit" ;;
    is-active) [ "$(cat "$STATE_DIR/unit" 2>/dev/null)" = active ] ;;
esac
"""

FAKE_RPICAM = """#!/bin/sh
# rpicam-still ... -o FILE: logs the call and writes a tiny file.
echo "$*" >> "$STATE_DIR/rpicam.log"
[ -n "$FAIL" ] && exit 1
while [ $# -gt 0 ]; do
    if [ "$1" = -o ]; then printf 'jpeg' > "$2"; fi
    shift
done
"""


class ShutterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for name, text in (("systemctl", FAKE_SYSTEMCTL), ("rpicam-still", FAKE_RPICAM)):
            path = self.tmp / name
            path.write_text(text)
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        (self.tmp / "unit").write_text("active\n")
        self.env = {
            "STATE_DIR": str(self.tmp),
            "SHUTTER_SYSTEMCTL": str(self.tmp / "systemctl"),
            "SHUTTER_RPICAM": str(self.tmp / "rpicam-still"),
            "SHUTTER_DIR": str(self.tmp / "shots"),
        }
        self.saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        sys.path.insert(0, str(HERE))
        self.mod = importlib.reload(importlib.import_module("shutter"))
        self.server = self.mod.serve(port=0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        sys.path.remove(str(HERE))
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def call(self, method, path):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read()
                return resp.status, (json.loads(body) if resp.headers["Content-Type"] == "application/json" else body)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def systemctl_calls(self):
        log = self.tmp / "systemctl.log"
        return log.read_text().splitlines() if log.exists() else []

    def test_no_shot_without_a_hold(self):
        # The live view owns the camera unless the photographer holds it.
        status, body = self.call("POST", "/shoot")
        self.assertEqual(status, 409)
        self.assertFalse((self.tmp / "rpicam.log").exists())

    def test_a_window_holds_shoots_downloads_and_releases(self):
        status, body = self.call("POST", "/hold?minutes=35")
        self.assertEqual(status, 200)
        self.assertEqual(self.systemctl_calls(), ["stop mediamtx.service"])
        self.assertFalse(self.call("GET", "/status")[1]["streaming"])

        status, shot = self.call("POST", "/shoot")
        self.assertEqual(status, 200)
        # The default: a bracket and two more at 0 to average away the grain.
        self.assertEqual(shot["files"], ["0-ev-2.jpg", "1-ev+0.jpg", "2-ev+2.jpg", "3-ev+0.jpg", "4-ev+0.jpg"])
        rpicam = (self.tmp / "rpicam.log").read_text().splitlines()
        self.assertEqual(len(rpicam), 5)
        self.assertIn("--awb daylight", rpicam[0])  # sunsets keep their colour
        self.assertIn("--width 2592 --height 1944", rpicam[0])  # the full sensor
        self.assertIn("--ev -2", rpicam[0])

        self.assertEqual(self.call("GET", "/status")[1]["shots"], [shot["shot"]])
        status, data = self.call("GET", f"/shots/{shot['shot']}/1-ev+0.jpg")
        self.assertEqual((status, data), (200, b"jpeg"))
        self.assertEqual(self.call("DELETE", f"/shots/{shot['shot']}")[0], 200)
        self.assertEqual(self.call("GET", "/status")[1]["shots"], [])

        self.assertEqual(self.call("DELETE", "/hold")[0], 200)
        self.assertEqual(self.systemctl_calls()[-1], "start mediamtx.service")
        self.assertTrue(self.call("GET", "/status")[1]["streaming"])

    def test_a_hold_runs_out_by_itself(self):
        # A photographer that dies mid-window doesn't keep the live view off.
        self.call("POST", "/hold?minutes=35")
        shutter = self.server.RequestHandlerClass.shutter
        shutter.hold_until = time.time() - 1
        shutter.expire()
        self.assertEqual(self.systemctl_calls()[-1], "start mediamtx.service")
        self.assertIsNone(self.call("GET", "/status")[1]["hold_until"])

    def test_a_hold_is_capped_at_an_hour(self):
        _, body = self.call("POST", "/hold?minutes=600")
        shutter = self.server.RequestHandlerClass.shutter
        self.assertLessEqual(shutter.hold_until - time.time(), 3600)

    def test_bad_exposures_are_refused(self):
        self.call("POST", "/hold")
        for ev in ("", "9", "a,b", "-1,0,1,2,3,4"):
            with self.subTest(ev=ev):
                self.assertEqual(self.call("POST", f"/shoot?ev={ev}")[0], 400)

    def test_a_camera_failure_is_an_error_not_a_crash(self):
        self.call("POST", "/hold")
        os.environ["FAIL"] = "1"
        try:
            status, body = self.call("POST", "/shoot")
        finally:
            del os.environ["FAIL"]
        self.assertEqual(status, 500)
        self.assertEqual(self.call("POST", "/shoot")[0], 200)  # the lock was let go

    def test_paths_stay_inside_the_shots(self):
        for path in ("/shots/..%2F..%2Fetc/passwd", "/shots/20261210T120000Z/..%2F0-ev+0.jpg",
                     "/shots/20261210T120000Z/notes.txt"):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path)[0], 404)

    def test_parse_evs(self):
        self.assertEqual(self.mod.parse_evs("-2,0,2"), [-2.0, 0.0, 2.0])
        self.assertEqual(self.mod.parse_evs("0.5"), [0.5])


if __name__ == "__main__":
    unittest.main()

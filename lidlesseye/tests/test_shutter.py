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
from unittest import mock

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

FAKE_RPICAM = f"""#!{sys.executable}
# rpicam-still ... -o FILE: logs the call and writes the file: a tiny JPEG
# stand-in, or for a YUV probe a frame whose brightness follows the light the
# way the real camera's does: 100 at SCENE_LIGHT, the light the scene needs
# (shutter us x gain), clipped at 255. Its curve is written out here on
# purpose, not taken from shutter.py: the meter must cope with the camera,
# not with its own model of it.
import os, sys
args = sys.argv[1:]
with open(os.path.join(os.environ["STATE_DIR"], "rpicam.log"), "a") as log:
    log.write(" ".join(args) + "\\n")
if os.environ.get("FAIL"):
    sys.exit(1)
opt = lambda name: args[args.index(name) + 1]
if "yuv420" in args:
    light = float(opt("--shutter")) * float(opt("--gain"))
    y = min(255, round(100 * (light / float(os.environ.get("SCENE_LIGHT", "2000"))) ** (1 / 2.2)))
    w, h = int(opt("--width")), int(opt("--height"))
    data = bytes([y]) * (w * h) + bytes([128]) * (w * h // 2)
else:
    data = b"jpeg"
with open(opt("-o"), "wb") as f:
    f.write(data)
"""


class ShutterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, text in (("systemctl", FAKE_SYSTEMCTL), ("rpicam-still", FAKE_RPICAM)):
            path = self.tmp / name
            path.write_text(text)
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        (self.tmp / "unit").write_text("active\n")
        self.enterContext(mock.patch.dict(os.environ, {
            "STATE_DIR": str(self.tmp),
            "SHUTTER_SYSTEMCTL": str(self.tmp / "systemctl"),
            "SHUTTER_SYSTEMCTL_READ": str(self.tmp / "systemctl"),
            "SHUTTER_RPICAM": str(self.tmp / "rpicam-still"),
            "SHUTTER_DIR": str(self.tmp / "shots"),
        }))
        self.enterContext(mock.patch.object(sys, "path", [str(HERE), *sys.path]))
        # The settings are read at import: reload under this test's.
        self.mod = importlib.reload(importlib.import_module("shutter"))
        self.server = self.mod.serve(port=0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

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
        self.assertIn("no hold", body["error"])
        self.assertFalse((self.tmp / "rpicam.log").exists())

    def test_a_window_holds_shoots_downloads_and_releases(self):
        self.assertEqual(self.call("POST", "/hold?minutes=35")[0], 200)
        self.assertEqual(self.systemctl_calls(), ["stop mediamtx.service"])
        self.assertFalse(self.call("GET", "/status")[1]["streaming"])

        status, shot = self.call("POST", "/shoot")
        self.assertEqual(status, 200)
        # The default: a bracket and two more at 0 to average away the grain.
        self.assertEqual(shot["files"], ["0-ev-2.jpg", "1-ev+0.jpg", "2-ev+2.jpg", "3-ev+0.jpg", "4-ev+0.jpg"])
        rpicam = (self.tmp / "rpicam.log").read_text().splitlines()
        probes = [line for line in rpicam if "yuv420" in line]
        stills = [line for line in rpicam if "yuv420" not in line]
        # Metered first (probes), then the five stills, all set by hand.
        self.assertEqual(rpicam[:len(probes)], probes)
        self.assertEqual(len(stills), 5)
        self.assertEqual(shot["metered"]["probes"], len(probes))
        self.assertLessEqual(abs(shot["metered"]["mean_y"] - 100), 15)
        for line in stills:
            self.assertIn("--shutter", line)
            self.assertIn("--awb daylight", line)  # sunsets keep their colour
            self.assertIn("--width 2592 --height 1944", line)  # the full sensor
        for line in probes:
            self.assertIn("--mode 2592:1944:10:P", line)  # the stills' sensitivity
        # The probe frames don't linger in the shot.
        self.assertEqual(sorted(p.name for p in (self.tmp / "shots" / shot["shot"]).iterdir()), shot["files"])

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
        self.call("POST", "/hold?minutes=600")
        shutter = self.server.RequestHandlerClass.shutter
        self.assertLessEqual(shutter.hold_until - time.time(), 3600)

    def test_bad_exposures_are_refused(self):
        self.call("POST", "/hold")
        for ev in ("", "9", "a,b", "-1,0,1,2,3,4", "-5,0"):
            with self.subTest(ev=ev):
                self.assertEqual(self.call("POST", f"/shoot?ev={ev}")[0], 400)

    def test_a_camera_failure_is_an_error_not_a_crash(self):
        self.call("POST", "/hold")
        with mock.patch.dict(os.environ, FAIL="1"):
            self.assertEqual(self.call("POST", "/shoot")[0], 500)
        self.assertEqual(self.call("POST", "/shoot")[0], 200)  # the lock was let go

    def test_paths_stay_inside_the_shots(self):
        for path in ("/shots/..%2F..%2Fetc/passwd", "/shots/20261210T120000Z/..%2F0-ev+0.jpg",
                     "/shots/20261210T120000Z/notes.txt"):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path)[0], 404)

    def test_only_the_lan_and_the_cluster_get_in(self):
        handler = self.server.RequestHandlerClass
        for host, allowed in (("192.168.1.165", True), ("10.42.3.7", True), ("127.0.0.1", True),
                              ("::ffff:192.168.1.20", True), ("192.168.2.5", False), ("8.8.8.8", False)):
            with self.subTest(host=host):
                request = handler.__new__(handler)
                request.client_address = (host, 1234)
                self.assertIs(request.allowed(), allowed)

    def meter_in(self, scene_light, last=None):
        shutter = self.mod.Shutter()
        shutter.last_light = last
        (self.tmp / "rpicam.log").unlink(missing_ok=True)
        with mock.patch.dict(os.environ, SCENE_LIGHT=str(scene_light)):
            return shutter.meter(self.tmp / "probe.yuv"), shutter

    def test_the_meter_finds_the_light(self):
        # Daylight to deep dusk: from the first guess, a few probes at most.
        for scene in (1_000, 2_000, 60_000, 1_500_000):
            with self.subTest(scene=scene):
                reading, _ = self.meter_in(scene)
                self.assertLessEqual(reading.probes, self.mod.MAX_PROBES)
                self.assertLessEqual(abs(reading.mean_y - 100), 15)
                self.assertAlmostEqual(reading.light / scene, 1, delta=0.4)

    def test_the_meter_starts_from_the_last_reading(self):
        # A minute later the light has hardly moved: one probe.
        reading, shutter = self.meter_in(2_100, last=(time.time() - 60, 2_000.0))
        self.assertEqual(reading.probes, 1)
        self.assertEqual(shutter.last_light[1], 2_000.0)
        # An old reading (yesterday's) isn't a guess worth starting from.
        reading, _ = self.meter_in(2_100, last=(time.time() - 86_400, 1_000_000.0))
        self.assertGreater(reading.probes, 1)

    def test_the_meter_stops_at_the_cameras_limits(self):
        # Darker than 0.5 s at 16x can reach: from the last reading (already
        # at the most light there is), one probe and it stops.
        top = self.mod.LIGHT_RANGE[1]
        reading, _ = self.meter_in(1e9, last=(time.time() - 60, top))
        self.assertEqual((reading.light, reading.probes), (top, 1))

    def test_correct(self):
        # Too bright: less light, but never past 16x a step; black: exactly 16x more.
        self.assertTrue(10_000 / 16 <= self.mod.correct(10_000, 255) < self.mod.correct(10_000, 150) < 10_000)
        self.assertEqual(self.mod.correct(10_000, 0), 160_000)
        self.assertEqual(self.mod.correct(10_000, 100), 10_000)
        self.assertEqual(self.mod.correct(150, 255), 100)  # never under the floor

    def test_mean_luma(self):
        self.assertEqual(self.mod.mean_luma(bytes([10, 20, 30, 40]) + b"\x80\x80", 2, 2), 25)
        with self.assertRaises(ValueError):
            self.mod.mean_luma(b"\x00", 2, 2)

    def test_the_bracket_prefers_a_longer_shutter_to_more_gain(self):
        dusk = 133_164 * 8.0  # a meter reading: shutter us x gain
        # +2 at dusk: 4x the light, the shutter capped at 0.5 s, the rest gain.
        shutter, gain = self.mod.bracket(dusk, 2)
        self.assertEqual(shutter, 500_000)
        self.assertAlmostEqual(gain, 133_164 * 8 * 4 / 500_000, places=3)
        # 0: the same light, the shutter at its cap, the rest gain.
        self.assertEqual(self.mod.bracket(dusk, 0), (500_000, 133_164 * 8 / 500_000))
        # Daylight (2 ms at 1x): -2 is a quarter of the shutter, gain 1.
        self.assertEqual(self.mod.bracket(2000, -2), (500, 1.0))
        # Never past the gain's ceiling, never under 100 us.
        self.assertEqual(self.mod.bracket(500_000 * 16.0, 4)[1], 16.0)
        self.assertEqual(self.mod.bracket(100, -4)[0], 100)

    def test_parse_evs(self):
        self.assertEqual(self.mod.parse_evs("-2,0,2"), [-2.0, 0.0, 2.0])
        self.assertEqual(self.mod.parse_evs("0,0.5"), [0.0, 0.5])
        self.assertEqual(self.mod.parse_evs("0.00001"), [0.0])  # never an exponent in a name
        self.assertEqual(self.mod.parse_evs("0.5"), [0.5])  # every frame is set by hand: no 0 needed


if __name__ == "__main__":
    unittest.main()

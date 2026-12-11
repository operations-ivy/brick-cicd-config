#!/usr/bin/env python3
"""lidlesseye's shutter: full-resolution bracketed stills for the photographer.

The camera has one owner at a time: MediaMTX (the live view, opened only while
someone watches: mediamtx.yml's sourceOnDemand) or rpicam-still. The
photographer (lidlesseye-watch, on the cluster) takes a **hold** for each
sunrise and sunset window: MediaMTX stops, so nobody can go live, and each
minute it asks for a **shot**, a bracket of stills at a few exposure values,
which it then downloads and deletes. A hold ends when the photographer lifts
it or when it runs out, so a photographer that dies doesn't leave the live
view off for good.

Standard library only: the Pi Zero W has no pip packages to keep current.

  GET    /status                  {"hold_until", "streaming", "shots"}
  POST   /hold?minutes=N          stop MediaMTX until now + N (at most HOLD_MAX)
  DELETE /hold                    start MediaMTX again
  POST   /shoot?ev=-2,0,2,0,0     a bracket, while held: {"shot", "files", "metered"}
  GET    /shots/<shot>/<file>     one still
  DELETE /shots/<shot>            the shot, once downloaded
"""

import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("SHUTTER_PORT", "8090"))
SHOTS = Path(os.environ.get("SHUTTER_DIR", "/var/lib/shutter"))
HOLD_MAX = 60 * 60  # seconds: one window is 30 minutes
STREAM_UNIT = "mediamtx.service"
SYSTEMCTL = os.environ.get("SHUTTER_SYSTEMCTL", "sudo -n /usr/bin/systemctl").split()
# is-active needs no sudo.
SYSTEMCTL_READ = os.environ.get("SHUTTER_SYSTEMCTL_READ", "/usr/bin/systemctl").split()
RPICAM = os.environ.get("SHUTTER_RPICAM", "/usr/bin/rpicam-still").split()
# The same networks MediaMTX lets read (mediamtx.yml): the LAN, the cluster's
# pods, and the Pi itself.
ALLOWED = [ipaddress.ip_network(n) for n in ("192.168.1.0/24", "10.42.0.0/16", "127.0.0.0/8", "::1/128")]
EV_RANGE = (-4.0, 4.0)
# A bracket for one HDR frame (-2, 0, +2) and two more at 0 to average with
# the first: a static view's sensor grain drops while the scene stays.
DEFAULT_EVS = "-2,0,2,0,0"
SHOT_NAME = re.compile(r"^\d{8}T\d{6}Z$")
FILE_NAME = re.compile(r"^\d-ev[+-]\d+(\.\d+)?\.jpg$")
# Full sensor, fine JPEG, no preview. White balance fixed at daylight: auto
# white balance would grey out the very colours a sunrise is for. Every still
# is exposed by hand (--shutter, --gain): see meter().
TUNING = ["--tuning-file", "/etc/mediamtx/ov5647-night.json"]
STILL_ARGS = ["-n", "--immediate", "--width", "2592", "--height", "1944", "-q", "95",
              "--awb", "daylight", "--denoise", "cdn_hq", *TUNING]
# The meter: the camera's own auto-exposure can't be trusted here. In
# daylight it settles on ~50x too much light (30 ms at 3.6x: a white frame,
# where 1 ms at 1x is right), and with the night tuning's long exposures it
# barely moves in the 1.5 s it gets (2026-12-11: the sunrise went white from
# 07:00). So a probe instead: a 320x240 raw YUV frame at a known exposure, in
# the stills' own sensor mode (the same sensitivity), whose mean brightness
# says how far off the exposure is. ~2 s a probe on the Zero.
PROBE_SIZE = (320, 240)
PROBE_ARGS = ["-n", "--immediate", "--mode", "2592:1944:10:P", "--width", str(PROBE_SIZE[0]),
              "--height", str(PROBE_SIZE[1]), "-e", "yuv420", "--awb", "daylight", *TUNING]
TARGET_Y = 100  # the 0 EV frame's mean brightness, of 255: keeps the sky's colour off the ceiling
TOLERANCE = 0.15  # within 15% of it is close enough
MAX_PROBES = 4
GAMMA = 2.2  # brightness ~ light ** (1 / GAMMA), past the ISP's tone curve (measured: ~1.9-2.2)
FIRST_GUESS = 10_000.0  # light (shutter us x gain) when there's no recent exposure to start from
REMEMBER = 30 * 60  # seconds a meter reading stays the next one's first guess
# A longer shutter beats more gain (less grain), up to 0.5 s: a long still
# takes many times its shutter on the Zero (the sensor settles over a few
# frames), and a dark bracket of five plus the probes must fit in a minute.
MAX_SHUTTER_US = 500_000
GAIN_RANGE = (1.0, 16.0)
LIGHT_RANGE = (100.0, MAX_SHUTTER_US * GAIN_RANGE[1])
MAX_STEP = 16  # the most a probe's correction moves the light, either way


class Reading(NamedTuple):
    """The meter's answer: the light (shutter us x gain) for 0 EV, and how it got there."""
    light: float
    mean_y: float
    probes: int


class Shutter:
    """The hold and the camera, shared by every request."""

    def __init__(self) -> None:
        self.hold_until: float | None = None
        self.lock = threading.Lock()  # one bracket at a time
        self.state = threading.Lock()
        self.last_light: tuple[float, float] | None = None  # (when, light) of the last meter reading

    def systemctl(self, verb: str) -> None:
        subprocess.run([*SYSTEMCTL, verb, STREAM_UNIT], check=True, timeout=60)

    def streaming(self) -> bool:
        return subprocess.run([*SYSTEMCTL_READ, "is-active", "-q", STREAM_UNIT], timeout=30).returncode == 0

    def hold(self, minutes: float) -> float:
        until = time.time() + min(max(minutes, 1) * 60, HOLD_MAX)
        with self.state:
            self.hold_until = until
        self.systemctl("stop")
        return until

    def release(self) -> None:
        with self.state:
            self.hold_until = None
        self.systemctl("start")

    def active_hold(self) -> float | None:
        """When the current hold ends, or None when there's none."""
        with self.state:
            if self.hold_until is not None and self.hold_until > time.time():
                return self.hold_until
            return None

    def held(self) -> bool:
        return self.active_hold() is not None

    def expire(self) -> None:
        """Lift a hold that ran out (called every few seconds)."""
        with self.state:
            expired = self.hold_until is not None and self.hold_until <= time.time()
        if expired and not self.lock.locked():
            self.release()

    def probe(self, light: float, path: Path) -> float:
        """The mean brightness (0-255) of a small frame at this much light."""
        shutter_us, gain = bracket(light, 0)
        try:
            subprocess.run([*RPICAM, *PROBE_ARGS, "--shutter", str(shutter_us), "--gain", f"{gain:.2f}",
                            "-o", str(path)], check=True, timeout=60, capture_output=True)
            return mean_luma(path.read_bytes(), *PROBE_SIZE)
        finally:
            path.unlink(missing_ok=True)

    def meter(self, scratch: Path) -> Reading:
        """The light (shutter us x gain) for a 0 EV frame near TARGET_Y.

        Starts from the last reading when it's recent (a window's light moves
        a little a minute, so one probe usually does), and corrects by the
        brightness each probe measures. Out of probes, it keeps the last
        correction: better than the last probe it already knows is off.
        """
        now = time.time()
        recent = self.last_light is not None and now - self.last_light[0] < REMEMBER
        light = self.last_light[1] if recent else FIRST_GUESS
        for probes in range(1, MAX_PROBES + 1):
            mean = self.probe(light, scratch)
            if abs(mean - TARGET_Y) <= TARGET_Y * TOLERANCE:
                break
            corrected = correct(light, mean)
            if corrected == light:  # at a limit: as near as this camera goes
                break
            light = corrected
        self.last_light = (now, light)
        return Reading(light, round(mean, 1), probes)

    def shoot(self, evs: list[float]) -> dict[str, object]:
        """A metered bracket: every exposure set by hand from the meter's light."""
        name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        folder = SHOTS / name
        folder.mkdir(parents=True, exist_ok=True)
        files = [f"{i}-ev{ev:+g}.jpg" for i, ev in enumerate(evs)]
        reading = self.meter(folder / "probe.yuv")
        for file, ev in zip(files, evs):
            shutter_us, gain = bracket(reading.light, ev)
            subprocess.run([*RPICAM, *STILL_ARGS, "--shutter", str(shutter_us), "--gain", f"{gain:.2f}",
                            "-o", str(folder / file)], check=True, timeout=60, capture_output=True)
        shutter_us, gain = bracket(reading.light, 0)  # what 0 EV is, for the record
        return {"shot": name, "files": files,
                "metered": {"shutter_us": shutter_us, "gain": round(gain, 2),
                            "mean_y": reading.mean_y, "probes": reading.probes}}

    def shots(self) -> list[str]:
        return sorted(p.name for p in SHOTS.iterdir() if p.is_dir()) if SHOTS.is_dir() else []


def mean_luma(yuv: bytes, width: int, height: int) -> float:
    """The mean of a YUV420 frame's Y plane (its first width x height bytes)."""
    luma = yuv[:width * height]
    if len(luma) < width * height:
        raise ValueError(f"probe frame is {len(yuv)} bytes, short of {width}x{height}")
    return sum(luma) / len(luma)


def clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


def correct(light: float, mean: float) -> float:
    """The light that should bring a frame of this mean brightness to
    TARGET_Y: at most MAX_STEP either way a step (a clipped or black frame
    says only which way), within LIGHT_RANGE."""
    factor = clamp((TARGET_Y / max(mean, 1.0)) ** GAMMA, 1 / MAX_STEP, MAX_STEP)
    return clamp(light * factor, *LIGHT_RANGE)


def bracket(light: float, ev: float) -> tuple[int, float]:
    """The shutter (us) and gain for `ev` stops from `light` (shutter us x
    gain): the shutter takes it first, up to MAX_SHUTTER_US, then the gain."""
    light *= 2 ** ev
    low, high = GAIN_RANGE
    shutter = min(light / low, MAX_SHUTTER_US)
    return max(round(shutter), 100), clamp(light / shutter, low, high)


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def parse_evs(raw: str) -> list[float]:
    """'-2,0,2' -> [-2.0, 0.0, 2.0]; ValueError when out of range or empty."""
    # Tenths of a stop at most, so a file name never needs an exponent.
    evs = [round(float(v), 1) for v in raw.split(",") if v.strip()]
    if not evs or len(evs) > 5 or not all(EV_RANGE[0] <= ev <= EV_RANGE[1] for ev in evs):
        raise ValueError(raw)
    return evs


class Handler(BaseHTTPRequestHandler):
    shutter: Shutter

    def allowed(self) -> bool:
        host = self.client_address[0].removeprefix("::ffff:")
        return any(ipaddress.ip_address(host) in net for net in ALLOWED)

    def reply(self, status: HTTPStatus, body: dict[str, object] | None = None) -> None:
        data = json.dumps(body if body is not None else {"status": status.phrase}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route(self, method: str) -> None:
        if not self.allowed():
            return self.reply(HTTPStatus.FORBIDDEN)
        url = urlsplit(self.path)
        query = parse_qs(url.query, keep_blank_values=True)
        parts = [p for p in url.path.split("/") if p]
        match method, parts:
            case "GET", ["status"]:
                until = self.shutter.active_hold()
                self.reply(HTTPStatus.OK, {
                    "hold_until": iso(until) if until else None,
                    "streaming": self.shutter.streaming(),
                    "shots": self.shutter.shots(),
                })
            case "POST", ["hold"]:
                try:
                    minutes = float(query.get("minutes", ["35"])[0])
                except ValueError:
                    return self.reply(HTTPStatus.BAD_REQUEST)
                until = self.shutter.hold(minutes)
                self.reply(HTTPStatus.OK, {"hold_until": iso(until)})
            case "DELETE", ["hold"]:
                self.shutter.release()
                self.reply(HTTPStatus.OK)
            case "POST", ["shoot"]:
                try:
                    evs = parse_evs(query.get("ev", [DEFAULT_EVS])[0])
                except ValueError:
                    return self.reply(HTTPStatus.BAD_REQUEST)
                if not self.shutter.held():
                    return self.reply(HTTPStatus.CONFLICT, {"error": "no hold: the live view has the camera"})
                if not self.shutter.lock.acquire(blocking=False):
                    return self.reply(HTTPStatus.CONFLICT, {"error": "a shot is under way"})
                try:
                    self.reply(HTTPStatus.OK, self.shutter.shoot(evs))
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                    self.reply(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"rpicam-still failed: {e}"})
                finally:
                    self.shutter.lock.release()
            case "GET", ["shots", shot, file] if SHOT_NAME.match(shot) and FILE_NAME.match(file):
                path = SHOTS / shot / file
                if not path.is_file():
                    return self.reply(HTTPStatus.NOT_FOUND)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(path.stat().st_size))
                self.end_headers()
                with path.open("rb") as f:
                    shutil.copyfileobj(f, self.wfile)
            case "DELETE", ["shots", shot] if SHOT_NAME.match(shot):
                # Idempotent: a shot already gone is as good as deleted.
                shutil.rmtree(SHOTS / shot, ignore_errors=True)
                self.reply(HTTPStatus.OK)
            case _:
                self.reply(HTTPStatus.NOT_FOUND)

    def handle_method(self, method: str) -> None:
        # systemctl failing (sudo, a stuck unit) is a 500 with a reason, not
        # a dropped connection.
        try:
            self.route(method)
        except subprocess.SubprocessError as e:
            self.reply(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"systemctl failed: {e}"})

    def do_GET(self) -> None:
        self.handle_method("GET")

    def do_POST(self) -> None:
        self.handle_method("POST")

    def do_DELETE(self) -> None:
        self.handle_method("DELETE")

    def log_message(self, fmt: str, *args: object) -> None:  # journald, one line a request
        print(f"{self.client_address[0]} {fmt % args}", file=sys.stderr, flush=True)


def serve(port: int = PORT) -> ThreadingHTTPServer:
    shutter = Shutter()
    handler = type("BoundHandler", (Handler,), {"shutter": shutter})
    server = ThreadingHTTPServer(("", port), handler)

    def watch() -> None:
        while True:
            time.sleep(5)
            try:
                shutter.expire()
            except (subprocess.SubprocessError, OSError) as e:
                print(f"hold expiry: {e}", file=sys.stderr, flush=True)

    threading.Thread(target=watch, daemon=True).start()
    return server


def main() -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    server = serve()
    # A restart forgets any hold: give the live view its camera back.
    Shutter().systemctl("start")
    print(f"shutter on :{PORT}", file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

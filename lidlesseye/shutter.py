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
  POST   /shoot?ev=-2,0,2,0,0     a bracket, while held: {"shot", "files"}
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
# white balance would grey out the very colours a sunrise is for. The live
# view's `custom` exposure mode (ov5647-night.json: up to 200 ms and 16x
# gain) keeps twilight shots from going to all gain and grain. -t gives
# auto-exposure time to settle at each exposure value.
STILL_ARGS = ["-n", "--width", "2592", "--height", "1944", "-q", "95",
              "--awb", "daylight", "--denoise", "cdn_hq",
              "--tuning-file", "/etc/mediamtx/ov5647-night.json"]
METER_ARGS = ["-t", "1500", "--exposure", "custom", "--metadata", "-", "--metadata-format", "json"]
# The bracket is set by hand from the metered exposure: auto-exposure's own
# --ev does nothing once it's at its ceiling (133 ms at 8x in the dark: every
# shot the same, 2026-12-10). A longer shutter beats more gain (less grain),
# up to 1 s: a 1 s still takes ~13 s on the Zero (the sensor settles over a
# few frames), so a dark bracket still fits in a minute. Gain 1-16.
MAX_SHUTTER_US = 1_000_000
GAIN_RANGE = (1.0, 16.0)


class Shutter:
    """The hold and the camera, shared by every request."""

    def __init__(self) -> None:
        self.hold_until: float | None = None
        self.lock = threading.Lock()  # one bracket at a time
        self.state = threading.Lock()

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

    def shoot(self, evs: list[float]) -> dict[str, object]:
        """The first 0 EV is metered; every other exposure is set from it."""
        name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        folder = SHOTS / name
        folder.mkdir(parents=True, exist_ok=True)
        files = [f"{i}-ev{ev:+g}.jpg" for i, ev in enumerate(evs)]
        metered = evs.index(0.0)
        out = subprocess.run([*RPICAM, *STILL_ARGS, *METER_ARGS, "-o", str(folder / files[metered])],
                             check=True, timeout=60, capture_output=True, text=True)
        exposure = metered_exposure(out.stdout)
        for i, ev in enumerate(evs):
            if i == metered:
                continue
            shutter_us, gain = bracket(exposure, ev)
            subprocess.run([*RPICAM, *STILL_ARGS, "--immediate", "--shutter", str(shutter_us),
                            "--gain", f"{gain:.2f}", "-o", str(folder / files[i])],
                           check=True, timeout=60, capture_output=True)
        return {"shot": name, "files": files,
                "metered": {"shutter_us": round(exposure[0]), "gain": round(exposure[1], 2)}}

    def shots(self) -> list[str]:
        return sorted(p.name for p in SHOTS.iterdir() if p.is_dir()) if SHOTS.is_dir() else []


def metered_exposure(stdout: str) -> tuple[float, float]:
    """(shutter in us, total gain) from rpicam-still's JSON metadata."""
    meta = json.loads(stdout[stdout.index("{"):stdout.rindex("}") + 1])
    return float(meta["ExposureTime"]), float(meta["AnalogueGain"]) * float(meta.get("DigitalGain", 1.0))


def bracket(metered: tuple[float, float], ev: float) -> tuple[int, float]:
    """The shutter (us) and gain for `ev` stops from the metered exposure:
    the light it needs goes to the shutter first, up to MAX_SHUTTER_US, then
    to the gain."""
    shutter, gain = metered
    light = shutter * gain * 2 ** ev
    low, high = GAIN_RANGE
    new_shutter = min(light / low, MAX_SHUTTER_US)
    new_gain = min(max(light / new_shutter, low), high)
    return max(round(new_shutter), 100), new_gain


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def parse_evs(raw: str) -> list[float]:
    """'-2,0,2' -> [-2.0, 0.0, 2.0]; ValueError when out of range, empty, or
    without a 0 (the metered shot the others are set from)."""
    # Tenths of a stop at most, so a file name never needs an exponent.
    evs = [round(float(v), 1) for v in raw.split(",") if v.strip()]
    if (not evs or len(evs) > 5 or 0.0 not in evs
            or not all(EV_RANGE[0] <= ev <= EV_RANGE[1] for ev in evs)):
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

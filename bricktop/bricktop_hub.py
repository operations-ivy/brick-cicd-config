#!/usr/bin/env python3
"""bricktop-hub: bricktop's NZXT Smart Device V2 (brick-cicd-config bricktop/).

Every POLL seconds it reads the CPU package temperature and sets the hub's two
fans on CURVE. Every LIGHT_POLL seconds it asks Prometheus for brick-status'
overall state and colours the HUE 2 strip by it: while the board is ok or
active, the strip runs the Pironman nodes' neon show (pironman/brick_neon_leds.py,
symlinked here), in step with them off the wall clock, at neon.FPS from a
thread of its own; warn, fail and unknown keep their own colours. Each loop it
writes the hub's readings for node-exporter's textfile collector.

It runs on the host, not in k3s, because cooling has to work when the cluster
doesn't: at boot, and with k3s down.

Fail-safe: if the temperature can't be read, or a fan that should spin reads
0 rpm for STALL_POLLS polls, the fans go to 100%. Stopping the service leaves
them at 100% too. The hub keeps the last duty it was given.
"""

from __future__ import annotations

import json
import logging
import math
import os
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import brick_neon_leds as neon

log = logging.getLogger("bricktop-hub")

POLL = 5.0  # seconds between temperature readings
LIGHT_POLL = 30.0  # seconds between asking Prometheus for the board's state
LIGHT_REFRESH = 600.0  # set the strip again anyway: the hub forgets it on power loss
FANS = ("fan2", "fan3")  # fan1 is empty (liquidctl status, 2026-11-28)
LED = "led1"  # one HUE 2 LED Strip 300 mm; led2 is empty
STRIP_LEDS = 10  # on that strip
SHOW = {"ok", "active"}  # board states the strip shows as the neon show
# (°C of the CPU package, fan duty %), straight lines between the points.
CURVE = ((40, 35), (55, 45), (65, 60), (75, 85), (82, 100))
FLOOR = 35  # DC fans can stall lower than this
FAILSAFE = 100
STEP = 3  # duty changes smaller than this aren't sent
HYSTERESIS = 2.0  # °C: the duty only comes down once the temperature is this far under
STALL_POLLS = 3  # polls a fan with duty reads 0 rpm before it counts as stalled

PROMETHEUS = os.environ.get("BRICKTOP_HUB_PROMETHEUS", "https://prometheus.brick.nozdormu.cloud")
STATE_QUERY = "brick_status_overall_state"
TEXTFILE = Path(os.environ.get("BRICKTOP_HUB_TEXTFILE", "/var/lib/node-exporter-textfile/bricktop_hub.prom"))
HWMON = Path("/sys/class/hwmon")

# brick-status' overall state (board_metrics.py: 0 ok, 1 active, 2 unknown,
# 3 warn, 4 fail) as the strip's mode and colour, in the board's neon.
STATES = {0: "ok", 1: "active", 2: "unknown", 3: "warn", 4: "fail"}
# ok and active (SHOW) are the neon show; the rest keep a colour of their own.
LIGHTS = {
    "unknown": ("fixed", (40, 40, 50)),  # dim white: no answer from Prometheus
    "warn": ("fixed", (200, 90, 0)),  # amber
    "fail": ("pulse", (255, 0, 20)),  # red, pulsing
}


def duty_for(temp: float, curve: Sequence[tuple[float, float]] = CURVE) -> int:
    """The curve's duty at temp, at least FLOOR, at most 100."""
    if temp <= curve[0][0]:
        duty = curve[0][1]
    elif temp >= curve[-1][0]:
        duty = curve[-1][1]
    else:
        duty = next(d0 + (d1 - d0) * (temp - t0) / (t1 - t0)
                    for (t0, d0), (t1, d1) in zip(curve, curve[1:]) if t0 <= temp <= t1)
    return round(min(100, max(FLOOR, duty)))


def next_duty(current: int | None, temp: float) -> int | None:
    """The duty to send now, or None to leave the fans as they are.

    Up at once, down only when it's HYSTERESIS cooler than the curve's point for
    the current duty, and never by less than STEP (except to reach 100)."""
    up = duty_for(temp)
    if current is None:
        return up
    if up > current:
        return up if up - current >= STEP or up == 100 else None
    down = duty_for(temp + HYSTERESIS)
    return down if current - down >= STEP else None


def cpu_temp(hwmon: Path = HWMON) -> float:
    """The CPU package temperature in °C, from coretemp's "Package id 0"."""
    for chip in sorted(hwmon.iterdir()):
        if (chip / "name").read_text().strip() != "coretemp":
            continue
        for label in sorted(chip.glob("temp*_label")):
            if label.read_text().strip() == "Package id 0":
                return int((chip / label.name.replace("_label", "_input")).read_text()) / 1000
    raise RuntimeError("no coretemp 'Package id 0' sensor")


@dataclass
class Fan:
    rpm: int = 0
    duty: int = 0


@dataclass
class Reading:
    fans: dict[str, Fan] = field(default_factory=dict)
    noise: float | None = None


def parse_status(status: Iterable[tuple[str, object, str]]) -> Reading:
    """liquidctl's get_status() rows ("Fan 2 speed", 1045, "rpm") as a Reading."""
    reading = Reading()
    for key, value, _unit in status:
        words = key.split()
        if words[:1] == ["Fan"] and len(words) == 3 and words[2] in ("speed", "duty"):
            fan = reading.fans.setdefault(f"fan{words[1]}", Fan())
            if words[2] == "speed":
                fan.rpm = int(value or 0)
            else:
                fan.duty = int(value or 0)
        elif key == "Noise level":
            reading.noise = float(value)
    return reading


class StallWatch:
    """Counts polls each fan with a duty reads 0 rpm."""

    def __init__(self, fans: Iterable[str] = FANS):
        self.zero = dict.fromkeys(fans, 0)

    def update(self, reading: Reading) -> list[str]:
        """The fans that have been stalled for STALL_POLLS polls in a row."""
        for name in self.zero:
            fan = reading.fans.get(name, Fan())
            self.zero[name] = self.zero[name] + 1 if fan.duty > 0 and fan.rpm == 0 else 0
        return [name for name, polls in self.zero.items() if polls >= STALL_POLLS]


def board_state(prometheus: str = PROMETHEUS, timeout: float = 5.0) -> str:
    """brick-status' overall state as a word, "unknown" when Prometheus doesn't say."""
    url = f"{prometheus}/api/v1/query?{urllib.parse.urlencode({'query': STATE_QUERY})}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            result = json.load(resp)["data"]["result"]
        return STATES.get(int(float(result[0]["value"][1])), "unknown") if result else "unknown"
    except (OSError, ValueError, KeyError, IndexError):
        return "unknown"


def number(value: float) -> str:
    """A sample's value in full: an int as an int, else to the millisecond."""
    return str(int(value)) if float(value).is_integer() else f"{value:.3f}"


def metrics_text(reading: Reading, temp: float | None, target: int | None, light: str,
                 stalled: Sequence[str], now: float) -> str:
    """The textfile collector's file: every line a gauge."""
    lines = []

    def gauge(name: str, help_text: str, samples: Iterable[tuple[str, float]]) -> None:
        lines.extend([f"# HELP bricktop_hub_{name} {help_text}", f"# TYPE bricktop_hub_{name} gauge"])
        lines.extend(f"bricktop_hub_{name}{labels} {number(value)}" for labels, value in samples)

    gauge("fan_rpm", "Each hub fan's speed.",
          ((f'{{fan="{n}"}}', f.rpm) for n, f in sorted(reading.fans.items()) if n in FANS))
    gauge("fan_duty_percent", "Each hub fan's duty as the hub reports it.",
          ((f'{{fan="{n}"}}', f.duty) for n, f in sorted(reading.fans.items()) if n in FANS))
    gauge("fan_stalled", "1 while a fan with a duty reads 0 rpm.",
          ((f'{{fan="{n}"}}', int(n in stalled)) for n in FANS))
    if reading.noise is not None:
        gauge("noise_db", "The hub's microphone.", [("", reading.noise)])
    if temp is not None:
        gauge("cpu_temp_celsius", "The CPU package temperature the curve follows.", [("", temp)])
    if target is not None:
        gauge("target_duty_percent", "The duty the curve last sent.", [("", target)])
    gauge("light_state", "1 for the state the strip shows.", ((f'{{state="{s}"}}', int(s == light)) for s in STATES.values()))
    gauge("last_update_timestamp_seconds", "When this file was written.", [("", now)])
    return "\n".join(lines) + "\n"


def write_atomically(path: Path, text: str) -> None:
    """Replace path in one step, so node-exporter never reads half a file."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


class Hub:
    """The loop's state, around anything with liquidctl's SmartDevice2 methods."""

    def __init__(self, device, temp: Callable[[], float] = cpu_temp, state: Callable[[], str] = board_state,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
                 textfile: Path = TEXTFILE):
        self.device = device
        self.temp = temp
        self.state = state
        self.clock = clock
        self.wall = wall
        self.textfile = textfile
        self.duty: int | None = None
        self.light: str | None = None
        self.light_at = -math.inf  # when the board's state was last asked for
        self.light_set_at = -math.inf  # when the strip was last set
        self.stalls = StallWatch()
        self.lock = threading.Lock()  # the show thread and the loop share the hub

    def set_fans(self, duty: int) -> None:
        with self.lock:
            for fan in FANS:
                self.device.set_fixed_speed(fan, duty)
        if duty != self.duty:
            log.info("fans at %d%%", duty)
        self.duty = duty

    def set_light(self, state: str) -> None:
        if state != self.light:
            log.info("strip shows %s", state)
        with self.lock:
            if state not in SHOW:  # the show thread draws ok and active
                mode, colour = LIGHTS[state]
                self.device.set_color(LED, mode, [colour], speed="slower")
            self.light, self.light_set_at = state, self.clock()

    def draw(self) -> None:
        """One frame of the neon show, while the board's state is one SHOW lets through."""
        colours = [list(neon.to_pixel(c)) for c in neon.frame(self.wall(), STRIP_LEDS)]
        with self.lock:  # checked under the lock, so a frame never overwrites a warn or fail
            if self.light in SHOW:
                self.device.set_color(LED, "super-fixed", colours)

    def show(self, stop: threading.Event) -> None:
        """The show thread: a frame on each 1/neon.FPS boundary of the wall clock, like the nodes."""
        step = 1.0 / neon.FPS
        while not stop.is_set():
            try:
                self.draw()
            except Exception:  # the loop notices a hub that's gone; keep the show from spinning
                log.exception("strip frame failed")
                stop.wait(5.0)
                continue
            stop.wait(step - self.wall() % step)

    def step(self) -> None:
        """One poll: fans, maybe the strip, then the metrics file."""
        with self.lock:
            status = self.device.get_status()
        reading = parse_status(status)
        stalled = self.stalls.update(reading)
        try:
            temp = self.temp()
        except (OSError, RuntimeError, ValueError) as e:
            log.warning("no CPU temperature (%s): fans at %d%%", e, FAILSAFE)
            temp, target = None, FAILSAFE
        else:
            target = FAILSAFE if stalled else next_duty(self.duty, temp)
        if stalled and self.duty != FAILSAFE:
            log.warning("stalled: %s; fans at %d%%", ", ".join(stalled), FAILSAFE)
        if target is not None and target != self.duty:
            self.set_fans(target)

        now = self.clock()
        if now - self.light_at >= LIGHT_POLL:
            self.light_at = now
            state = self.state()
            if state != self.light or now - self.light_set_at >= LIGHT_REFRESH:
                self.set_light(state)

        write_atomically(self.textfile, metrics_text(reading, temp, self.duty, self.light or "unknown",
                                                     stalled, self.wall()))


def find_device():
    from liquidctl import find_liquidctl_devices  # only on bricktop: the tests use a fake
    from liquidctl.driver.smart_device import SmartDevice2
    for dev in find_liquidctl_devices():
        if isinstance(dev, SmartDevice2):
            return dev
    raise SystemExit("bricktop-hub: no NZXT Smart Device V2 found")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    dev = find_device()

    def stop(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    with dev.connect():
        # The hub only reports speeds after this, once per power-up.
        for line in dev.initialize() or ():
            log.info("hub: %s %s", line[0], line[1])
        hub = Hub(dev)
        stop_show = threading.Event()
        show = threading.Thread(target=hub.show, args=(stop_show,), name="show", daemon=True)
        show.start()
        try:
            while True:
                hub.step()
                time.sleep(POLL)
        finally:
            stop_show.set()
            show.join(timeout=1.0)
            # Whatever stops the loop, leave the fans cooling.
            try:
                hub.set_fans(FAILSAFE)
            except Exception:  # the hub may be the reason we're stopping
                log.exception("couldn't set the fans to %d%% on the way out", FAILSAFE)


if __name__ == "__main__":
    sys.exit(main())

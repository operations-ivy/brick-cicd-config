#!/usr/bin/env python3
"""A PiSugar battery's readings as metrics, for any Pi that carries one.

It asks pisugar-server (PiSugar's own daemon, which owns the board's I2C
chips) every 30 s and writes the answers to node-exporter's textfile
collector (pisugar.prom). vmagent then scrapes node-exporter and
remote-writes to the cluster's Prometheus, keeping samples on disk while the
Pi is away from Wi-Fi (README, "PiSugar batteries").

pisugar-server answers one command a line as "<name>: <value>", on TCP
127.0.0.1:8423 by default or a Unix socket (PISUGAR_ADDRESS=/tmp/x.sock).
A question it can't answer (an older model, "I2C not connected") leaves that
metric out rather than failing the rest.

Standard library only: no pip packages on the hosts.
"""

from __future__ import annotations

import argparse
import logging
import os
import socket
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

log = logging.getLogger("pisugar-metrics")

ADDRESS = os.environ.get("PISUGAR_ADDRESS", "127.0.0.1:8423")
TEXTFILE = Path(os.environ.get("PISUGAR_METRICS_FILE", "/run/node-exporter-textfile/pisugar.prom"))
EVERY = 30.0
QUESTIONS = (
    "model",
    "battery",
    "battery_v",
    "battery_charging",
    "battery_power_plugged",
    "battery_allow_charging",
    "safe_shutdown_level",
    "rtc_time",
)

Asker = Callable[[str], str]


@dataclass(frozen=True)
class Reading:
    """One poll. None wherever pisugar-server gave no usable answer."""

    model: str | None = None
    percent: float | None = None
    volts: float | None = None
    charging: bool | None = None
    plugged: bool | None = None
    charging_allowed: bool | None = None
    shutdown_percent: float | None = None
    rtc_offset: float | None = None

    @property
    def up(self) -> bool:
        return self.percent is not None or self.volts is not None


def ask(question: str, address: str = ADDRESS, timeout: float = 2.0) -> str:
    """One `get <question>` to pisugar-server; the answer after the colon."""
    if address.startswith("/"):
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(timeout)
        connection.connect(address)
    else:
        host, _, port = address.rpartition(":")
        connection = socket.create_connection((host, int(port)), timeout=timeout)
    with connection:
        connection.sendall(f"get {question}\n".encode())
        answer = connection.recv(256).decode(errors="replace").strip()
    name, colon, value = answer.partition(":")
    if not colon or name.strip() != question:
        raise ValueError(f"pisugar-server: {answer!r} for {question}")
    return value.strip()


def parse_number(value: str | None, low: float, high: float) -> float | None:
    """A float in [low, high], or None for anything else."""
    if value is None:
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if low <= number <= high else None


def parse_flag(value: str | None) -> bool | None:
    return {"true": True, "false": False}.get((value or "").lower())


def parse_offset(value: str | None, now: datetime) -> float | None:
    """Seconds the RTC is ahead of the system clock (negative: behind)."""
    if value is None:
        return None
    try:
        rtc = datetime.fromisoformat(value)
    except ValueError:
        return None
    if rtc.tzinfo is None:
        return None
    return round((rtc - now).total_seconds(), 1)


def local_now() -> datetime:
    return datetime.now().astimezone()


def poll(asker: Asker = ask, now: Callable[[], datetime] = local_now) -> Reading:
    answers: dict[str, str] = {}
    for question in QUESTIONS:
        try:
            answers[question] = asker(question)
        except (OSError, ValueError) as error:
            log.debug("no %s: %s", question, error)
    return Reading(
        model=answers.get("model") or None,
        percent=parse_number(answers.get("battery"), 0, 100),
        volts=parse_number(answers.get("battery_v"), 2.5, 5.5),
        charging=parse_flag(answers.get("battery_charging")),
        plugged=parse_flag(answers.get("battery_power_plugged")),
        charging_allowed=parse_flag(answers.get("battery_allow_charging")),
        shutdown_percent=parse_number(answers.get("safe_shutdown_level"), 0, 100),
        rtc_offset=parse_offset(answers.get("rtc_time"), now()),
    )


def render(reading: Reading, polled_at: float) -> str:
    lines: list[str] = []

    def gauge(name: str, doc: str, value: float | bool | None, labels: str = "") -> None:
        if value is None:
            return
        number = float(value)
        shown = str(int(number)) if number.is_integer() else repr(number)
        lines.extend([f"# HELP {name} {doc}", f"# TYPE {name} gauge", f"{name}{labels} {shown}"])

    gauge("pisugar_up", "1 while pisugar-server gives battery readings.", reading.up)
    if reading.model:
        model = reading.model.replace("\\", "\\\\").replace('"', '\\"')
        gauge("pisugar_info", "The PiSugar model, as a label.", 1, f'{{model="{model}"}}')
    gauge("pisugar_battery_percent", "The battery's level, pisugar-server's estimate from its voltage.", reading.percent)
    gauge("pisugar_battery_volts", "The battery's voltage.", reading.volts)
    gauge("pisugar_battery_charging", "1 while the battery is charging.", reading.charging)
    gauge("pisugar_power_plugged", "1 while external power is plugged in.", reading.plugged)
    gauge("pisugar_charging_allowed", "1 while pisugar-server lets the battery charge.", reading.charging_allowed)
    gauge("pisugar_safe_shutdown_percent", "The level at which pisugar-server shuts the Pi down.", reading.shutdown_percent)
    gauge("pisugar_rtc_offset_seconds", "How far the PiSugar's RTC is ahead of the system clock.", reading.rtc_offset)
    gauge("pisugar_last_poll_timestamp_seconds", "When pisugar-server was last asked.", round(polled_at))
    return "\n".join(lines) + "\n"


def write_atomic(path: Path, text: str) -> None:
    """Never a half-written file for node-exporter to read."""
    partial = path.with_name(f".{path.name}.partial")
    partial.write_text(text)
    partial.chmod(0o644)
    os.replace(partial, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A PiSugar battery's readings as metrics.")
    parser.add_argument("--once", action="store_true", help="one poll, printed, nothing written")
    parser.add_argument("--every", type=float, default=EVERY, help="seconds between polls")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.once:
        sys.stdout.write(render(poll(), time.time()))
        return 0
    was_up: bool | None = None
    while True:
        started = time.monotonic()
        reading = poll()
        if reading.up != was_up:
            message = f"{reading.model or 'PiSugar'} answering" if reading.up else "not answering"
            log.info("pisugar: %s", message)
            was_up = reading.up
        try:
            write_atomic(TEXTFILE, render(reading, time.time()))
        except OSError as error:  # the directory gone or read-only: say so, keep polling
            log.warning("can't write %s: %s", TEXTFILE, error)
        time.sleep(max(1.0, args.every - (time.monotonic() - started)))


if __name__ == "__main__":
    sys.exit(main())

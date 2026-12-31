#!/usr/bin/env python3
"""The host's half of the rescue stick (README, "The rescue stick").

udev starts it when the stick is plugged in (brick-rescue@<port>.service). It
sends the stick a report on this host every 20 seconds, and runs a rescue
command only when it carries a signature by a stick enrolled in
/etc/brick-rescue/sticks/, over this host's name and a nonce that was sent in
the last report or two and is used once. Standard library and Debian's own
tools only: it has to work when little else does.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tty
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import NamedTuple

PROXY = ("teleport.brick.nozdormu.cloud", 3080)
REPORT_SECONDS = 20
COLUMNS, ROWS = 38, 7  # what fits on the stick's screen
TEXT_LIMIT = 9000
COMMANDS: dict[str, Sequence[str]] = {
    "open-ssh": ["/usr/local/sbin/brick-ssh-open", "60"],
    "restart-teleport": ["systemctl", "restart", "teleport.service"],
    "restart-network": ["systemctl", "restart", "NetworkManager.service"],
    "reboot": ["systemctl", "reboot"],
}
SECRETISH = re.compile(r"(?i)((?:pass(?:word|wd)?|token|secret|api[_-]?key|authorization)\S*?\s*[=:]\s*)(\"[^\"]*\"|\S+(?: \S+)?)")
RANK = {"ok": 0, "warn": 1, "bad": 2}


@dataclass
class Row:
    text: str
    level: str = "ok"


@dataclass
class Page:
    title: str
    rows: list[Row] = field(default_factory=list)

    @property
    def level(self) -> str:
        return max((row.level for row in self.rows), key=RANK.__getitem__, default="ok")


def output(*argv: str, timeout: float = 6) -> str | None:
    """A command's output, or None if it failed: "nothing wrong" and "couldn't look" must differ."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def grade(value: float, warn: float, bad: float) -> str:
    return "bad" if value >= bad else "warn" if value >= warn else "ok"


def root_is_read_only(mounts: str) -> bool:
    """From /proc/mounts. "errors=remount-ro" is only what would happen, not what did."""
    return any(target == "/" and "ro" in options.split(",")
               for _, target, _, options, *_ in map(str.split, mounts.splitlines()))


def health() -> Page:
    page = Page("Health")
    up = float(Path("/proc/uptime").read_text().split()[0])
    page.rows.append(Row(f"up {int(up // 86400)}d {int(up % 86400 // 3600)}h {int(up % 3600 // 60)}m", "warn" if up < 600 else "ok"))
    load, cores = os.getloadavg()[0], os.cpu_count() or 1
    page.rows.append(Row(f"load {load:.1f} on {cores} cores", grade(load / cores, 1.5, 4)))
    memory = {name: int(rest.split()[0]) for name, rest in
              (line.split(":") for line in Path("/proc/meminfo").read_text().splitlines())}
    used = 100 * (1 - memory["MemAvailable"] / memory["MemTotal"])
    page.rows.append(Row(f"memory {used:.0f}% used", grade(used, 88, 96)))
    disk = shutil.disk_usage("/")
    full = 100 * disk.used / (disk.used + disk.free)
    page.rows.append(Row(f"disk / {full:.0f}% full, {disk.free / 1e9:.0f} GB free", grade(full, 85, 95)))
    if root_is_read_only(Path("/proc/mounts").read_text()):
        page.rows.append(Row("disk / is READ-ONLY", "bad"))
    heat = [int(zone.read_text()) / 1000 for zone in Path("/sys/class/thermal").glob("thermal_zone*/temp") if zone.is_file()]
    if heat:
        page.rows.append(Row(f"hottest sensor {max(heat):.0f} C", grade(max(heat), 78, 88)))
    if throttled := (output("vcgencmd", "get_throttled") or "").removeprefix("throttled="):  # Pis only
        flags = int(throttled, 16)
        if flags & 1:
            row = Row("power: too low NOW", "bad")
        elif flags & 0x10000:
            row = Row("power: was too low since boot", "warn")
        else:
            row = Row("power: fine")
        page.rows.append(row)
    return page


def services() -> Page:
    page = Page("Services")
    for unit, wanted in (("teleport", True), ("k3s", True), ("k3s-agent", True), ("NetworkManager", True), ("ssh", False)):
        properties = output("systemctl", "show", unit, "-p", "LoadState,ActiveState")
        if properties is None:
            page.rows.append(Row("systemd isn't answering", "bad"))
            return page
        shown = dict(line.split("=", 1) for line in properties.splitlines())
        if shown.get("LoadState") != "loaded":
            continue
        state = shown.get("ActiveState", "unknown")
        page.rows.append(Row(f"{unit}: {state}", "ok" if state == "active" or not wanted else "bad"))
    listed = output("systemctl", "list-units", "--failed", "--no-legend", "--plain")
    if listed is None:
        page.rows.append(Row("can't list failed units", "warn"))
        return page
    failed = [line.split()[0] for line in listed.splitlines() if line]
    page.rows.append(Row(f"{len(failed)} failed units" if failed else "no failed units", "warn" if failed else "ok"))
    page.rows += [Row(unit, "warn") for unit in failed]
    return page


def reaches(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except OSError:
        return False


def network() -> Page:
    page = Page("Network")
    links = json.loads(output("ip", "-j", "-4", "addr", "show", "scope", "global") or "[]")
    own = [(link["ifname"], address["local"]) for link in links for address in link.get("addr_info", [])
           if not re.match(r"cni|flannel|docker|br-|veth|virbr", link["ifname"])]
    page.rows += [Row(f"{name} {address}") for name, address in own[:3]] or [Row("no address", "bad")]
    routes = json.loads(output("ip", "-j", "-4", "route", "show", "default") or "[]")
    gateway = routes[0].get("gateway", "") if routes else ""
    answers = bool(gateway) and output("ping", "-q", "-c", "1", "-W", "2", gateway) is not None
    page.rows.append(Row(f"gateway {gateway} {'answers' if answers else 'is silent'}" if gateway else "no default route", "ok" if answers else "bad"))
    try:
        socket.getaddrinfo("deb.debian.org", 443)
        page.rows.append(Row("DNS works"))
    except OSError:
        page.rows.append(Row("DNS is failing", "bad"))
    up = reaches(*PROXY)
    page.rows.append(Row("Teleport's door answers" if up else "Teleport's door is shut", "ok" if up else "bad"))
    return page


def errors() -> tuple[Page, str]:
    """The newest distinct errors of this boot, and a longer list for the card."""
    journal = output("journalctl", "-b", "-p", "err", "-n", "60", "--no-pager", "-q", "-o", "cat", timeout=12)
    if journal is None:
        return Page("Last errors", [Row("can't read the journal", "bad")]), "can't read the journal"
    lines = [SECRETISH.sub(r"\1<hidden>", line) for line in journal.splitlines()]
    recent = list(dict.fromkeys(reversed(lines)))
    return Page("Last errors", [Row(line, "warn") for line in recent] or [Row("none since boot")]), "\n".join(recent)


def fitted(text: str) -> str:
    plain = "".join(letter if " " <= letter <= "~" else "?" for letter in text)
    return plain if len(plain) <= COLUMNS else plain[:COLUMNS - 1] + "~"


def make_report(host: str, nonce: str) -> dict[str, object]:
    checks: list[Page] = []
    for make in (health, services, network):
        try:
            checks.append(make())
        except Exception as error:  # noqa: BLE001 - one broken check mustn't hide the others
            checks.append(Page(make.__name__.title(), [Row(f"check failed: {error}", "bad")]))
    last, log = errors()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    text = "\n\n".join([f"{host} at {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
                        *(f"== {page.title} ({page.level})\n" + "\n".join(row.text for row in page.rows) for page in checks),
                        f"== Last errors, newest first\n{log or 'none since boot'}"])
    return {
        "type": "report", "host": host, "stamp": stamp, "nonce": nonce,
        "level": max((page.level for page in checks), key=RANK.__getitem__),
        "pages": [{"title": page.title, "level": page.level,
                   "rows": [asdict(Row(fitted(row.text), row.level)) for row in page.rows[:ROWS]]} for page in [*checks, last]],
        "text": text.encode("ascii", "replace").decode()[:TEXT_LIMIT],
    }


def signed_by_enrolled(sticks: Path, statement: str, signature: str) -> str | None:
    """The enrolled stick whose key made this signature, if any."""
    try:
        blob = bytes.fromhex(signature)
    except ValueError:
        return None
    with tempfile.NamedTemporaryFile() as held:
        held.write(blob)
        held.flush()
        for key in sorted(sticks.glob("*.pem")):
            check = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(key), "-signature", held.name],
                                   input=statement.encode(), capture_output=True)
            if check.returncode == 0:
                return key.stem
    return None


class Verdict(NamedTuple):
    argv: Sequence[str] | None
    reason: str  # the stick's name if allowed, otherwise why not


class Guard:
    """Decides whether a command from the stick may run."""

    def __init__(self, host: str, sticks: Path) -> None:
        self.host, self.sticks = host, sticks
        self.nonces: deque[str] = deque(maxlen=2)  # the last report's, and the one before it

    def fresh_nonce(self) -> str:
        self.nonces.append(secrets.token_hex(16))
        return self.nonces[-1]

    def allow(self, request: dict[str, object]) -> Verdict:
        """The command to run, or None and why not."""
        command, nonce, signature = (str(request.get(name, "")) for name in ("command", "nonce", "signature"))
        if command not in COMMANDS:
            return Verdict(None, "Refused: unknown command.")
        if nonce not in self.nonces:
            return Verdict(None, "Refused: that request is too old. Try again.")
        self.nonces.remove(nonce)
        stick = signed_by_enrolled(self.sticks, f"brick-rescue|{self.host}|{nonce}|{command}", signature)
        if stick is None:
            return Verdict(None, f"Refused: this stick isn't enrolled on {self.host}.")
        return Verdict(COMMANDS[command], stick)


class Port:
    """The stick's serial port, one JSON object per line."""

    def __init__(self, path: str) -> None:
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(self.fd)
        self.buffer = b""

    def send(self, message: dict[str, object]) -> None:
        data = json.dumps(message).encode() + b"\n"
        while data:
            if not select.select([], [self.fd], [], 5)[1]:
                raise OSError("the stick stopped reading")
            data = data[os.write(self.fd, data[:512]):]
            time.sleep(0.004)  # the stick drops what it can't buffer

    def messages(self, seconds: float) -> Iterator[dict[str, object]]:
        """What arrives in the next `seconds`."""
        until = time.monotonic() + seconds
        while (left := until - time.monotonic()) > 0:
            if not select.select([self.fd], [], [], left)[0]:
                return
            chunk = os.read(self.fd, 4096)
            if not chunk:
                raise OSError("the stick is gone")
            *lines, self.buffer = (self.buffer + chunk).split(b"\n")
            for line in lines:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    yield message
            self.buffer = self.buffer[-65536:]


def run_rescue(argv: Sequence[str]) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        return f"Failed: {error}"
    said = (done.stdout or done.stderr).strip().splitlines()
    return (said[-1] if said else "Done.") if done.returncode == 0 else f"Failed: {said[-1] if said else done.returncode}"


def serve(port: Port, guard: Guard, dry_run: bool) -> None:
    while True:
        port.send(make_report(guard.host, guard.fresh_nonce()))
        for message in port.messages(REPORT_SECONDS):
            if message.get("type") != "command":
                continue
            argv, reason = guard.allow(message)
            print(f"{message.get('command')}: {'allowed for ' if argv else ''}{reason}", flush=True)
            port.send({"type": "result", "text": reason if argv is None else
                       f"Would run: {' '.join(argv)}" if dry_run else run_rescue(argv)})


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("port", help="the stick's serial port, e.g. /dev/ttyACM0")
    parser.add_argument("--sticks", type=Path, default=Path("/etc/brick-rescue/sticks"))
    parser.add_argument("--dry-run", action="store_true", help="check commands but only say what would run")
    parser.add_argument("--public-key", action="store_true", help="print the stick's public key, to enrol it, and stop")
    args = parser.parse_args(argv)
    port = Port(args.port)
    if args.public_key:
        port.send({"type": "hello?"})
        for message in port.messages(5):
            if message.get("type") == "hello":
                print(message["public_key"], end="")
                return 0
        print("the stick didn't answer", file=sys.stderr)
        return 1
    try:
        serve(port, Guard(socket.gethostname(), args.sticks), args.dry_run)
    except OSError as error:  # unplugged (systemd then stops the unit), or worth a restart
        print(f"finished: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""The host's half of the rescue stick (README, "Necromancer, the rescue stick").

Run it on the host you want to look at: `necromancer.py` finds the stick and
reports on this host every 20 seconds. For diagnostics it only reads (/proc,
/sys and read-only commands); it writes nothing to the host, starts and stops
no service, and leaves nothing behind when it exits -- the stick is for a host
that may already be in trouble, so the reporter can't make it worse. It runs a
rescue command (which can restart things) only with --rescue and only when the
command carries a signature by a stick enrolled in /etc/necromancer/sticks/,
over this host's name and a nonce sent in the last report or two, used once.
Standard library and Debian's own tools only: it has to work when little else
does.
"""

from __future__ import annotations

import argparse
import glob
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
import termios
import tty
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

PROXY = ("teleport.brick.nozdormu.cloud", 3080)
REPORT_SECONDS = 20
COLUMNS, ROWS = 38, 7  # what fits on the stick's screen, each row on two lines
TEXT_LIMIT, SECTION_LIMIT = 9000, 1800  # the stick takes 30000 characters in all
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
    # For the stick's narrow screen: an icon (firmware/src/icons.h) in place of
    # a word, the text without it, and a tick or cross ("yes", "no") at the end.
    icon: str = ""
    short: str = ""
    mark: str = ""
    fill: int | None = None  # 0-100, for the stick's gauge bar and sparklines

    def for_screen(self) -> dict[str, object]:
        row: dict[str, object] = {"text": fitted(self.short or self.text), "level": self.level, "icon": self.icon, "mark": self.mark}
        if self.fill is not None:
            row["fill"] = max(0, min(100, self.fill))
        return row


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
    lasted = f"{int(up // 86400)}d {int(up % 86400 // 3600)}h {int(up % 3600 // 60)}m"
    page.rows.append(Row(f"up {lasted}", "warn" if up < 600 else "ok", "clock", lasted))
    load, cores = os.getloadavg()[0], os.cpu_count() or 1
    page.rows.append(Row(f"load {load:.1f} on {cores} cores", grade(load / cores, 1.5, 4), "chip", f"{load:.1f} on {cores} cores", fill=round(100 * load / cores)))
    memory = {name: int(rest.split()[0]) for name, rest in
              (line.split(":") for line in Path("/proc/meminfo").read_text().splitlines())}
    used = 100 * (1 - memory["MemAvailable"] / memory["MemTotal"])
    page.rows.append(Row(f"memory {used:.0f}% used", grade(used, 88, 96), "memory", f"{used:.0f}% used", fill=round(used)))
    disk = shutil.disk_usage("/")
    full = 100 * disk.used / (disk.used + disk.free)
    space = f"{full:.0f}% full, {disk.free / 1e9:.0f} GB free"
    page.rows.append(Row(f"disk / {space}", grade(full, 85, 95), "disk", space.replace(" full", ""), fill=round(full)))
    if root_is_read_only(Path("/proc/mounts").read_text()):
        page.rows.append(Row("disk / is READ-ONLY", "bad", "disk", "READ-ONLY"))
    heat = [int(zone.read_text()) / 1000 for zone in Path("/sys/class/thermal").glob("thermal_zone*/temp") if zone.is_file()]
    if heat:
        page.rows.append(Row(f"hottest sensor {max(heat):.0f} C", grade(max(heat), 78, 88), "heat", f"{max(heat):.0f} C", fill=round(max(heat))))
    if throttled := (output("vcgencmd", "get_throttled") or "").removeprefix("throttled="):  # Pis only
        flags = int(throttled, 16)
        if flags & 1:
            level, power = "bad", "too low NOW"
        elif flags & 0x10000:
            level, power = "warn", "was too low since boot"
        else:
            level, power = "ok", "fine"
        page.rows.append(Row(f"power: {power}", level, "power", power))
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
        mark = {"active": "yes", "inactive": "no"}.get(state, "")
        page.rows.append(Row(f"{unit}: {state}", "ok" if state == "active" or not wanted else "bad", short=unit if mark else "", mark=mark))
    listed = output("systemctl", "list-units", "--failed", "--no-legend", "--plain")
    if listed is None:
        page.rows.append(Row("can't list failed units", "warn"))
        return page
    failed = [line.split()[0] for line in listed.splitlines() if line]
    page.rows.append(Row(f"{len(failed)} failed units" if failed else "no failed units", "warn" if failed else "ok", mark="no" if failed else "yes"))
    page.rows += [Row(unit, "warn") for unit in failed]
    return page


def reaches(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except OSError:
        return False


def address_row(name: str, address: str) -> Row:
    icon = "wifi" if name.startswith("wl") else "cable" if name.startswith("e") else ""
    return Row(f"{name} {address}", icon=icon, short=address if icon else "")


def network() -> Page:
    page = Page("Network")
    links = json.loads(output("ip", "-j", "-4", "addr", "show", "scope", "global") or "[]")
    own = [(link["ifname"], address["local"]) for link in links for address in link.get("addr_info", [])
           if not re.match(r"cni|flannel|docker|br-|veth|virbr", link["ifname"])]
    page.rows += [address_row(name, address) for name, address in own[:3]] or [Row("no address", "bad")]
    routes = json.loads(output("ip", "-j", "-4", "route", "show", "default") or "[]")
    gateway = routes[0].get("gateway", "") if routes else ""
    answers = bool(gateway) and output("ping", "-q", "-c", "1", "-W", "2", gateway) is not None
    if gateway:
        page.rows.append(Row(f"gateway {gateway} {'answers' if answers else 'is silent'}", "ok" if answers else "bad", "router", gateway, "yes" if answers else "no"))
    else:
        page.rows.append(Row("no default route", "bad"))
    try:
        socket.getaddrinfo("deb.debian.org", 443)
        page.rows.append(Row("DNS works", "ok", "globe", "DNS", "yes"))
    except OSError:
        page.rows.append(Row("DNS is failing", "bad", "globe", "DNS", "no"))
    up = reaches(*PROXY)
    page.rows.append(Row("Teleport's door answers" if up else "Teleport's door is shut", "ok" if up else "bad",
                         "door", "Teleport", "yes" if up else "no"))
    return page


def error_row(line: str) -> Row:
    unit = line.removeprefix("Failed to start ")
    return Row(line, "warn") if unit == line else Row(line, "warn", "no", unit)


def errors() -> tuple[Page, str]:
    """The newest distinct errors of this boot, and a longer list for the card."""
    journal = output("journalctl", "-b", "-p", "err", "-n", "60", "--no-pager", "-q", "-o", "cat", timeout=12)
    if journal is None:
        return Page("Last errors", [Row("can't read the journal", "bad")]), "can't read the journal"
    lines = [SECRETISH.sub(r"\1<hidden>", line.strip()) for line in journal.splitlines()]
    recent = list(dict.fromkeys(reversed(lines)))
    return Page("Last errors", [error_row(line) for line in recent] or [Row("none since boot", mark="yes")]), "\n".join(recent)


# Never whole command lines: they can hold passwords.
DETAIL: dict[str, Sequence[str]] = {
    "Most memory": ["ps", "-eo", "rss,pcpu,etime,comm", "--sort=-rss"],
    "Most CPU": ["ps", "-eo", "pcpu,rss,etime,comm", "--sort=-pcpu"],
    "Disk space": ["df", "-h", "-x", "tmpfs", "-x", "devtmpfs", "-x", "overlay", "-x", "squashfs", "-x", "efivarfs"],
    "Drives": ["lsblk", "-i", "-e", "7", "-o", "NAME,SIZE,FSTYPE,MOUNTPOINT,MODEL"],
    "Addresses": ["ip", "-br", "addr"],
    "Routes": ["ip", "route"],
    "Name servers": ["grep", "-v", "^#", "/etc/resolv.conf"],
    "Kernel warnings, newest first": ["journalctl", "-k", "-b", "-p", "warning", "-n", "20", "-r", "--no-pager", "-q", "-o", "short"],
    "Teleport's log, newest first": ["journalctl", "-u", "teleport", "-b", "-n", "20", "-r", "--no-pager", "-q", "-o", "cat"],
}


def detail() -> list[dict[str, str]]:
    """More than the screen holds, for a phone on the stick's own Wi-Fi."""
    sections = []
    for title, argv in DETAIL.items():
        found = output(*argv)
        text = "couldn't look" if found is None else SECRETISH.sub(r"\1<hidden>", "\n".join(found.splitlines()[:20])) or "nothing"
        sections.append({"title": title, "text": text.encode("ascii", "replace").decode()[:SECTION_LIMIT]})
    return sections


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
                   "rows": [row.for_screen() for row in page.rows[:ROWS]]} for page in [*checks, last]],
        "text": text.encode("ascii", "replace").decode()[:TEXT_LIMIT],
        "detail": detail(),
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
        stick = signed_by_enrolled(self.sticks, f"necromancer|{self.host}|{nonce}|{command}", signature)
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


def answer(message: dict[str, object], guard: Guard, dry_run: bool) -> str:
    """The outcome of a signed command: a refusal, what would run, or what running it said."""
    argv, reason = guard.allow(message)
    print(f"{message.get('command')}: {'allowed for ' if argv else ''}{reason}", flush=True)
    if argv is None:
        return reason
    return f"Would run: {' '.join(argv)}" if dry_run else run_rescue(argv)


def serve(port: Port, guard: Guard, *, rescue: bool, dry_run: bool) -> None:
    port.send({"type": "log", "host": guard.host,
               "text": f"necromancer reporting{' with --rescue' if rescue else ' (read-only)'}"})
    while True:
        port.send(make_report(guard.host, guard.fresh_nonce()))
        for message in port.messages(REPORT_SECONDS):
            if message.get("type") != "command":
                continue
            if not rescue:
                port.send({"type": "result", "text": "This reporter only reads; start it with --rescue to act."})
                continue
            outcome = answer(message, guard, dry_run)
            port.send({"type": "result", "text": outcome})
            # Persist the rescue to the stick's card, so it survives the host.
            port.send({"type": "log", "host": guard.host, "text": f"{message.get('command')}: {outcome}"})


def find_port() -> str | None:
    """The stick's serial port, the stable by-id name first."""
    stable = sorted(glob.glob("/dev/serial/by-id/*Espressif_USB_JTAG*"))
    return next(iter(stable + sorted(glob.glob("/dev/ttyACM*"))), None)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("port", nargs="?", help="the stick's serial port; found automatically if left out")
    parser.add_argument("--sticks", type=Path, default=Path("/etc/necromancer/sticks"))
    parser.add_argument("--rescue", action="store_true", help="also carry out signed rescue commands (restarts things); off by default")
    parser.add_argument("--dry-run", action="store_true", help="with --rescue, only say what would run")
    parser.add_argument("--public-key", action="store_true", help="print the stick's public key, to enrol it, and stop")
    args = parser.parse_args(argv)
    path = args.port or find_port()
    if path is None:
        print("no rescue stick found: plug it in, or name its port", file=sys.stderr)
        return 1
    try:
        port = Port(path)
    except (OSError, termios.error) as error:
        print(f"can't open the stick at {path}: {error}", file=sys.stderr)
        return 1
    if args.public_key:
        port.send({"type": "hello?"})
        for message in port.messages(5):
            if message.get("type") == "hello":
                print(message["public_key"], end="")
                return 0
        print("the stick didn't answer", file=sys.stderr)
        return 1
    try:
        serve(port, Guard(socket.gethostname(), args.sticks), rescue=args.rescue, dry_run=args.dry_run)
    except OSError as error:  # unplugged (systemd then stops the unit), or worth a restart
        print(f"finished: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

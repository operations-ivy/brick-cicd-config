"""An ocean across the three Pironman cases' OLEDs, its waves the cluster's health.

The cases stand left to right sprawl-worker-2, sprawl-worker-4, sprawl-worker-1 (homelab-context
docs/hosts.md), and each OLED is a 128x64 window onto one sea that runs
across all three: a wave rolls in on sprawl-worker-2 and out past sprawl-worker-1. Like
the LEDs (brick_neon_leds.py), every frame is a function of the wall clock
and the nodes are NTP-synced, so the wave crosses from case to case without
the nodes talking to each other.

The sea, from Prometheus every 30 s (`sea_state`):
- calm: nothing firing. A low swell rolls across, one every 12 s.
- big: a warning alert firing. A tall wave with a curling lip.
- tsunami: a critical alert, a node NotReady outside a maintenance window,
  the API server down, or Prometheus unreachable for 3 minutes. A wall of
  water fills the screens, crashes across all three, and drains.
A new state starts on the next 12 s cycle, so the nodes switch together.

Each screen also carries its node's number, a buoy on the sea, so the right
case can be found even when its node has hung: the panel keeps its last frame.

Against burn-in (brick2000's screen carries the ghost of pironman5's status
page, 2026-12-12): the water is drawn in CRT scanlines, every other row
dark, the edge solid so the shapes still read; the lit rows swap every hour;
and a tide raises and lowers the sea 8 pixels over 20 minutes, so no row
stays lit all day. The number drifts from side to side and rides the tide.
The state goes to /run/brick-sea/state for the LEDs, which follow the wave
in their neon show (brick_neon_leds.py).

pironman5 keeps the fans and the case button; its OLED pages are turned off
(`disable_pironman5_oled`), and this draws the screen over /dev/i2c-1.

    python3 brick_sea.py                                 # run (the systemd unit does this)
    python3 brick_sea.py --off                           # blank the OLED and exit
    python3 brick_sea.py --demo STATE                    # one sea, whatever the cluster (stop the unit first)
    python3 brick_sea.py --preview OUT.png [STATE [T]]   # the three screens as a PNG
    python3 brick_sea.py --disable-pironman5-oled CONFIG # install.sh: pironman5 off the OLED
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import signal
import socket
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

W, H = 128, 64
GAP = 64  # virtual pixels between two cases' screens, so the wave keeps its speed through the gap
CASES = ("sprawl-worker-2", "sprawl-worker-4", "sprawl-worker-1")  # left to right as you face them
SPAN = len(CASES) * W + (len(CASES) - 1) * GAP
CYCLE_S = 12.0
FPS = 20
FULL = (1 << H) - 1
SCANLINES = int("01" * (H // 2), 2)  # the even rows (bit 0 the top)
SCANLINE_SWAP_S = 3600.0
TIDE_PX = 4.0  # up and down from the mean: 8 pixels in all
TIDE_S = 1200.0

# The numbers as strokes: x, y, width, height in a 24x34 box.
DIGIT_W = 24
DIGITS = {
    1: ((9, 0, 7, 34), (3, 5, 6, 6), (2, 28, 21, 6)),
    2: ((0, 0, 24, 6), (17, 0, 7, 20), (0, 14, 24, 6), (0, 14, 7, 20), (0, 28, 24, 6)),
    4: ((0, 0, 7, 20), (0, 14, 24, 6), (15, 0, 7, 34)),
}
DIGIT_TOP = 7  # its top row at mean tide
DIGIT_HALO = 2  # dark pixels round it, so it reads over the water
DRIFT_S = 1200.0  # across the screen and back

PROMETHEUS = "https://prometheus.brick.nozdormu.cloud"
POLL_S = 30.0
UNREACHABLE_S = 180.0  # Prometheus silent this long: the cluster is red
STATE_FILE = Path("/run/brick-sea/state")
QUERIES = {
    "critical": 'count(ALERTS{alertstate="firing",severity="critical"})',
    "nodes_down": 'count((kube_node_status_condition{condition="Ready",status="true"} == 0)'
                  ' unless on(node) (brick_maintenance_until_seconds > time()))',
    "api_down": 'count(up{job="apiserver"} == 0)',
    "warning": 'count(ALERTS{alertstate="firing",severity="warning"})',
}

I2C_DEV = "/dev/i2c-1"
I2C_ADDR = 0x3C
I2C_SLAVE = 0x0703
# SSD1306 128x64 setup, as pironman5 sends it, at full contrast (hosts.md, sprawl-worker-1).
INIT = bytes((
    0xAE, 0xD5, 0x80, 0xA8, 0x3F, 0xD3, 0x00, 0x40, 0x8D, 0x14,
    0x20, 0x00, 0xA1, 0xC8, 0xDA, 0x12, 0x81, 0xFF, 0xD9, 0xF1,
    0xDB, 0x40, 0xA4, 0xA6, 0xAF,
))
REINIT_S = 30.0  # pironman5 turns the panel off when it restarts: say it all again now and then
USAGE = ("usage: brick_sea.py [--off | --demo STATE | --preview OUT.png [STATE [T]]"
         " | --disable-pironman5-oled CONFIG]")


@dataclass(frozen=True)
class Sea:
    level: float     # still water, pixels up from the bottom
    chop: float      # the ripples' height
    crest: float     # the wave's height above the water
    back: float      # how far the wave's back slope reaches
    front: float     # its face: smaller is steeper
    cross_s: float   # seconds for the crest to cross every screen
    curl: float      # the lip's radius (0: no lip)


SEAS = {
    "calm": Sea(level=12, chop=1.5, crest=12, back=90, front=70, cross_s=CYCLE_S, curl=0),
    "big": Sea(level=14, chop=3.0, crest=30, back=70, front=10, cross_s=8.0, curl=11),
    "tsunami": Sea(level=16, chop=4.0, crest=40, back=130, front=9, cross_s=5.0, curl=18),
}
STATES = tuple(SEAS)  # mildest first


def sea_state(counts: dict[str, float] | None) -> str:
    """The sea for these query answers; None means Prometheus can't be reached."""
    if counts is None:
        return "tsunami"
    if any(counts.get(k, 0) > 0 for k in ("critical", "nodes_down", "api_down")):
        return "tsunami"
    if counts.get("warning", 0) > 0:
        return "big"
    return "calm"


# The wave ------------------------------------------------------------------

def crest_x(t: float, sea: Sea) -> float:
    """Where the crest is, in sea pixels (0 is sprawl-worker-2's left edge)."""
    start, end = -sea.front * 3, SPAN + sea.back
    u = (t % CYCLE_S) / sea.cross_s
    return start + (end - start) * u if u < 1 else end + SPAN  # crossed: out of sight


def surface(x: float, t: float, sea: Sea) -> float:
    """The water's height at sea pixel x, in pixels up from the bottom."""
    d = x - crest_x(t, sea)
    width = sea.back if d < 0 else sea.front
    swell = sea.crest * math.exp(-((d / width) ** 2))
    ripples = sea.chop * (0.6 * math.sin(2 * math.pi * (x / 37 - t / 3.1))
                          + 0.4 * math.sin(2 * math.pi * (x / 23 + t / 4.7)))
    return sea.level + tide(t) + swell + ripples


def tide(t: float) -> float:
    return TIDE_PX * math.sin(2 * math.pi * t / TIDE_S)


def scanlines(lit: int, t: float) -> int:
    """Every other row of the lit pixels, the top two rows of each run solid."""
    edge = lit & ~((lit << 1) & (lit << 2))  # a row with an unlit row one or two above it
    rows = SCANLINES if int(t // SCANLINE_SWAP_S) % 2 == 0 else SCANLINES << 1
    return (edge | (lit & rows)) & FULL


def case_left(case: int) -> int:
    return case * (W + GAP)


def span(top: float, bottom: float) -> int:
    """The bits of rows top..bottom (fractional, clipped) in one column."""
    y0, y1 = max(0, round(top)), min(H, round(bottom))
    return ((1 << (y1 - y0)) - 1) << y0 if y1 > y0 else 0


def _disc(column_x: float, cx: float, cy: float, r: float) -> int:
    dx = column_x - cx
    if r <= 0 or abs(dx) >= r:
        return 0
    half = math.sqrt(r * r - dx * dx)
    return span(cy - half, cy + half)


def columns(t: float, state: str, case: int) -> list[int]:
    """One screen's 128 columns, each a bitmask of its lit rows (bit 0 the top)."""
    sea = SEAS[state]
    left = case_left(case)
    c = crest_x(t, sea)
    top = H - surface(c, t, sea)  # the crest's top row
    r = sea.curl
    cols = []
    for i in range(W):
        x = left + i
        col = span(H - surface(x + 0.5, t, sea), H)
        if r:
            # The lip: a disc thrown forward off the crest, the barrel bitten out under it.
            col |= _disc(x + 0.5, c + 0.4 * r, top + 0.9 * r, r)
            col &= ~_disc(x + 0.5, c + 1.25 * r, top + 1.55 * r, 0.85 * r)
        cols.append(scanlines(col & FULL, t))
    return cols


def drift(t: float) -> int:
    """The number's left column: across the screen and back, at a steady pace."""
    there_and_back = abs(2 * (t % DRIFT_S) / DRIFT_S - 1)
    margin = DIGIT_HALO
    return margin + round(there_and_back * (W - DIGIT_W - 2 * margin))


def numbered(cols: list[int], t: float, number: int) -> list[int]:
    """The sea with the node's number over it, solid in a dark outline."""
    left, top = drift(t), DIGIT_TOP - round(tide(t))
    digit, halo = [0] * W, [0] * W
    for x, y, width, height in DIGITS[number]:
        for column in range(left + x, left + x + width):
            digit[column] |= span(top + y, top + y + height)
        for column in range(left + x - DIGIT_HALO, left + x + width + DIGIT_HALO):
            halo[column] |= span(top + y - DIGIT_HALO, top + y + height + DIGIT_HALO)
    return [(col & ~dark) | lit for col, dark, lit in zip(cols, halo, digit, strict=True)]


def screen(t: float, state: str, case: int) -> list[int]:
    """All of one case's screen: the sea, and the number its node's name ends in."""
    return numbered(columns(t, state, case), t, int(CASES[case].rpartition("-")[2]))


def surge(t: float, state: str, case: int) -> float:
    """How much of the wave is on this case now, 0 to 1: the LEDs swell with it."""
    sea = SEAS[state]
    middle = case_left(case) + W / 2
    d = middle - crest_x(t, sea)
    width = sea.back if d < 0 else sea.front
    return math.exp(-((d / max(width, W / 2)) ** 2))


def to_pages(cols: list[int]) -> bytes:
    """SSD1306 memory order: 8 pages of 8 rows, each a byte per column (LSB the top row)."""
    return bytes((col >> (8 * p)) & 0xFF for p in range(H // 8) for col in cols)


# The state ------------------------------------------------------------------

class Prometheus:
    def __init__(self, url: str = PROMETHEUS, timeout: float = 5.0):
        self.url, self.timeout = url, timeout

    def count(self, promql: str) -> float:
        qs = urllib.parse.urlencode({"query": promql})
        with urllib.request.urlopen(f"{self.url}/api/v1/query?{qs}", timeout=self.timeout) as resp:
            body = json.load(resp)
        if body.get("status") != "success":
            raise RuntimeError(body.get("error", "query failed"))
        result = body["data"]["result"]
        return float(result[0]["value"][1]) if result else 0.0


QUERY_ERRORS = (OSError, RuntimeError, ValueError, KeyError, IndexError)


class Watch:
    """The sea state, polled; it changes only at a cycle boundary."""

    def __init__(self, prom: Prometheus, clock: Callable[[], float] = time.time):
        self.prom, self.clock = prom, clock
        self.answered = clock()
        self.wanted = "calm"
        self.cycle: int | None = None
        self.state = "calm"

    def poll(self) -> str:
        try:
            counts = {name: self.prom.count(q) for name, q in QUERIES.items()}
        except QUERY_ERRORS:
            if self.clock() - self.answered >= UNREACHABLE_S:
                self.wanted = sea_state(None)
        else:
            self.answered = self.clock()
            self.wanted = sea_state(counts)
        return self.wanted

    def at(self, t: float) -> str:
        """The state for time t: what was wanted when its cycle began."""
        cycle = int(t // CYCLE_S)
        if cycle != self.cycle:
            self.cycle, self.state = cycle, self.wanted
        return self.state


def write_state(path: Path, state: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)  # a --demo runs without the unit's RuntimeDirectory
    tmp = path.with_suffix(".tmp")
    tmp.write_text(state + "\n")
    tmp.replace(path)


def read_state(path: Path = STATE_FILE, max_age: float = 120.0, clock: Callable[[], float] = time.time) -> str:
    """The sea the OLEDs show, for the LEDs; calm if it's missing or stale."""
    try:
        if clock() - path.stat().st_mtime > max_age:
            return "calm"
        state = path.read_text().strip()
    except OSError:
        return "calm"
    return state if state in SEAS else "calm"


# The screen -----------------------------------------------------------------

class Oled:
    def __init__(self, dev: str = I2C_DEV, addr: int = I2C_ADDR):
        self.fd = os.open(dev, os.O_RDWR)
        fcntl.ioctl(self.fd, I2C_SLAVE, addr)
        self.sent: list[bytes | None] = [None] * (H // 8)
        self.inited = 0.0

    def command(self, cmds: bytes) -> None:
        os.write(self.fd, b"\x00" + cmds)

    def init(self) -> None:
        self.command(INIT)
        self.sent = [None] * (H // 8)
        self.inited = time.monotonic()

    def show(self, pages: bytes) -> None:
        """Send the pages that changed (a full screen is ~90 ms at the bus's 100 kHz)."""
        if time.monotonic() - self.inited > REINIT_S:
            self.init()
        for p in range(H // 8):
            page = pages[p * W:(p + 1) * W]
            if page != self.sent[p]:
                self.command(bytes((0x21, 0, W - 1, 0x22, p, p)))
                os.write(self.fd, b"\x40" + page)
                self.sent[p] = page

    def off(self) -> None:
        self.init()
        self.show(bytes(W * H // 8))
        self.command(b"\xae")


def which_case(hostname: str) -> int:
    name = hostname.split(".")[0]
    if name not in CASES:
        raise ValueError(f"{name} isn't one of the cases {CASES}")
    return CASES.index(name)


def run(off: bool = False, demo: str | None = None) -> int:
    oled = Oled()
    if off:
        oled.off()
        return 0
    try:
        case = which_case(socket.gethostname())
    except ValueError as e:
        raise SystemExit(f"brick_sea.py: {e}") from e

    def stop(*_):
        oled.off()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    watch = Watch(Prometheus())
    if demo:
        watch.wanted = demo
    else:
        def poller():
            while True:
                watch.poll()
                time.sleep(POLL_S)

        threading.Thread(target=poller, daemon=True).start()
    oled.init()
    shown = None
    step = 1.0 / FPS
    while True:
        t = time.time()
        state = watch.at(t)
        if state != shown:
            write_state(STATE_FILE, state)
            shown = state
        oled.show(to_pages(screen(t, state, case)))
        time.sleep(step - (time.time() % step))


# Install and preview ---------------------------------------------------------

def disable_pironman5_oled(path: Path) -> bool:
    """Turn pironman5's OLED pages off in its config.json; True if it changed."""
    config = json.loads(path.read_text())
    system = config["system"]
    if system.get("oled_enable") is False:
        return False
    system["oled_enable"] = False
    path.write_text(json.dumps(config, indent=4) + "\n")
    return True


def png(path: Path, t: float, state: str, scale: int = 3) -> None:
    """The three screens side by side, the gaps grey, as a PNG (stdlib only)."""
    screens = [screen(t, state, case) for case in range(len(CASES))]
    rows = []
    for y in range(H):
        row = bytearray()
        for case, cols in enumerate(screens):
            if case:
                row += b"\x40" * GAP
            row += bytes(255 if col >> y & 1 else 0 for col in cols)
        wide = bytes(b for b in row for _ in range(scale))
        rows += [wide] * scale
    width, height = len(rows[0]), len(rows)
    raw = b"".join(b"\x00" + r for r in rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def main(argv: list[str]) -> int:
    match argv:
        case ["--disable-pironman5-oled", path]:
            print("changed" if disable_pironman5_oled(Path(path)) else "unchanged")
            return 0
        case ["--preview", out, *rest] if len(rest) <= 2 and (not rest or rest[0] in SEAS):
            state = rest[0] if rest else "calm"
            t = float(rest[1]) if len(rest) > 1 else time.time()
            png(Path(out), t, state)
            return 0
        case ["--demo", state] if state in SEAS:
            return run(demo=state)
        case ["--off"]:
            return run(off=True)
        case []:
            return run()
        case _:
            print(USAGE, file=sys.stderr)
            return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

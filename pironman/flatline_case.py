"""flatline-1's case: a heart monitor on the OLED, the neon show on the LEDs, and the case fans.

flatline-1 (brick2000 until 2027-01-01) is a Batocera emulator in a Pironman 5, so this runs as a
Batocera service (flatline-case) and not under pironman5, which Batocera could start instead.

The screen, 128x64 and burned in with the ghost of pironman5's old status page: its worn pixels
glow dimmer, which shows wherever an area is lit. So the screen stays mostly dark under one bold
trace, or huge letters on the move, and the trace's height drifts so that no row wears again.
- the menu: a resting pulse sweeps across
- a game: its title scrolls past, now and then again, and the pulse follows the CPU's load
- the menu for IDLE_S: the patient flatlines, with a faint blip now and then

The LEDs are the other cases' show (brick_neon_leds.py), dimmed, and flash with every beat.

    python3 flatline_case.py                                   # run (the service does this)
    python3 flatline_case.py --off                             # blank the screen and the LEDs
    python3 flatline_case.py --preview OUT.png [SECONDS [TITLE]]  # the screen at that moment
"""

from __future__ import annotations

import itertools
import math
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

import brick_neon_leds as neon
import brick_sea as sea

W, H = sea.W, sea.H
FPS = 20
SWEEP_S = 2.6  # the trace crosses the screen
GAP_PX = 16  # dark ahead of the sweep
STROKE_PX = 3
PEAK_PX = 34.0
PEAK_AT = 0.30  # where in a beat the tall spike comes
DRIFT_PX, DRIFT_S = 7.0, 1500.0  # the trace's height wanders, against wear
BASELINE_Y = 42.0
REST_BPM, BUSY_BPM = 50.0, 130.0
IDLE_S = 900.0
BLIP_EVERY_S = 20.0
TITLE_PX_S = 70.0
TITLE_EVERY_S = 180.0
FAN_ON_C, FAN_OFF_C = 60.0, 50.0
FAN_PINS = ("6", "5")  # the fans, and their light
GAME_FILE = Path("/var/run/flatline-case/game")
FONTS = (Path(__file__).with_name("TerminusTTF-Bold.ttf"), Path("/usr/share/fonts/dejavu/DejaVuSansMono-Bold.ttf"))
USAGE = "usage: flatline_case.py [--off | --preview OUT.png [SECONDS [TITLE]]]"


def heartbeat(phase: float) -> float:
    """One beat, phase 0-1, as height over the baseline (1 is the peak): P, QRS and T."""
    waves = ((0.16, 0.030, 0.14), (0.265, 0.011, -0.16), (PEAK_AT, 0.014, 1.0), (0.335, 0.012, -0.30), (0.56, 0.050, 0.24))
    return sum(height * math.exp(-(((phase - at) / width) ** 2)) for at, width, height in waves)


def title_of(rom: str) -> str:
    """A ROM's path as a title: "7th Saga, The (U) [!].smc" is "THE 7TH SAGA"."""
    name = re.sub(r"\s*[(\[][^)\]]*[)\]]", "", Path(rom).stem).replace("_", " ").strip()
    name = re.sub(r"^(.*?), (The|A|An)\b", r"\2 \1", name)
    return name.upper()


def title_image(title: str) -> Image.Image:
    """The title as one wide strip, as tall as the screen takes."""
    path = next((font for font in FONTS if font.exists()), None)
    font = ImageFont.truetype(str(path), 54) if path else ImageFont.load_default(54)
    left, top, right, bottom = font.getbbox(title)
    strip = Image.new("1", (max(1, math.ceil(right - left)), H))
    ImageDraw.Draw(strip).text((-left, (H - (bottom - top)) / 2 - top), title, font=font, fill=1)
    return strip


@dataclass
class Monitor:
    """The screen from moment to moment. step() moves it on and returns the frame."""

    load: Callable[[], float] = lambda: 0.0  # the CPU's, 0-1
    clock: float = 0.0
    phase: float = 0.0
    bpm: float = REST_BPM
    beat_age: float = 9.0  # seconds since the last peak, for the LEDs
    game: str = ""
    menu_since: float = 0.0
    strip: Image.Image | None = None
    strip_x: float = 0.0
    next_title: float = 0.0
    column: int = -1  # the one being drawn, and its height so far
    height: float = 0.0
    heights: list[float | None] = field(default_factory=lambda: [None] * W)

    def play(self, game: str) -> None:
        """A game started (its ROM's path), or stopped (empty)."""
        if game == self.game:
            return
        self.game, self.menu_since, self.next_title = game, self.clock, self.clock
        if not game:
            self.strip = None

    @property
    def flat(self) -> bool:
        return not self.game and self.clock - self.menu_since > IDLE_S

    @property
    def head(self) -> int:
        """The column the sweep has reached."""
        return int(self.clock / SWEEP_S * W) % W

    def _beat(self, seconds: float) -> float:
        """Move the heart on and return the trace's height."""
        if self.flat:
            into = self.clock % BLIP_EVERY_S
            self.beat_age += seconds
            return 0.35 * heartbeat(into) if into < 1 else 0.0
        target = REST_BPM + (BUSY_BPM - REST_BPM) * min(1.0, self.load()) if self.game else REST_BPM
        self.bpm += (target - self.bpm) * min(1.0, seconds / 4)
        before = self.phase
        self.phase = (before + seconds * self.bpm / 60) % 1.0
        self.beat_age = 0.0 if before < PEAK_AT <= self.phase else self.beat_age + seconds
        return heartbeat(self.phase)

    def step(self, seconds: float) -> Image.Image:
        steps = max(1, math.ceil(seconds * 200))  # a peak is about 15 ms wide at BUSY_BPM
        for _ in range(steps):
            self.clock += seconds / steps
            height = self._beat(seconds / steps)
            at = self.head
            drift = DRIFT_PX * math.sin(2 * math.pi * self.clock / DRIFT_S)
            if at == self.column and abs(height) < abs(self.height):
                continue  # a column shows the most of what passed through it, so no peak is lost
            self.column, self.height = at, height
            self.heights[at] = BASELINE_Y + drift - PEAK_PX * height
            for ahead in range(1, GAP_PX):
                self.heights[(at + ahead) % W] = None
        if self.game and self.strip is None and self.clock >= self.next_title:
            self.strip, self.strip_x = title_image(title_of(self.game)), float(W)
        if self.strip is not None:
            self.strip_x -= TITLE_PX_S * seconds
            if self.strip_x > -self.strip.width:
                image = Image.new("1", (W, H))
                image.paste(self.strip, (round(self.strip_x), 0))
                return image
            self.strip, self.next_title = None, self.clock + TITLE_EVERY_S
        return self._trace()

    def _trace(self) -> Image.Image:
        image = Image.new("1", (W, H))
        draw = ImageDraw.Draw(image)
        for column, (left, right) in enumerate(itertools.pairwise(self.heights), start=1):
            if left is not None and right is not None:
                draw.line((column - 1, left, column, right), fill=1, width=STROKE_PX)
        head = self.head
        if (height := self.heights[head]) is not None:
            draw.ellipse((head - 3, height - 3, head + 3, height + 3), fill=1)
        return image

    def leds(self, now: float) -> list[neon.Color]:
        """The neon show, low, up to full with each beat; near dark when flatlined."""
        floor, flash = (0.08, 0.0) if self.flat else (0.35, math.exp(-self.beat_age / 0.18))
        level = floor + (1 - floor) * flash
        return [neon.mix(tuple(part * level for part in color), neon.WHITE, 0.35 * flash) for color in neon.frame(now)]


def to_pages(image: Image.Image) -> bytes:
    """SSD1306 memory order: 8 pages of 8 rows, a byte per column, its lowest bit the top row."""
    pixels = image.load()
    return bytes(sum(1 << bit for bit in range(8) if pixels[column, page * 8 + bit])
                 for page in range(H // 8) for column in range(W))


class CpuLoad:
    """The CPU's load since a second ago, 0-1."""

    def __init__(self, path: Path = Path("/proc/stat")) -> None:
        self.path, self.read_at, self.before, self.value = path, 0.0, (0, 0), 0.0

    def __call__(self) -> float:
        if (now := time.monotonic()) - self.read_at >= 1:
            times = [int(part) for part in self.path.read_text().split("\n", 1)[0].split()[1:9]]
            total, idle = sum(times), times[3] + times[4]
            if (passed := total - self.before[0]) > 0:
                self.value = 1 - (idle - self.before[1]) / passed
            self.read_at, self.before = now, (total, idle)
        return self.value


class Fans:
    """The two case fans: on over FAN_ON_C, off under FAN_OFF_C. The cooler's own fan is the kernel's."""

    def __init__(self) -> None:
        self.on: bool | None = None

    def wanted(self, celsius: float) -> bool:
        return celsius >= FAN_ON_C or (self.on is not False and celsius > FAN_OFF_C)

    def update(self) -> None:
        celsius = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
        if (wanted := self.wanted(celsius)) != self.on:
            for pin in FAN_PINS:
                subprocess.run(["pinctrl", "set", pin, "op", "dh" if wanted else "dl"], check=True)
            self.on = wanted


def read_game() -> str:
    try:
        return GAME_FILE.read_text().strip()
    except FileNotFoundError:  # no game running: the hook removes the file
        return ""


def run(off: bool = False) -> int:
    import board  # Batocera has both for its own Pironman support
    import neopixel_spi

    oled = sea.Oled()
    strip = neopixel_spi.NeoPixel_SPI(board.SPI(), neon.COUNT, pixel_order=neopixel_spi.GRB, auto_write=False)

    def blank() -> None:
        strip.fill(0)
        strip.show()
        oled.off()

    def stop(*_: object) -> None:
        blank()
        sys.exit(0)

    if off:
        blank()
        return 0
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    monitor, fans = Monitor(load=CpuLoad()), Fans()
    last, checked = time.monotonic(), 0.0
    while True:
        now = time.monotonic()
        if now - checked >= 1:
            monitor.play(read_game())
            fans.update()
            checked = now
        frame = monitor.step(min(0.5, now - last))
        last = now
        for number, color in enumerate(monitor.leds(time.time())):
            strip[number] = neon.to_pixel(color)
        try:
            strip.show()
            oled.show(to_pages(frame))
        except OSError as error:  # a loose ribbon cable: keep the fans going and try again
            print(f"flatline-case: {error}", file=sys.stderr, flush=True)
            oled.inited = -math.inf
            time.sleep(1)
        time.sleep(max(0.0, 1 / FPS - (time.monotonic() - now)))


def preview(path: Path, seconds: float, title: str) -> None:
    monitor = Monitor(load=lambda: 0.5)
    frame = monitor.step(0)
    for number in range(round(seconds * FPS)):
        if number == FPS:
            monitor.play(title)
        frame = monitor.step(1 / FPS)
    frame.convert("L").resize((W * 4, H * 4), Image.Resampling.NEAREST).save(path)


def main(argv: list[str]) -> int:
    match argv:
        case []:
            return run()
        case ["--off"]:
            return run(off=True)
        case ["--preview", out, *rest] if len(rest) <= 2:
            preview(Path(out), float(rest[0]) if rest else 4.0, rest[1] if len(rest) > 1 else "")
            return 0
        case _:
            print(USAGE, file=sys.stderr)
            return 2


if __name__ == "__main__":
    os.nice(5)  # a game comes first
    sys.exit(main(sys.argv[1:]))

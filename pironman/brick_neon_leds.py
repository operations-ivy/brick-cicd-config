"""The Pironman case LEDs in the Retro CRT accents, in step on every node.

Every frame is a pure function of the wall clock, and the nodes are
NTP-synced, so brick2000, sprawl-worker-1 and sprawl-worker-2 show the same frame at the
same moment without talking to each other; bricktop's HUE 2 strip runs the
same show through bricktop-hub (`frame(t, count)` for its 10 LEDs).
On the cases the show also rides the sea on their OLEDs (brick_sea.py): as
the wave passes a case, its LEDs swell with it, and the sea's state tints
the show, the timing never changing (`sea`).
pironman5 keeps the fans and the OLED; its own LED driver is idled
(`idle_pironman5`: rgb_led_count 0, so it sends no pixels; with rgb_enable
false alone it still blanks them every second).

    python3 brick_neon_leds.py                          # run (the systemd unit does this)
    python3 brick_neon_leds.py --off                    # blank the LEDs and exit
    python3 brick_neon_leds.py --idle-pironman5 CONFIG  # install.sh: idle pironman5's LEDs

The show, on a 32 s cycle:
- the theme's four accents (blue, cyan, violet, pink; homelab-context docs/theme.md,
  at LED saturation) flow round the case, one lap per 4 s
- a synthwave pulse, two beats every 2 s
- once a cycle, a half-second glitch: LEDs stutter to white, pink or off,
  from a random seeded by the clock, so the nodes glitch together
- at the top of each minute, a cyan sweep across all the LEDs

The sea, over the show (the pulse, glitch and sweep keep their timing):
- calm: the show as it is, a little brighter as the swell passes
- big: the passing wave washes the LEDs cyan, its crest to white foam
- tsunami: a pink undertone throughout, and the wall of water goes white
"""

from __future__ import annotations

import json
import math
import random
import signal
import socket
import sys
import time
from pathlib import Path

COUNT = 4
FPS = 40
BRIGHTNESS = 0.55  # of full: the LEDs are bright and the case is translucent
GAMMA = 2.2
# The theme's accents, pushed to full saturation (pastels go white on an LED).
PALETTE = (
    (0x00, 0x8C, 0xFF),  # blue    #3e9fe1
    (0x00, 0xE5, 0xFF),  # cyan    #5fc4e8
    (0x8A, 0x2B, 0xFF),  # violet  #9b60e4
    (0xFF, 0x1F, 0x6E),  # pink    #e07a90
)
WHITE = (0xD4, 0xE3, 0xF5)  # the theme's brightest text
OFF = (0, 0, 0)
LAP_S = 4.0
CYCLE_S = 32.0
GLITCH_S = 0.5
SWEEP_S = 0.8
STATE_EVERY_S = 1.0  # how often the run loop reads the sea's state
USAGE = "usage: brick_neon_leds.py [--off | --idle-pironman5 CONFIG]"

Color = tuple[float, float, float]  # brick2000 runs pironman5 on Python 3.11


def mix(a: Color, b: Color, f: float) -> Color:
    return tuple(x + (y - x) * f for x, y in zip(a, b))


def gradient(pos: float) -> Color:
    """The palette as a loop: pos 0..1 runs blue, cyan, violet, pink, blue."""
    pos = (pos % 1.0) * len(PALETTE)
    i = int(pos)
    f = pos - i
    f = f * f * (3 - 2 * f)  # smoothstep: linger on each accent
    return mix(PALETTE[i], PALETTE[(i + 1) % len(PALETTE)], f)


def pulse(t: float) -> float:
    """Two quick beats every 2 s, between 0.6 and 1."""
    phase = t % 2.0
    beat = math.exp(-(phase / 0.12) ** 2) + 0.7 * math.exp(-((phase - 0.3) / 0.12) ** 2)
    return 0.6 + 0.4 * min(1.0, beat)


def glitch_start(cycle: int) -> float:
    """When in its cycle the glitch starts, the same on every node."""
    return random.Random(f"glitch-{cycle}").uniform(6.0, CYCLE_S - 6.0)


def sea(led: Color, state: str, surge: float) -> Color:
    """One LED of the show under the sea's state, as much of the wave on it as surge (0-1)."""
    match state:
        case "big":
            led = mix(led, PALETTE[1], 0.6 * surge)
            return mix(led, WHITE, 0.6 * max(0.0, surge - 0.75) / 0.25)
        case "tsunami":
            return mix(mix(led, PALETTE[3], 0.35), WHITE, 0.7 * surge)
        case _:  # brighter, never past full, so the hue holds
            lift = min(1 + 0.2 * surge, 255.0 / max(max(led), 1.0))
            return tuple(c * lift for c in led)


def frame(t: float, count: int = COUNT, state: str = "calm", surge: float = 0.0) -> list[Color]:
    """`count` LEDs' colors at wall-clock time t (0-255 floats, before gamma).

    The timing is the same for any count, so a longer strip stays in step.
    The defaults are the show without the sea (bricktop's strip).
    """
    level = pulse(t)
    leds = [sea(tuple(c * level for c in gradient(t / LAP_S + i / count)), state, surge)
            for i in range(count)]

    since_minute = t % 60.0
    if since_minute < SWEEP_S:
        head = since_minute / SWEEP_S * (count + 1) - 0.5
        leds = [mix(led, PALETTE[1], max(0.0, 1 - abs(i - head))) for i, led in enumerate(leds)]

    cycle = int(t // CYCLE_S)
    into = t - cycle * CYCLE_S - glitch_start(cycle)
    if 0 <= into < GLITCH_S:
        rng = random.Random(f"tick-{int(t * 25)}")  # a new stutter every 40 ms
        leds = [rng.choice((WHITE, PALETTE[3], OFF, led)) for led in leds]
    return leds


def to_pixel(color: Color) -> tuple[int, int, int]:
    return tuple(round(255 * ((c / 255) ** GAMMA) * BRIGHTNESS) for c in color)


def idle_pironman5(path: Path) -> bool:
    """Turn pironman5's own LED driver off in its config.json; True if it changed.
    Its CLI refuses rgb_led_count 0 (rgb_led_count_min), so the file it is."""
    config = json.loads(path.read_text())
    system = config["system"]
    if system.get("rgb_led_count") == 0 and system.get("rgb_enable") is False:
        return False
    system |= {"rgb_led_count": 0, "rgb_enable": False}
    path.write_text(json.dumps(config, indent=4) + "\n")
    return True


def run(off: bool) -> int:
    # Imported here, not at the top: the tests and --idle-pironman5 run
    # without the LED libraries (only pironman5's venv has them).
    import board
    import neopixel_spi as neopixel

    import brick_sea  # installed beside this file on the cases

    strip = neopixel.NeoPixel_SPI(board.SPI(), COUNT, pixel_order=neopixel.GRB, auto_write=False)

    def blank(*_):
        strip.fill(0)
        strip.show()
        sys.exit(0)

    if off:
        blank()
    signal.signal(signal.SIGTERM, blank)
    signal.signal(signal.SIGINT, blank)
    case = brick_sea.which_case(socket.gethostname())
    step = 1.0 / FPS
    state, read_at = "calm", 0.0
    while True:
        t = time.time()
        if t - read_at >= STATE_EVERY_S:
            state, read_at = brick_sea.read_state(), t
        for i, color in enumerate(frame(t, state=state, surge=brick_sea.surge(t, state, case))):
            strip[i] = to_pixel(color)
        strip.show()
        # Sleep to the next frame boundary on the wall clock, so nodes stay in phase.
        time.sleep(step - (time.time() % step))


def main(argv: list[str]) -> int:
    match argv:
        case ["--idle-pironman5", path]:
            print("changed" if idle_pironman5(Path(path)) else "unchanged")
            return 0
        case ["--off"]:
            return run(off=True)
        case []:
            return run(off=False)
        case _:
            print(USAGE, file=sys.stderr)
            return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

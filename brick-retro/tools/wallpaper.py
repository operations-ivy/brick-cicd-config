"""RetroArch's menu wallpaper for brick9000, drawn like the board it opens
over (brick-status's page since the redesign, #45: its CSS tokens, grid,
raster, wordmark and panels):

- near-black void with the board's grid, a header band and a footer band;
- the SPRAWL//NET wordmark in the footer, cyan with "//" in magenta, and the
  logo's magenta/cyan offset and glow, in a chunky pixel font;
- the CRT panel on the right, under its magenta label, where XMB draws a
  game's box art;
- the board's vignette, and its raster (a dark line every 3 px) over it all.

XMB draws its title, clock, icons and lists over this, in VT323 and the
board's text colour (retroarch.cfg).

Each console's tab gets its own copy (XMB's dynamic wallpapers: it loads
`wallpapers/<playlist name>.png` on a playlist's tab and while browsing its
games, and this one everywhere else): the console's name centred in the
header, big and in its own colour, and the grid and band edges tinted to
match, so the console shows at a glance (the user, 2026-12-04).

Rerun after changing it; tests check the committed PNGs match:

    python3 brick-retro/tools/wallpaper.py
"""

import math
import struct
import zlib
from pathlib import Path
from typing import NamedTuple

OUT = Path(__file__).resolve().parents[2] / "brick9000/retroarch/wallpaper.png"
CONSOLE_DIR = OUT.parent / "wallpapers"  # retroarch.cfg's dynamic_wallpapers_directory
W, H = 1152, 864  # brick9000's screen

Color = tuple[int, int, int]

# brick-status's CSS tokens (static/index.html, :root).
VOID = (0x04, 0x05, 0x0A)
PANEL = (0x0A, 0x0E, 0x19)
EDGE = (0x1A, 0x24, 0x42)
GRID = (0x0E, 0x16, 0x30)
GLASS = (0x02, 0x03, 0x06)  # .crt .glass
CYAN = (0x00, 0xEA, 0xFF)
MAGENTA = (0xFF, 0x2B, 0xD6)

GRID_PX = 64  # the board's 2.2em grid at its font size on this screen
HEADER, FOOTER = 66, 792  # the header band's bottom, the footer band's top
LABEL_SCALE = 3  # the panel labels' pixel size
CONSOLE_SCALE = 6  # the console's name in the footer


class Console(NamedTuple):
    name: str  # shown in the footer
    colour: Color


# Each playlist's wallpaper: the name shown and its colour (bright on the
# void). Keys are the playlist names (brick_retro.games.SYSTEMS' `playlist`,
# and videos.py's MOVIES and TV); a test checks every one has an entry.
CONSOLES: dict[str, Console] = {
    "Nintendo - Nintendo Entertainment System": Console("NES", (0xFF, 0x3B, 0x4E)),
    "Nintendo - Super Nintendo Entertainment System": Console("SUPER NES", (0xB0, 0x7C, 0xFF)),
    "Nintendo - Game Boy": Console("GAME BOY", (0x9B, 0xE5, 0x4A)),
    "Nintendo - Game Boy Color": Console("GAME BOY COLOR", (0xFF, 0xC8, 0x2E)),
    "Nintendo - Game Boy Advance": Console("GAME BOY ADVANCE", (0x7C, 0x8C, 0xFF)),
    "Sega - Mega Drive - Genesis": Console("GENESIS", (0x2E, 0x8B, 0xFF)),
    "Sega - Master System - Mark III": Console("MASTER SYSTEM", (0xFF, 0x6A, 0x3D)),
    "Sega - Game Gear": Console("GAME GEAR", (0x3D, 0xE0, 0xC8)),
    "NEC - PC Engine - TurboGrafx 16": Console("TURBOGRAFX-16", (0xFF, 0x8C, 0x1A)),
    "Sony - PlayStation": Console("PLAYSTATION", (0xD0, 0xD8, 0xF0)),
    "Sega - Mega-CD - Sega CD": Console("SEGA CD", (0x46, 0xC8, 0xFF)),
    "Sega - 32X": Console("SEGA 32X", (0xFF, 0xE1, 0x3D)),
    "Sony - PlayStation Portable": Console("PSP", (0x5E, 0x9E, 0xFF)),
    "Sega - Dreamcast": Console("DREAMCAST", (0xFF, 0x5A, 0x2A)),
    "SNK - Neo Geo": Console("NEO GEO", (0xFF, 0xB3, 0x00)),
    "DOS": Console("DOS", (0x33, 0xFF, 0x66)),
    "Movies": Console("MOVIES", (0xFF, 0x2B, 0xD6)),
    "TV": Console("TV", (0x00, 0xEA, 0xFF)),
}

# A 5x7 pixel font: capitals, digits, space and a little punctuation.
GLYPHS = {
    "A": ["01110", "10001", "10001", "11111", "10001", "10001", "10001"],
    "B": ["11110", "10001", "10001", "11110", "10001", "10001", "11110"],
    "C": ["01110", "10001", "10000", "10000", "10000", "10001", "01110"],
    "D": ["11100", "10010", "10001", "10001", "10001", "10010", "11100"],
    "E": ["11111", "10000", "10000", "11110", "10000", "10000", "11111"],
    "F": ["11111", "10000", "10000", "11110", "10000", "10000", "10000"],
    "G": ["01110", "10001", "10000", "10111", "10001", "10001", "01111"],
    "H": ["10001", "10001", "10001", "11111", "10001", "10001", "10001"],
    "I": ["01110", "00100", "00100", "00100", "00100", "00100", "01110"],
    "J": ["00111", "00010", "00010", "00010", "00010", "10010", "01100"],
    "K": ["10001", "10010", "10100", "11000", "10100", "10010", "10001"],
    "L": ["10000", "10000", "10000", "10000", "10000", "10000", "11111"],
    "M": ["10001", "11011", "10101", "10101", "10001", "10001", "10001"],
    "N": ["10001", "11001", "10101", "10011", "10001", "10001", "10001"],
    "O": ["01110", "10001", "10001", "10001", "10001", "10001", "01110"],
    "P": ["11110", "10001", "10001", "11110", "10000", "10000", "10000"],
    "Q": ["01110", "10001", "10001", "10001", "10101", "10010", "01101"],
    "R": ["11110", "10001", "10001", "11110", "10100", "10010", "10001"],
    "S": ["01111", "10000", "10000", "01110", "00001", "00001", "11110"],
    "T": ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
    "U": ["10001", "10001", "10001", "10001", "10001", "10001", "01110"],
    "V": ["10001", "10001", "10001", "10001", "10001", "01010", "00100"],
    "W": ["10001", "10001", "10001", "10101", "10101", "10101", "01010"],
    "X": ["10001", "10001", "01010", "00100", "01010", "10001", "10001"],
    "Y": ["10001", "10001", "01010", "00100", "00100", "00100", "00100"],
    "Z": ["11111", "00001", "00010", "00100", "01000", "10000", "11111"],
    "0": ["01110", "10001", "10011", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00001", "00010", "00100", "01000", "11111"],
    "3": ["11111", "00010", "00100", "00010", "00001", "10001", "01110"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
    "6": ["00110", "01000", "10000", "11110", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
    " ": ["00000"] * 7,
    "-": ["00000", "00000", "00000", "11111", "00000", "00000", "00000"],
    "/": ["00001", "00010", "00010", "00100", "01000", "01000", "10000"],
}


def mix(a: Color, b: Color, t: float) -> Color:
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def width(s: str, scale: int) -> int:
    return len(s) * 6 * scale - scale


def label_height(scale: int = LABEL_SCALE) -> int:
    """A label chip's height: the 7-row letters and their padding above and below."""
    return 7 * scale + 4 * scale


class Canvas:
    def __init__(self) -> None:
        self.px = [[VOID] * W for _ in range(H)]

    def rect(self, x0: int, y0: int, x1: int, y1: int, c: Color) -> None:
        for y in range(max(0, y0), min(H, y1)):
            row = self.px[y]
            for x in range(max(0, x0), min(W, x1)):
                row[x] = c

    def blend(self, x0: int, y0: int, x1: int, y1: int, c: Color, t: float) -> None:
        for y in range(max(0, y0), min(H, y1)):
            row = self.px[y]
            for x in range(max(0, x0), min(W, x1)):
                row[x] = mix(row[x], c, t)

    def frame(self, x0: int, y0: int, x1: int, y1: int, c: Color, thickness: int = 2) -> None:
        self.rect(x0, y0, x1, y0 + thickness, c)
        self.rect(x0, y1 - thickness, x1, y1, c)
        self.rect(x0, y0, x0 + thickness, y1, c)
        self.rect(x1 - thickness, y0, x1, y1, c)

    def text(self, s: str, x: int, y: int, scale: int, colour: Color,
             colours: dict[int, Color] | None = None) -> None:
        """Pixel-font text; `colours` gives some letters their own (the "//")."""
        colours = colours or {}
        for i, ch in enumerate(s):
            c = colours.get(i, colour)
            cx = x + i * 6 * scale
            for gy, row in enumerate(GLYPHS[ch]):
                for gx, on in enumerate(row):
                    if on == "1":
                        self.rect(cx + gx * scale, y + gy * scale, cx + (gx + 1) * scale, y + (gy + 1) * scale, c)

    def glow(self, x0: int, y0: int, x1: int, y1: int, c: Color, radius: int, strength: float) -> None:
        """A soft halo around a box, like the board's text-shadow glow."""
        for y in range(max(0, y0 - radius), min(H, y1 + radius)):
            row = self.px[y]
            dy = max(y0 - y, 0, y - y1 + 1)
            for x in range(max(0, x0 - radius), min(W, x1 + radius)):
                dx = max(x0 - x, 0, x - x1 + 1)
                d = math.hypot(dx, dy)
                if d < radius:
                    row[x] = mix(row[x], c, strength * (1 - d / radius) ** 2)

    def vignette(self) -> None:
        """Dark from 60% of the way to the corners out, like the board's."""
        corner = math.sqrt(2)
        for y in range(H):
            row = self.px[y]
            dy = (y - H / 2) / (H / 2)
            for x in range(W):
                r = math.hypot((x - W / 2) / (W / 2), dy) / corner
                if r > 0.6:
                    row[x] = mix(row[x], (0, 0, 0), 0.6 * (r - 0.6) / 0.4)

    def raster(self) -> None:
        """The board's scanlines: a dark line every 3 px."""
        for y in range(0, H, 3):
            row = self.px[y]
            for x in range(W):
                row[x] = mix(row[x], (0, 0, 0), 0.28)


def wordmark(c: Canvas, s: str, x: int, y: int, scale: int) -> None:
    """The board's .logo: cyan, "//" in magenta, a magenta copy offset right,
    a cyan one offset left (text-shadow 0.06em each way), and a cyan glow."""
    slashes = {i: MAGENTA for i, ch in enumerate(s) if ch == "/"}
    off = max(1, scale // 2)
    c.glow(x, y, x + width(s, scale), y + 7 * scale, CYAN, 3 * scale, 0.35)
    c.text(s, x + off, y, scale, MAGENTA)
    c.text(s, x - off, y, scale, CYAN)
    c.text(s, x, y, scale, CYAN, slashes)


def label(c: Canvas, s: str, x: int, y: int, colour: Color, scale: int = LABEL_SCALE) -> None:
    """A panel's label chip (.panel > h2): the colour as a block, the text dark on it."""
    pad = scale * 2
    c.rect(x, y, x + width(s, scale) + 2 * pad, y + label_height(scale), colour)
    c.text(s, x + pad, y + pad, scale, VOID)


def console_name(c: Canvas, s: str, colour: Color) -> None:
    """A console's name, centred in the header band: its colour, with the
    wordmark's glow. XMB leaves the band's middle empty (its title is at the
    left, the clock at the right); its game lists scroll into the footer."""
    scale = CONSOLE_SCALE
    x = (W - width(s, scale)) // 2
    y = (HEADER - 7 * scale) // 2
    c.glow(x, y, x + width(s, scale), y + 7 * scale, colour, 3 * scale, 0.3)
    c.text(s, x, y, scale, colour)


def draw(console: Console | None = None) -> Canvas:
    """The menu's wallpaper; with a console (CONSOLES' name and colour), its tab's."""
    c = Canvas()
    grid, edge = GRID, EDGE
    if console:
        grid, edge = mix(GRID, console.colour, 0.3), mix(EDGE, console.colour, 0.5)

    # The board's grid on the void.
    for x in range(0, W, GRID_PX):
        c.rect(x, 0, x + 1, H, grid)
    for y in range(0, H, GRID_PX):
        c.rect(0, y, W, y + 1, grid)

    # Header and footer bands, as on the board: near-opaque void over the grid,
    # a 2 px edge between them and the rest.
    c.blend(0, 0, W, HEADER, VOID, 0.85)
    c.rect(0, HEADER, W, HEADER + 2, edge)
    c.rect(0, FOOTER, W, FOOTER + 2, edge)
    c.blend(0, FOOTER + 2, W, H, VOID, 0.85)

    # The CRT panel on the right, where XMB puts a game's box art: the board's
    # panel (fill, 2 px edge), its magenta label, and the dark glass inside.
    # XMB draws box art at about x 781-1138, y 240-600 on this screen; the
    # label stays below XMB's row of icons (to y 200).
    x0, y0, x1, y1 = 768, 226, 1148, 776
    c.rect(x0, y0, x1, y1, PANEL)
    c.frame(x0, y0, x1, y1, EDGE)
    label(c, "CRT", x0 + 16, y0 - 16, MAGENTA)
    c.rect(x0 + 8, y0 + 22, x1 - 8, y1 - 8, GLASS)
    c.frame(x0 + 8, y0 + 22, x1 - 8, y1 - 8, EDGE, 1)

    # The vignette, under the wordmark so it stays bright.
    c.vignette()

    # The wordmark in the footer, right-aligned, with ARCADE in a magenta chip.
    scale = 5
    mark = "SPRAWL//NET"
    band = H - FOOTER - 2
    mx = W - 32 - width(mark, scale)
    wordmark(c, mark, mx, FOOTER + 2 + (band - 7 * scale) // 2, scale)
    gap = 44  # between the chip and the wordmark
    label(c, "ARCADE", mx - gap - width("ARCADE", LABEL_SCALE), FOOTER + 2 + (band - label_height()) // 2, MAGENTA)
    if console:
        console_name(c, console.name, console.colour)

    # The raster over everything.
    c.raster()
    return c


def png(rows) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\x00" + bytes(v for p in row for v in p) for row in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def image(playlist: str | None = None) -> bytes:
    """The menu's wallpaper, or a playlist's (a CONSOLES key)."""
    return png(draw(CONSOLES[playlist] if playlist else None).px)


def console_path(playlist: str) -> Path:
    return CONSOLE_DIR / f"{playlist}.png"


if __name__ == "__main__":
    OUT.write_bytes(image())
    print(f"wrote {OUT}")
    CONSOLE_DIR.mkdir(exist_ok=True)
    for playlist in CONSOLES:
        console_path(playlist).write_bytes(image(playlist))
    print(f"wrote {len(CONSOLES)} console wallpapers in {CONSOLE_DIR}")

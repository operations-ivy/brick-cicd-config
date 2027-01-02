"""The menu's pieces as pictures (Pillow): the list, the header, the title, the playing bar.

Each is drawn only when what it says changes; screen.py keeps them as textures
and moves them. The look is brick-status's: VT323, neon on black.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .library import Title
from .menu import Menu

WIDTH, HEIGHT = 1152, 864  # the cabinet's screen
ROWS, ROW_HEIGHT = 12, 53
VOID, PANEL, EDGE, TEXT, DIM = (4, 5, 10), (10, 14, 25), (26, 36, 66), (201, 243, 255), (127, 155, 189)
CYAN, MAGENTA, GREEN, AMBER, WHITE = (0, 234, 255), (255, 43, 214), (57, 255, 106), (255, 179, 0), (255, 255, 255)
UNLIT = (28, 42, 85)
# The font has no arrows; these are in a 14 by 16 box.
ARROWS = {"↑": ((7, 1), (14, 14), (0, 14)), "↓": ((0, 2), (14, 2), (7, 15)),
          "←": ((0, 8), (13, 1), (13, 15)), "→": ((14, 8), (1, 1), (1, 15))}
FONT = Path(__file__).resolve().parents[2] / "brick9000/retroarch/fonts/VT323-Regular.ttf"


@lru_cache(maxsize=16)
def font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT), size)


def canvas(width: int, height: int, fill: tuple = (0, 0, 0, 0)) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    image = Image.new("RGBA", (width, height), fill)
    return image, ImageDraw.Draw(image)


def clock(seconds: float) -> str:
    whole = max(0, int(seconds))
    return f"{whole // 3600}:{whole // 60 % 60:02}:{whole % 60:02}"


def length(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes // 60}h{minutes % 60:02}m" if minutes >= 60 else f"{minutes}m"


@lru_cache(maxsize=2048)
def fitted(text: str, size: int, width: int) -> str:
    """The text, cut with an ellipsis if it's wider than width."""
    if font(size).getlength(text) <= width:
        return text
    while text and font(size).getlength(text + "...") > width:
        text = text[:-1]
    return text.rstrip(" -") + "..."


def wrapped(text: str, size: int, width: int, lines: int) -> list[str]:
    rows = [""]
    for word in text.split():
        longer = f"{rows[-1]} {word}".strip()
        if rows[-1] and len(rows) < lines and font(size).getlength(longer) > width:
            rows.append(word)
        else:
            rows[-1] = longer  # the last line takes the rest and is cut
    return [fitted(row, size, width) for row in rows]


def note(title: Title) -> tuple[str, tuple]:
    """What the right of a row says."""
    if title.is_show:
        return str(len(title.episodes)), DIM
    if title.at:
        return f"{max(1, round((title.seconds - title.at) / 60))}m left", AMBER
    return length(title.seconds) if title.seconds else "", DIM


def tab(menu: Menu) -> str:
    if menu.show:
        return f"{menu.show.name}, {len(menu.items)} episodes"
    return f"{len(menu.items)} {'shows' if menu.on_shows else 'films'}"


def listing(menu: Menu) -> Image.Image:
    image, draw = canvas(500, 690, (*PANEL, 200))
    draw.rectangle((0, 0, 499, 689), outline=EDGE, width=2)
    label = fitted(tab(menu), 30, 440)
    draw.rectangle((14, 0, 34 + font(30).getlength(label), 31), fill=CYAN)
    draw.text((24, 0), label, font=font(30), fill=VOID)
    if not menu.items:
        draw.text((24, 60), "No films yet. The list fills in", font=font(33), fill=TEXT)
        draw.text((24, 96), "by itself within half an hour.", font=font(33), fill=TEXT)
    for row, number in enumerate(menu.window(ROWS)):
        title, top = menu.items[number], 42 + row * ROW_HEIGHT
        picked = number == menu.pick
        if picked:
            draw.rectangle((10, top, 489, top + ROW_HEIGHT - 1), fill=(8, 52, 66, 235))
            draw.rectangle((10, top, 16, top + ROW_HEIGHT - 1), fill=CYAN)
        side, color = note(title)
        room = font(27).getlength(side)
        draw.text((478 - room, top + 13), side, font=font(27), fill=color)
        draw.text((29, top + 9), fitted(title.name, 33, int(430 - room)), font=font(33), fill=WHITE if picked else TEXT)
    return image


def header(on_shows: bool, time_of_day: str) -> Image.Image:
    image, draw = canvas(WIDTH, 68, (*VOID, 217))
    draw.rectangle((0, 66, WIDTH, 67), fill=EDGE)
    left = 24
    for text, color in (("SPRAWL", CYAN), ("//", MAGENTA), ("NET", CYAN)):
        draw.text((left + 2, 2), text, font=font(44), fill=(*MAGENTA, 150))
        draw.text((left, 2), text, font=font(44), fill=color)
        left += font(44).getlength(text)
    draw.text((24, 41), "ono-sendai-1", font=font(22), fill=TEXT)
    left = 250
    for text, on in (("Movies", not on_shows), ("TV", on_shows)):
        room = font(36).getlength(text)
        if on:
            draw.rectangle((left, 15, left + room + 24, 53), fill=CYAN)
        draw.text((left + 12, 15), text, font=font(36), fill=VOID if on else DIM)
        left += room + 32
    draw.text((WIDTH - 24 - font(42).getlength(time_of_day), 13), time_of_day, font=font(42), fill=MAGENTA)
    return image


def hints(draw: ImageDraw.ImageDraw, left: float, top: int, pairs: list[tuple[str, str]], gap: int = 36) -> None:
    for key, what in pairs:
        name, _, ways = key.partition(" ")
        draw.text((left, top), name, font=font(28), fill=AMBER)
        left += font(28).getlength(name) + 8
        for way in ways:
            draw.polygon([(left + across, top + 6 + down) for across, down in ARROWS[way]], fill=AMBER)
            left += 18
        left += 4 if ways else 3
        draw.text((left, top), what, font=font(28), fill=DIM)
        left += font(28).getlength(what) + gap


def footer(menu: Menu) -> Image.Image:
    image, draw = canvas(WIDTH, 62, (*VOID, 230))
    draw.rectangle((0, 0, WIDTH, 1), fill=EDGE)
    title = menu.title
    enter = "episodes" if title and title.is_show else "resume" if title and title.at else "play"
    keys = [("STICK ↑↓", "pick")]
    if not menu.show:
        keys.append(("STICK ←→", "Movies / TV"))
    hints(draw, 24, 16, [*keys, ("ENT", enter), ("COIN", "shows" if menu.show else "board")])
    hints(draw, WIDTH - 24 - font(28).getlength("SIDE sleep"), 16, [("SIDE", "sleep")])
    return image


def segments(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], share: float, count: int, color: tuple) -> None:
    left, top, width, height = box
    step = width / count
    for number in range(count):
        start = left + number * step
        draw.rectangle((start, top, start + step - 5, top + height), fill=color if number < round(share * count) else UNLIT)


def about(title: Title) -> Image.Image:
    """The big title at the bottom right, over the picture."""
    image, draw = canvas(564, 260)
    lines = wrapped(title.name, 66, 560, 2)
    bar = bool(title.at and title.seconds)
    top = 260 - (34 if bar else 8) - 44 - 58 * len(lines)
    for line in lines:
        draw.text((0, top), line, font=font(66), fill=WHITE, stroke_width=3, stroke_fill=VOID)
        top += 58
    if title.is_show:
        facts = f"{len(title.episodes)} episodes"
    elif title.at:
        facts = f"Resumes at {clock(title.at)}"
    else:
        facts = length(title.seconds) if title.seconds else ""
    draw.text((2, top + 8), facts, font=font(33), fill=TEXT, stroke_width=2, stroke_fill=VOID)
    if bar:
        segments(draw, (0, 244, 560, 13), title.at / title.seconds, 20, AMBER)
    return image


def playing(name: str, at: float, seconds: float, state: str) -> Image.Image:
    """The bar over a film: where it is, and what the stick and buttons do."""
    image, draw = canvas(WIDTH, 210)
    for row in range(210):
        draw.line((0, row, WIDTH, row), fill=(*VOID, min(235, row * 3)))
    room = font(36).getlength(state)
    draw.text((36, 52), fitted(name, 36, int(1050 - room)), font=font(36), fill=TEXT)
    draw.text((WIDTH - 36 - room, 52), state, font=font(36), fill=GREEN)
    segments(draw, (36, 94, 1085, 19), at / seconds if seconds else 0, 48, CYAN)
    draw.text((36, 120), clock(at), font=font(33), fill=TEXT)
    left = f"{clock(seconds - at)} left" if seconds else ""
    draw.text((WIDTH - 36 - font(33).getlength(left), 120), left, font=font(33), fill=TEXT)
    hints(draw, 36, 166, [("STICK ←→", "30 seconds"), ("STICK ↑", "subtitles"), ("ENT", "pause"), ("COIN", "back to the list")])
    return image


def message(text: str) -> Image.Image:
    image, draw = canvas(700, 70, (*VOID, 225))
    draw.rectangle((0, 0, 699, 69), outline=AMBER, width=2)
    draw.text((350, 35), fitted(text, 33, 660), font=font(33), fill=TEXT, anchor="mm")
    return image


def darkness(column: int, row: int) -> int:
    """How dark the shade is here (0-255): behind the list on the left, and toward the bottom."""
    side = 0.9 if column < 40 else max(0.1, 0.9 - (column - 40) / 20 * 0.8)
    low = min(0.94, max(0.0, (row / 71 - 0.58) / 0.28 * 0.94))
    return int(255 * (1 - (1 - side) * (1 - low)))


def shade() -> Image.Image:
    """The dark behind the list and the title, small: the graphics chip stretches it smoothly."""
    image = Image.new("RGBA", (96, 72))
    image.putdata([(*VOID, darkness(column, row)) for row in range(72) for column in range(96)])
    return image

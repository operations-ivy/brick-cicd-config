#!/usr/bin/env python3
"""Draw Terminus (the house font, docs/theme.md) into src/terminus.h, as the
fixed-width GFX fonts LovyanGFX reads. Needs Pillow and fonts-terminus."""

import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FIRST, LAST = 0x20, 0x7E
SIZES = {"Terminus16": 16, "Terminus24": 24}


def draw(name: str, size: int, font_file: str) -> str:
    font = ImageFont.truetype(font_file, size)
    width, (ascent, descent) = round(font.getlength("M")), font.getmetrics()
    height = ascent + descent  # more than `size`: room for the tails of g, p and y
    bits, glyphs = "", []
    for code in range(FIRST, LAST + 1):
        image = Image.new("1", (width, height))
        ImageDraw.Draw(image).text((0, 0), chr(code), fill=1, font=font)
        bits += "0" * (-len(bits) % 8)
        glyphs.append(f"{{{len(bits) // 8},{width},{height},{width},0,{-ascent}}}")
        bits += "".join("1" if image.getpixel((column, row)) else "0" for row in range(height) for column in range(width))
    bits += "0" * (-len(bits) % 8)
    data = ",".join(map(str, int(bits, 2).to_bytes(len(bits) // 8, "big")))
    return (f"static const uint8_t {name}Bits[] PROGMEM = {{{data}}};\n"
            f"static const lgfx::GFXglyph {name}Glyphs[] PROGMEM = {{{','.join(glyphs)}}};\n"
            f"static const lgfx::GFXfont {name}((uint8_t*){name}Bits, (lgfx::GFXglyph*){name}Glyphs, {FIRST}, {LAST}, {size});\n")


def main() -> None:
    font_file = subprocess.run(["fc-match", "-f", "%{file}", "Terminus (TTF)"], check=True, capture_output=True, text=True).stdout
    if "erminus" not in font_file:
        raise SystemExit(f"Terminus isn't installed: got {font_file}")
    Path(__file__).with_name("src").joinpath("terminus.h").write_text(
        "// Made by make_font.py from Terminus (SIL OFL 1.1). Don't edit.\n#pragma once\n#include <LovyanGFX.hpp>\n"
        + "".join(draw(name, size, font_file) for name, size in SIZES.items()))


if __name__ == "__main__":
    main()

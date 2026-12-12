"""pironman/brick_neon_leds.py: the frames and the pironman5 config (stdlib unittest; no LEDs needed)."""

import colorsys
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

import brick_neon_leds as leds

# homelab-context docs/theme.md: the accents the LEDs are pushed from.
THEME = {"blue": "#3e9fe1", "cyan": "#5fc4e8", "violet": "#9b60e4", "pink": "#e07a90"}
T0 = 1796200000.0  # an arbitrary wall-clock time


def hue(rgb) -> float:
    return colorsys.rgb_to_hsv(*(c / 255 for c in rgb))[0] * 360


def hue_gap(a, b) -> float:
    """Degrees between two colors' hues, the short way round."""
    d = abs(hue(a) - hue(b))
    return min(d, 360 - d)


def hex_rgb(text: str) -> tuple[int, int, int]:
    return tuple(bytes.fromhex(text.lstrip("#")))


def minute(t: float) -> float:
    return t - t % 60


class Palette(unittest.TestCase):
    def test_each_led_color_keeps_its_theme_hue(self):
        for rgb, (name, theme) in zip(leds.PALETTE, THEME.items()):
            self.assertLess(hue_gap(rgb, hex_rgb(theme)), 15, name)

    def test_the_gradient_loops_through_the_palette(self):
        self.assertEqual(leds.gradient(0.0), leds.PALETTE[0])
        self.assertEqual(leds.gradient(1.0), leds.PALETTE[0])
        for i, color in enumerate(leds.PALETTE):
            self.assertEqual(leds.gradient(i / len(leds.PALETTE)), color)


class Frames(unittest.TestCase):
    def test_a_frame_depends_only_on_the_time(self):
        # What keeps the nodes in step: no state, no per-node seed.
        times = [T0 + dt for dt in (0.0, 1.234, 17.5, 59.9)]
        first = [leds.frame(t) for t in times]
        self.assertEqual([leds.frame(t) for t in reversed(times)][::-1], first)

    def test_pulse_stays_between_its_floor_and_full(self):
        levels = [leds.pulse(T0 + i / 100) for i in range(400)]
        self.assertGreaterEqual(min(levels), 0.6)
        self.assertLessEqual(max(levels), 1.0)
        self.assertAlmostEqual(max(levels), 1.0, places=2)

    def test_one_half_second_glitch_per_cycle(self):
        cycle = int(T0 // leds.CYCLE_S) + 1
        glitched = [i for i in range(int(leds.CYCLE_S * leds.FPS))
                    if 0 <= i / leds.FPS - leds.glitch_start(cycle) < leds.GLITCH_S]
        self.assertEqual(len(glitched), leds.GLITCH_S * leds.FPS)
        self.assertTrue(6.0 <= leds.glitch_start(cycle) <= leds.CYCLE_S - 6.0)

    def test_the_minute_sweep_passes_every_led(self):
        top = minute(T0) + 60
        step = leds.SWEEP_S / 50
        for i in range(leds.COUNT):
            closest = min(sum(abs(a - b) for a, b in zip(leds.frame(top + k * step)[i], leds.PALETTE[1]))
                          for k in range(50))
            self.assertLess(closest, 60, f"LED {i}")

    def test_a_longer_strip_keeps_the_same_timing(self):
        # bricktop's 10-LED strip: the same pulse, glitch and sweep as the 4-LED cases.
        for dt in (0.0, 0.3, 1.0):
            self.assertEqual(leds.frame(T0 + dt, 10)[0], leds.frame(T0 + dt)[0])
        self.assertEqual(len(leds.frame(T0, 10)), 10)

    def test_pixels_are_bytes_within_the_brightness_cap(self):
        cap = round(255 * leds.BRIGHTNESS)
        for dt in range(0, 64):
            for pixel in map(leds.to_pixel, leds.frame(T0 + dt / 2)):
                self.assertTrue(all(isinstance(c, int) and 0 <= c <= cap for c in pixel))
        self.assertEqual(leds.to_pixel(leds.OFF), (0, 0, 0))


class Sea(unittest.TestCase):
    """The neon show under the OLEDs' sea: its colors and timing stay the theme's."""

    def test_a_calm_sea_with_no_wave_is_the_show_unchanged(self):
        for dt in (0.0, 0.3, 7.7, 41.0):
            self.assertEqual(leds.frame(T0 + dt, state="calm", surge=0.0), leds.frame(T0 + dt))

    def test_a_calm_swell_only_brightens_and_keeps_each_hue(self):
        for base in leds.PALETTE:
            lifted = leds.sea(base, "calm", 1.0)
            self.assertGreaterEqual(sum(lifted), sum(base))
            self.assertTrue(all(c <= 255 for c in lifted))
            self.assertAlmostEqual(hue(lifted), hue(base), delta=1)

    def test_a_big_wave_washes_cyan_then_white_at_its_crest(self):
        base = leds.PALETTE[2]  # violet: far from both
        half = leds.sea(base, "big", 0.6)
        self.assertLess(abs(hue(half) - hue(leds.PALETTE[1])), abs(hue(base) - hue(leds.PALETTE[1])))
        crest = leds.sea(base, "big", 1.0)
        self.assertGreater(min(crest), min(half))  # whiter: its weakest channel rises
        self.assertEqual(leds.sea(base, "big", 0.0), base)

    def test_a_tsunami_leans_pink_and_its_wall_goes_white(self):
        pink = leds.PALETTE[3]
        for base in leds.PALETTE[:3]:
            tinted = leds.sea(base, "tsunami", 0.0)
            self.assertLess(hue_gap(tinted, pink), hue_gap(base, pink))
        self.assertGreater(min(leds.sea(leds.PALETTE[0], "tsunami", 1.0)), 150)

    def test_the_glitch_keeps_its_moment_under_every_sea(self):
        # The same LEDs stutter at the same 40 ms ticks whatever the sea.
        cycle = int(T0 // leds.CYCLE_S) + 1
        start = cycle * leds.CYCLE_S + leds.glitch_start(cycle)
        stutter = {leds.WHITE, leds.PALETTE[3], leds.OFF}

        def stuttered(state: str, t: float) -> list[bool]:
            return [c in stutter for c in leds.frame(t, state=state, surge=0.5)]

        ticks = [start + (k + 0.5) / 25 for k in range(int(leds.GLITCH_S * 25))]
        calm = [stuttered("calm", t) for t in ticks]
        self.assertTrue(any(map(any, calm)))  # the glitch happens
        self.assertFalse(any(stuttered("calm", start - 1.0)))  # and only then
        for state in ("big", "tsunami"):
            with self.subTest(state=state):
                self.assertEqual([stuttered(state, t) for t in ticks], calm)

    def test_every_sea_keeps_pixels_within_the_brightness_cap(self):
        cap = round(255 * leds.BRIGHTNESS)
        for state in ("calm", "big", "tsunami"):
            for surge in (0.0, 0.5, 1.0):
                for pixel in map(leds.to_pixel, leds.frame(T0, state=state, surge=surge)):
                    self.assertTrue(all(0 <= c <= cap for c in pixel))


class Pironman5Config(unittest.TestCase):
    def write(self, system: dict) -> Path:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
        path.write_text(json.dumps({"system": system, "other": {"keep": 1}}))
        return path

    def test_idles_its_led_driver_and_keeps_the_rest(self):
        path = self.write({"rgb_enable": True, "rgb_led_count": 4, "oled_enable": True})
        self.assertTrue(leds.idle_pironman5(path))
        config = json.loads(path.read_text())
        self.assertEqual(config["system"], {"rgb_enable": False, "rgb_led_count": 0, "oled_enable": True})
        self.assertEqual(config["other"], {"keep": 1})

    def test_an_idle_config_is_left_alone(self):
        path = self.write({"rgb_enable": False, "rgb_led_count": 0})
        before = path.read_text()
        self.assertFalse(leds.idle_pironman5(path))
        self.assertEqual(path.read_text(), before)


class Cli(unittest.TestCase):
    def test_unknown_arguments_are_exit_2(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(leds.main(["--bogus"]), 2)
        self.assertIn("--off", err.getvalue())


if __name__ == "__main__":
    unittest.main()

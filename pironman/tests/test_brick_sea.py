"""pironman/brick_sea.py: the sea, its state and the OLED's bytes (stdlib unittest; no OLED needed)."""

import io
import json
import os
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr
from pathlib import Path

import brick_sea as sea

T0 = 1800000000.0  # a cycle boundary (divisible by 12)


def height(col: int) -> int:
    """How high the column's lit pixels reach, in rows up from the bottom."""
    return sea.H - ((col & -col).bit_length() - 1) if col else 0


def tallest(state: str, case: int | None = None) -> int:
    cases = range(len(sea.CASES)) if case is None else [case]
    return max(height(col) for k in range(0, int(sea.CYCLE_S * 10))
               for c in cases for col in sea.columns(T0 + k / 10, state, c))


class State(unittest.TestCase):
    def test_nothing_firing_is_calm(self):
        self.assertEqual(sea.sea_state({"critical": 0, "nodes_down": 0, "api_down": 0, "warning": 0}), "calm")

    def test_a_warning_is_a_big_wave(self):
        self.assertEqual(sea.sea_state({"warning": 2}), "big")

    def test_critical_a_node_down_or_the_api_down_is_a_tsunami(self):
        for key in ("critical", "nodes_down", "api_down"):
            self.assertEqual(sea.sea_state({key: 1, "warning": 3}), "tsunami", key)

    def test_no_prometheus_is_a_tsunami(self):
        self.assertEqual(sea.sea_state(None), "tsunami")


class FakeProm:
    def __init__(self):
        self.answers: dict[str, float] | None = {}

    def count(self, promql):
        if self.answers is None:
            raise OSError("unreachable")
        name = next(k for k, q in sea.QUERIES.items() if q == promql)
        return self.answers.get(name, 0.0)


class Watching(unittest.TestCase):
    def setUp(self):
        self.now = T0
        self.prom = FakeProm()
        self.watch = sea.Watch(self.prom, clock=lambda: self.now)

    def test_a_new_state_waits_for_the_next_cycle(self):
        self.assertEqual(self.watch.at(T0 + 1), "calm")
        self.prom.answers = {"warning": 1}
        self.assertEqual(self.watch.poll(), "big")
        self.assertEqual(self.watch.at(T0 + 5), "calm")
        self.assertEqual(self.watch.at(T0 + sea.CYCLE_S), "big")

    def test_prometheus_silent_three_minutes_is_a_tsunami_not_before(self):
        self.prom.answers = {"warning": 1}
        self.watch.poll()
        self.prom.answers = None
        self.now += sea.UNREACHABLE_S - 30
        self.assertEqual(self.watch.poll(), "big")
        self.now += 30
        self.assertEqual(self.watch.poll(), "tsunami")
        self.prom.answers = {}
        self.assertEqual(self.watch.poll(), "calm")


class Wave(unittest.TestCase):
    def test_the_crest_rolls_left_to_right_across_the_cases_in_order(self):
        for state in sea.STATES:
            peaks = [max(range(int(sea.CYCLE_S * 20)), key=lambda k: sea.surge(T0 + k / 20, state, case))
                     for case in range(len(sea.CASES))]
            self.assertEqual(peaks, sorted(peaks), state)
            self.assertLess(peaks[0], peaks[2], state)

    def test_worse_health_is_a_taller_wave(self):
        calm, big, tsunami = (tallest(s) for s in sea.STATES)
        self.assertLess(calm, big)
        self.assertLess(big, tsunami)
        self.assertLess(calm, sea.H // 2)  # calm stays low on the screen
        self.assertGreater(tsunami, sea.H - 8)  # the tsunami all but fills it

    def test_water_at_the_bottom_sky_at_the_top(self):
        for state in sea.STATES:
            for case in range(len(sea.CASES)):
                cols = sea.columns(T0 + 11.9, state, case)  # the wave gone by
                self.assertTrue(all(col >> (sea.H - 2) & 3 for col in cols), (state, case))
                self.assertFalse(any(col & 1 for col in cols), (state, case))

    def test_a_frame_depends_only_on_the_time_and_state(self):
        a = [sea.columns(T0 + dt, "big", 1) for dt in (0.5, 3.25, 7.0)]
        b = [sea.columns(T0 + dt, "big", 1) for dt in (7.0, 3.25, 0.5)][::-1]
        self.assertEqual(a, b)


class BurnIn(unittest.TestCase):
    def test_the_water_is_scanlines_under_a_solid_edge(self):
        lit = sea.span(40, sea.H)  # water from row 40 down
        drawn = sea.scanlines(lit, T0)
        self.assertEqual(drawn >> 40 & 0b11, 0b11)  # the edge: rows 40 and 41
        below = [drawn >> y & 1 for y in range(42, sea.H)]
        self.assertEqual(sum(below), len(below) // 2)
        self.assertTrue(all(a != b for a, b in zip(below, below[1:])))

    def test_the_lit_rows_swap_every_hour(self):
        lit = sea.span(20, sea.H)
        now, later = sea.scanlines(lit, T0), sea.scanlines(lit, T0 + sea.SCANLINE_SWAP_S)
        edge = sea.span(20, 22)
        self.assertEqual((now & ~edge) & (later & ~edge), 0)
        self.assertEqual((now | later), lit)

    def test_the_tide_moves_the_sea_eight_pixels_over_twenty_minutes(self):
        levels = [sea.tide(T0 + k * 10) for k in range(int(sea.TIDE_S / 10))]
        self.assertAlmostEqual(max(levels) - min(levels), 2 * sea.TIDE_PX, delta=0.1)
        self.assertAlmostEqual(sea.tide(T0), sea.tide(T0 + sea.TIDE_S), places=6)

    def test_no_row_stays_lit_through_two_hours(self):
        # The calm sea over a scanline swap: every row is dark some of the time.
        always = sea.FULL
        for k in range(0, int(2 * sea.SCANLINE_SWAP_S), 60):
            for col in sea.columns(T0 + k, "calm", 1)[::16]:
                always &= col
        self.assertEqual(always, 0)


class Number(unittest.TestCase):
    def test_each_case_shows_its_nodes_number(self):
        blank = [0] * sea.W
        for case, number in enumerate((2, 4, 1)):
            with self.subTest(number=number):
                over_water = sea.screen(T0, "tsunami", case)
                alone = sea.numbered(blank, T0, number)
                self.assertTrue(any(alone))
                self.assertTrue(all(col & digit == digit for col, digit in zip(over_water, alone, strict=True)))

    def test_it_is_whole_wherever_it_drifts(self):
        for number, strokes in sea.DIGITS.items():
            pixels = {(x + i, y + j) for x, y, wide, tall in strokes for i in range(wide) for j in range(tall)}
            for t in range(0, int(sea.DRIFT_S), 10):
                with self.subTest(number=number, t=t):
                    drawn = sea.numbered([0] * sea.W, t, number)
                    self.assertEqual(sum(col.bit_count() for col in drawn), len(pixels))

    def test_no_pixel_is_lit_by_it_for_long(self):
        times = range(0, int(sea.DRIFT_S), 10)
        lit = Counter((x, y) for t in times
                      for x, col in enumerate(sea.numbered([0] * sea.W, t, 1))
                      for y in range(sea.H) if col >> y & 1)
        self.assertLess(max(lit.values()) / len(times), 0.3)


class Bytes(unittest.TestCase):
    def test_pages_are_eight_rows_with_the_top_row_lowest(self):
        cols = [0] * sea.W
        cols[0] = 1  # top-left pixel
        cols[5] = 1 << 63  # bottom row, column 5
        cols[9] = 0xFF << 8  # rows 8-15: all of page 1
        pages = sea.to_pages(cols)
        self.assertEqual(len(pages), 1024)
        self.assertEqual(pages[0], 0x01)
        self.assertEqual(pages[7 * sea.W + 5], 0x80)
        self.assertEqual(pages[sea.W + 9], 0xFF)
        self.assertEqual(sum(pages), 0x01 + 0x80 + 0xFF)

    def test_the_preview_is_a_png(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "sea.png"
        self.assertEqual(sea.main(["--preview", str(path), "tsunami", str(T0 + 2)]), 0)
        self.assertTrue(path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))


class StateFile(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state"

    def test_the_leds_read_what_the_oled_shows(self):
        sea.write_state(self.path, "tsunami")
        self.assertEqual(sea.read_state(self.path), "tsunami")

    def test_missing_stale_or_garbled_is_calm(self):
        self.assertEqual(sea.read_state(self.path), "calm")
        self.path.write_text("whirlpool\n")
        self.assertEqual(sea.read_state(self.path), "calm")
        sea.write_state(self.path, "big")
        os.utime(self.path, (T0, T0))
        self.assertEqual(sea.read_state(self.path, clock=lambda: T0 + 121), "calm")


class Install(unittest.TestCase):
    def write(self, system: dict) -> Path:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
        path.write_text(json.dumps({"system": system, "other": {"keep": 1}}))
        return path

    def test_turns_pironman5s_oled_off_and_keeps_the_rest(self):
        path = self.write({"oled_enable": True, "rgb_led_count": 0})
        self.assertTrue(sea.disable_pironman5_oled(path))
        config = json.loads(path.read_text())
        self.assertEqual(config["system"], {"oled_enable": False, "rgb_led_count": 0})
        self.assertEqual(config["other"], {"keep": 1})
        self.assertFalse(sea.disable_pironman5_oled(path))

    def test_each_case_knows_its_place(self):
        self.assertEqual([sea.which_case(host) for host in ("sprawl-worker-2", "sprawl-worker-4.lan", "sprawl-worker-1")], [0, 1, 2])
        with self.assertRaises(ValueError):
            sea.which_case("brick2000")

    def test_unknown_arguments_are_exit_2(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(sea.main(["--preview", "x.png", "whirlpool"]), 2)
        self.assertIn("--preview", err.getvalue())


if __name__ == "__main__":
    unittest.main()

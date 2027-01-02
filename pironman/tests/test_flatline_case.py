"""The heart monitor's shapes, its moods and its care for the burned-in screen."""

import itertools
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import PIL  # noqa: F401  (Batocera has it; some of the hosts that run these tests don't)
except ImportError as error:
    raise unittest.SkipTest("Pillow isn't installed") from error

import flatline_case as case

ROM = "/userdata/roms/snes/7th Saga, The (U) [!].smc"


def watch(monitor: case.Monitor, seconds: float) -> list:
    return [monitor.step(1 / case.FPS) for _ in range(round(seconds * case.FPS))]


def lit(image) -> int:
    return image.histogram()[-1]


class Titles(unittest.TestCase):
    def test_tags_go_and_the_article_moves_to_the_front(self):
        self.assertEqual(case.title_of(ROM), "THE 7TH SAGA")
        self.assertEqual(case.title_of("/x/metroid_zero_mission.gba"), "METROID ZERO MISSION")

    def test_a_game_scrolls_its_title_then_shows_the_pulse(self):
        monitor = case.Monitor()
        watch(monitor, 1)
        monitor.play(ROM)
        monitor.step(0.05)
        self.assertIsNotNone(monitor.strip)
        watch(monitor, 20)
        self.assertIsNone(monitor.strip)
        watch(monitor, case.TITLE_EVERY_S - 10)
        self.assertIsNotNone(monitor.strip)

    def test_the_title_goes_when_the_game_does(self):
        monitor = case.Monitor()
        monitor.play(ROM)
        monitor.step(0.05)
        monitor.play("")
        self.assertIsNone(monitor.strip)


class Pulse(unittest.TestCase):
    def test_every_beat_reaches_the_screen_at_full_height(self):
        monitor = case.Monitor(load=lambda: 1.0)
        monitor.play("game.zip")
        watch(monitor, 30)
        self.assertGreater(monitor.bpm, case.BUSY_BPM - 2)
        heights = [height for height in monitor.heights if height is not None]
        peaks = sum(1 for before, here in itertools.pairwise(heights) if here < 20 <= before)
        expected = case.SWEEP_S * (case.W - case.GAP_PX) / case.W * monitor.bpm / 60
        self.assertAlmostEqual(peaks, expected, delta=1.1)

    def test_the_menu_rests_then_flatlines_and_a_game_revives_it(self):
        monitor = case.Monitor()
        watch(monitor, 10)
        self.assertFalse(monitor.flat)
        monitor.clock = case.IDLE_S + case.BLIP_EVERY_S / 2
        watch(monitor, 4)
        self.assertTrue(monitor.flat)
        heights = [height for height in monitor.heights if height is not None]
        self.assertLess(max(heights) - min(heights), 1)
        monitor.play(ROM)
        self.assertFalse(monitor.flat)

    def test_the_leds_flash_with_the_beat_and_stay_in_range(self):
        monitor = case.Monitor(beat_age=0.0)
        beat, monitor.beat_age = sum(map(sum, monitor.leds(1000.0))), 2.0
        self.assertGreater(beat, 1.5 * sum(map(sum, monitor.leds(1000.0))))
        self.assertTrue(all(0 <= part <= 255 for color in monitor.leds(1000.0) for part in color))


class BurnIn(unittest.TestCase):
    def test_most_of_the_screen_stays_dark(self):
        frames = watch(case.Monitor(), 10)
        self.assertLess(max(map(lit, frames)), 0.1 * case.W * case.H)

    def test_the_trace_wanders_so_no_row_wears(self):
        heights = set()
        for clock in range(0, int(case.DRIFT_S), 60):
            monitor = case.Monitor(clock=float(clock), menu_since=clock - 2 * case.IDLE_S)
            watch(monitor, 0.2)
            heights |= {round(height) for height in monitor.heights if height is not None}
        self.assertGreaterEqual(max(heights) - min(heights), 12)


class Hardware(unittest.TestCase):
    def test_pages_match_the_oceans_order(self):
        image = case.Image.new("1", (case.W, case.H))
        for spot in ((0, 0), (5, 63), (9, 8)):
            image.putpixel(spot, 1)
        pages = case.to_pages(image)
        self.assertEqual((len(pages), pages[0], pages[7 * case.W + 5], pages[case.W + 9]), (1024, 1, 0x80, 1))

    def test_the_fans_hold_between_the_two_temperatures(self):
        fans = case.Fans()
        self.assertTrue(fans.wanted(65))
        fans.on = True
        self.assertTrue(fans.wanted(55))
        self.assertFalse(fans.wanted(49))
        fans.on = False
        self.assertFalse(fans.wanted(55))

    def test_no_game_file_is_the_menu(self):
        with mock.patch.object(case, "GAME_FILE", Path("/nonexistent/game")):
            self.assertEqual(case.read_game(), "")

    def test_the_preview_is_written_and_unknown_arguments_are_exit_2(self):
        out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "out.png"
        self.assertEqual(case.main(["--preview", str(out), "3", ROM]), 0)
        self.assertTrue(out.exists())
        with mock.patch("sys.stderr"):
            self.assertEqual(case.main(["--nope"]), 2)


if __name__ == "__main__":
    unittest.main()

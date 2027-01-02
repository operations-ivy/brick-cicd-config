import tempfile
import unittest
from pathlib import Path
from unittest import mock

from brick_movies.library import Library, Title, episode_name, titles, write_json
from brick_movies.menu import Do, Key, Menu, Presses
from brick_movies.prepare import find, prepare

try:
    from brick_movies import paint
except ModuleNotFoundError as error:  # no Pillow (Jenkins' test pod)
    if error.name != "PIL":
        raise
    paint = None

AKIRA, BIRTH = "480p/movies/Akira (1988).mp4", "480p/movies/Birth.mp4"
ROBOTECH = [f"480p/tv/Robotech/Robotech - 0{number}.mp4" for number in (1, 2, 3)]


class TitlesTest(unittest.TestCase):
    def test_films_and_shows(self):
        films, shows = titles([BIRTH, *ROBOTECH, AKIRA, "480p/stray.mp4"], {AKIRA: 7486}, {})
        self.assertEqual([film.name for film in films], ["Akira", "Birth"])
        self.assertEqual(films[0].seconds, 7486)
        self.assertEqual([episode.name for episode in shows[0].episodes], ["Episode 1", "Episode 2", "Episode 3"])

    def test_part_watched_first(self):
        films, _ = titles([AKIRA, BIRTH], {}, {BIRTH: {"at": 900, "seconds": 4800, "when": 5}})
        self.assertEqual([film.name for film in films], ["Birth", "Akira"])

    def test_finished_film_goes_back_in_order(self):
        films, _ = titles([AKIRA, BIRTH], {}, {BIRTH: {"at": 0, "seconds": 4800, "when": 5}})
        self.assertEqual(films[0].name, "Akira")

    def test_episode_names(self):
        self.assertEqual(episode_name("Robotech", (), "Robotech - 03 - The Macross Saga"), "03 - The Macross Saga")
        self.assertEqual(episode_name("Ys", ("Ys Book One",), "Ys Book One - 01"), "Book One - 01")
        self.assertEqual(episode_name("Mezzo", ("Mezzo Forte",), "01"), "Mezzo Forte - Episode 1")
        self.assertEqual(episode_name("Birth", (), "Birth"), "Birth")

    def test_show_opens_at_the_last_episode_watched(self):
        _, shows = titles(ROBOTECH, {}, {ROBOTECH[1]: {"at": 60, "seconds": 1500, "when": 9}})
        self.assertEqual(shows[0].next_episode, 1)
        self.assertEqual(shows[0].picture, ROBOTECH[1])


class LibraryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.library = Library(Path(folder.name), now=lambda: 100)
        write_json(self.library.index_file, {AKIRA: 1000, BIRTH: 0})

    def first_film(self) -> Title:
        films, _ = self.library.load()
        return films[0]

    def test_position_kept(self):
        self.library.save(self.first_film(), 300, 1000)
        film = self.first_film()
        self.assertEqual((film.path, film.at, film.when), (AKIRA, 300, 100))

    def test_finished_or_barely_started_starts_over(self):
        for at in (5, 960):
            with self.subTest(at=at):
                self.library.save(self.first_film(), at, 1000)
                self.assertEqual(self.first_film().at, 0)

    def test_broken_files_are_an_empty_list(self):
        self.library.index_file.write_text("{not json")
        self.assertEqual(self.library.load(), ([], []))

    def test_prepare_fills_in_and_stops_when_busy(self):
        def make(film, target):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"jpg")
            return 42.0

        result = prepare(self.library, Path("/films"), [BIRTH, *ROBOTECH], lambda: self.library.still(ROBOTECH[0]).exists(), make)
        self.assertEqual(result, {"titles": 4, "made": 2, "failed": 0, "left": 2})
        self.assertNotIn(AKIRA, self.library.index())  # no longer picked
        self.assertEqual(self.library.index()[BIRTH], 42.0)
        self.assertEqual(prepare(self.library, Path("/films"), [], lambda: False, make)["left"], 0)

    def test_prepare_goes_past_a_film_it_cannot_read(self):
        result = prepare(self.library, Path("/films"), [AKIRA, BIRTH], lambda: False, lambda film, target: 0)
        self.assertEqual(result, {"titles": 2, "made": 0, "failed": 2, "left": 0})


class FindTest(unittest.TestCase):
    def test_finds_films_and_episodes_only(self):
        with tempfile.TemporaryDirectory() as folder:
            for path in (AKIRA, ROBOTECH[0], "480p/movies/Akira (1988).jpg", "480p/.claims/x.mp4", "library/movies/Birth.mp4"):
                (Path(folder) / path).parent.mkdir(parents=True, exist_ok=True)
                (Path(folder) / path).touch()
            self.assertEqual(find(Path(folder)), [AKIRA, ROBOTECH[0]])

    def test_a_share_that_went_away_is_no_films(self):
        with mock.patch.object(Path, "rglob", side_effect=OSError("stale")):
            self.assertEqual(find(Path("/films")), [])

    def test_no_share_is_no_films(self):
        self.assertEqual(find(Path("/nonexistent")), [])


@unittest.skipUnless(paint, "needs Pillow")
class PaintTest(unittest.TestCase):
    """Every piece draws, at its size, for each kind of title."""

    def test_pieces(self):
        film = Title("Little Nemo - Adventures in Slumberland and then some more", "nemo.mp4", 5600, 900)
        show = Title("Robotech", episodes=[film])
        for menu in (Menu([film, Title("Birth", "b")], [show]), Menu([film], [show], on_shows=True), Menu([film], [show], show=show), Menu([], [])):
            self.assertEqual(paint.listing(menu).size, (500, 690))
            self.assertEqual(paint.footer(menu).size, (paint.WIDTH, 62))
        for title in (film, show, Title("Birth", "b")):
            self.assertEqual(paint.about(title).size, (564, 260))
        self.assertEqual(paint.playing("Birth", 10, 0, "").size, (paint.WIDTH, 210))

    def test_times(self):
        self.assertEqual((paint.clock(3725), paint.clock(-1)), ("1:02:05", "0:00:00"))
        self.assertEqual((paint.length(7486), paint.length(2759)), ("2h05m", "46m"))

    def test_long_names_are_cut_to_fit(self):
        cut = paint.fitted("The Silent Service (Chinmoku no Kantai)", 33, 200)
        self.assertTrue(cut.endswith("..."))
        self.assertLessEqual(paint.font(33).getlength(cut), 200)


class PressesTest(unittest.TestCase):
    def test_a_held_button_counts_once_but_a_held_stick_scrolls(self):
        presses = Presses()
        self.assertEqual([presses.down(Key.BACK, now) for now in (1, 1.4, 1.5)], [True, False, False])
        self.assertEqual([presses.down(Key.DOWN, now) for now in (1, 1.4, 1.5)], [True, True, True])

    def test_phantom_press_after_a_release(self):
        presses = Presses()
        presses.down(Key.ENTER, 1)
        presses.up(Key.ENTER, 1.1)
        self.assertEqual([presses.down(Key.ENTER, now) for now in (1.2, 1.3)], [False, True])


class MenuTest(unittest.TestCase):
    def setUp(self):
        films = [Title(f"Film {number}", f"{number}.mp4") for number in range(20)]
        self.menu = Menu(films, [Title("Robotech", episodes=[Title("One", "one"), Title("Two", "two", when=3)])])

    def press(self, *keys):
        return [self.menu.press(key) for key in keys][-1]

    def test_wraps_and_scrolls(self):
        self.assertEqual(self.menu.window(12), range(0, 12))
        self.press(Key.UP)
        self.assertEqual((self.menu.pick, self.menu.window(12)), (19, range(8, 20)))
        self.press(Key.DOWN)
        self.assertEqual(self.menu.pick, 0)

    def test_each_list_keeps_its_place(self):
        self.press(Key.DOWN, Key.DOWN, Key.RIGHT, Key.LEFT)
        self.assertEqual(self.menu.pick, 2)

    def test_show_opens_its_episodes_and_back(self):
        self.assertIs(self.press(Key.RIGHT, Key.ENTER), Do.NOTHING)
        self.assertEqual(self.menu.title.name, "Two")
        self.press(Key.RIGHT)  # no switching lists from inside a show
        self.assertEqual(self.menu.title.name, "Two")
        self.assertIs(self.press(Key.BACK), Do.NOTHING)
        self.assertIs(self.press(Key.BACK), Do.LEAVE)

    def test_playing(self):
        self.assertIs(self.press(Key.DOWN, Key.ENTER), Do.PLAY)
        self.assertEqual(self.menu.playing.name, "Film 1")
        self.assertIs(self.press(Key.RIGHT), Do.FORWARD)
        self.assertIs(self.press(Key.ENTER), Do.PAUSE)
        self.assertIs(self.press(Key.DOWN), Do.NOTHING)
        self.assertIs(self.press(Key.BACK), Do.STOP)
        self.assertEqual(self.menu.pick, 1)

    def test_empty_library(self):
        self.menu = Menu([], [])
        self.assertIs(self.press(Key.DOWN), Do.NOTHING)
        self.assertIs(self.press(Key.ENTER), Do.NOTHING)
        self.assertIsNone(self.menu.title)
        self.assertIs(self.press(Key.BACK), Do.LEAVE)


if __name__ == "__main__":
    unittest.main()

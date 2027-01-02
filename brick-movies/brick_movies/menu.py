"""What the buttons do: the list, the episodes, and a film playing. No drawing and no mpv here.

press() changes what's picked and returns what the player must do, if anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto

from .library import Title

SKIP = 30  # seconds, stick left and right


class Key(Enum):
    UP = auto()
    DOWN = auto()
    LEFT = auto()
    RIGHT = auto()
    ENTER = auto()
    BACK = auto()


class Do(Enum):
    NOTHING = auto()
    PLAY = auto()
    PAUSE = auto()
    BACKWARD = auto()
    FORWARD = auto()
    SUBTITLES = auto()
    STOP = auto()
    LEAVE = auto()


WHILE_PLAYING = {Key.UP: Do.SUBTITLES, Key.LEFT: Do.BACKWARD, Key.RIGHT: Do.FORWARD,
                 Key.ENTER: Do.PAUSE, Key.BACK: Do.STOP}


class Presses:
    """Which key events are real presses.

    The cabinet's buttons send phantom presses 16-120 ms after a release. A held
    stick repeats, to scroll; a held button doesn't (one COIN would leave the
    film and then the player).
    """

    BUTTONS = {Key.ENTER, Key.BACK}
    BUTTON_BOUNCE, STICK_BOUNCE = 0.15, 0.04

    def __init__(self) -> None:
        self.held: set[Key] = set()
        self.released: dict[Key, float] = {}

    def down(self, key: Key, now: float) -> bool:
        button = key in self.BUTTONS
        if button and key in self.held:
            return False
        bounce = self.BUTTON_BOUNCE if button else self.STICK_BOUNCE
        if key in self.released and now - self.released[key] < bounce:
            return False
        self.held.add(key)
        return True

    def up(self, key: Key, now: float) -> None:
        self.held.discard(key)
        self.released[key] = now


@dataclass
class Menu:
    films: list[Title]
    shows: list[Title]
    on_shows: bool = False
    show: Title | None = None  # its episodes are open
    playing: Title | None = None
    picks: dict[str, int] = field(default_factory=lambda: {"films": 0, "shows": 0, "episodes": 0})

    @property
    def slot(self) -> str:
        return "episodes" if self.show else "shows" if self.on_shows else "films"

    @property
    def items(self) -> list[Title]:
        return self.show.episodes if self.show else self.shows if self.on_shows else self.films

    @property
    def pick(self) -> int:
        return self.picks[self.slot]

    @property
    def title(self) -> Title | None:
        return self.items[self.pick] if self.items else None

    def window(self, rows: int) -> range:
        """The rows on screen: the pick near the middle, the list's ends never scrolled past."""
        top = max(0, min(self.pick - (rows - 1) // 2, len(self.items) - rows))
        return range(top, min(top + rows, len(self.items)))

    def press(self, key: Key) -> Do:
        if self.playing:
            return WHILE_PLAYING.get(key, Do.NOTHING)
        if key is Key.BACK:
            if not self.show:
                return Do.LEAVE
            self.show = None
        elif key in (Key.LEFT, Key.RIGHT):
            if not self.show:
                self.on_shows = not self.on_shows
        elif not self.items:
            return Do.NOTHING
        elif key in (Key.UP, Key.DOWN):
            self.picks[self.slot] = (self.pick + (1 if key is Key.DOWN else -1)) % len(self.items)
        elif self.title.is_show:
            self.show = self.title
            self.picks["episodes"] = self.show.next_episode
        else:
            self.playing = self.title
            return Do.PLAY
        return Do.NOTHING

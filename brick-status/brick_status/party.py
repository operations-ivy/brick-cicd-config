"""The party button (brick-cicd-config#152): the cabinet's front-right button
(1UP, KEY_O) starts twenty seconds of everything at once, for whoever loves
the lights most. The name it shows is BRICK_STATUS_PARTY_NAME (default PARTY).

- the button lights play brick-plasma's "party" display (it ends by itself);
- the board page lays a full-screen show over itself (/api/state's "party");
- the speaker plays a chiptune (party_sound.py).

The Hue lamp beside the cabinet ran through colours too, through Home
Assistant, until that lamp became brick1982's (the user, 2026-12-04): brick1982
drives it over its own Bluetooth now, with its own shows (brick-panel).

A press during a show starts the twenty seconds again; it never stacks a second
show. It works any time, quiet hours too (the user, 2026-11-08), but not while
a game is open: 1UP is a game's button then.
"""

import threading
import time
from collections.abc import Callable

SECONDS = 20.0  # the user, 2026-11-08 (10 was too short, 30 too long); brick-plasma's party display matches


class Show:
    """When the show ends. Thread-safe: the button and the web server both ask."""

    def __init__(self, seconds: float = SECONDS, clock: Callable[[], float] = time.time):
        self.seconds = seconds
        self.clock = clock
        self._until = 0.0
        self._lock = threading.Lock()

    def start(self) -> bool:
        """Start the show, or start it again from the top. True if no show was on."""
        now = self.clock()
        with self._lock:
            fresh = now >= self._until
            self._until = now + self.seconds
        return fresh

    def remaining(self) -> float:
        with self._lock:
            return max(0.0, self._until - self.clock())

    def on(self) -> bool:
        return self.remaining() > 0

"""Single, double and long presses of one cabinet button, from its key-downs
and key-ups (the side button's press and hold, side.py)."""

SINGLE, DOUBLE, LONG = "single", "double", "long"


class Gestures:
    """Turns one button's key-downs and key-ups into single, double and long
    presses.

    A long press fires while the button is still held, once it has been down
    `long_seconds`; its release is then ignored. A single press waits
    `double_seconds` after its release for a second one; the second press's
    release makes it a double.

    The arcade buttons bounce: a release can be followed by a phantom
    key-down and key-up. A press held under `bounce_seconds` is bounce, and
    ignored (for a key that skips the board's Debouncer, whose 150 ms window
    would also drop a quick double press's second press). Key-ups without a
    key-down are ignored too. Only the side button uses it now, without
    double presses (side.py); the lamp button used all three until
    2026-12-04.
    """

    def __init__(self, double_seconds: float = 0.4, long_seconds: float = 0.8,
                 bounce_seconds: float = 0.03):
        self.double_seconds = double_seconds
        self.long_seconds = long_seconds
        self.bounce_seconds = bounce_seconds
        self._down_at: float | None = None
        self._long_fired = False
        self._released_at: float | None = None  # a first press, waiting for a second
        self._last_up: float | None = None
        # The last press, for the log: (seconds held, seconds since the
        # release before it or None, whether it counted as bounce).
        self.last: tuple[float, float | None, bool] | None = None

    def press(self, now: float) -> None:
        self._down_at = now
        self._long_fired = False

    def release(self, now: float) -> str | None:
        if self._down_at is None:
            return None
        down_at, self._down_at = self._down_at, None
        gap = None if self._last_up is None else down_at - self._last_up
        self._last_up = now
        bounce = now - down_at < self.bounce_seconds
        self.last = (now - down_at, gap, bounce)
        if bounce or self._long_fired:
            return None
        if self._released_at is not None:
            self._released_at = None
            return DOUBLE
        self._released_at = now
        return None

    def poll(self, now: float) -> str | None:
        """The gesture that has come due by `now`, if any."""
        if self._down_at is not None:
            if not self._long_fired and now - self._down_at >= self.long_seconds:
                self._long_fired = True
                self._released_at = None
                return LONG
            return None
        if self._released_at is not None and now - self._released_at >= self.double_seconds:
            self._released_at = None
            return SINGLE
        return None

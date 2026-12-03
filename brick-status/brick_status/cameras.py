"""The Ring cameras' batteries, for the board's LAMP · SPEAKER · RING tile.

Each camera is a battery sensor in Home Assistant (the Ring integration),
read as the Board user like the lamp. Which cameras, and their names on the
board, are board.yaml's `cameras`. A battery changes slowly, so it's read
every few minutes, never on the page's poll.
"""

import time

from . import checks
from .lamp import HomeAssistant


def battery(ha: HomeAssistant, entity: str) -> int | None:
    """The sensor's charge in percent, or None when it can't be read or has
    no number (unavailable, unknown)."""
    if (data := ha.state(entity)) is None:
        return None
    try:
        return round(float(data.get("state")))
    except (TypeError, ValueError):
        return None


class CameraWatch:
    """Every camera's last battery reading, refreshed every `every` seconds.
    run() loops for ever: start it as a daemon thread."""

    def __init__(self, ha: HomeAssistant, board_file: str = "", every: float = 300.0):
        self.ha, self.board_file, self.every = ha, board_file, every
        # Read by the web thread, written by run(): one reference assignment.
        self._state: list[dict] = []

    def get(self) -> list[dict]:
        return self._state

    def refresh(self) -> None:
        cameras = checks.board_config(self.board_file).get("cameras") or []
        self._state = [{"name": str(c["name"]), "battery": battery(self.ha, str(c["battery"]))}
                       for c in cameras if isinstance(c, dict) and c.get("name") and c.get("battery")]

    def run(self) -> None:
        while True:
            self.refresh()
            time.sleep(self.every)

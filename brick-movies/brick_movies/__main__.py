"""brick-movies: the movie and TV player on ono-sendai-1's cabinet.

    python3 -m brick_movies          # the player, over the board (COIN opens it)
    python3 -m brick_movies prepare  # the list, lengths and stills, ahead of time (a timer)
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import structlog

from . import logs
from .library import Library

log = structlog.get_logger("brick-movies")
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp")


def env(name: str, default: str | Path) -> Path:
    return Path(os.environ.get(f"BRICK_MOVIES_{name}", default)).expanduser()


def main() -> None:
    parser = argparse.ArgumentParser(prog="brick_movies")
    parser.add_argument("command", nargs="?", choices=("play", "prepare"), default="play")
    command = parser.parse_args().command
    logs.configure("brick-movies")
    library = Library(env("STATE", "~/.local/state/brick-movies"))
    root = env("ROOT", "/mnt/brick/movies")
    flag = env("FLAG", RUNTIME / "brick-movies.playing")
    if command == "prepare":
        from .prepare import find, prepare

        paths = find(root)
        if not paths:
            log.warning("no films on the share; keeping the old list", share=str(root))
        games = env("GAMES_FLAG", RUNTIME / "brick-retro.playing")
        counts = prepare(library, root, paths, lambda: flag.exists() or games.exists())
        log.info("prepared", **counts)
        return
    from .app import App

    flag.touch()  # brick-status leaves the buttons alone and the screen on while it exists
    try:
        App(library, root, flag).run()
    finally:
        flag.unlink(missing_ok=True)


if __name__ == "__main__":
    main()

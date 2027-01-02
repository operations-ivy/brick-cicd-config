"""Ahead of time: the list, and each title's length and still.

A timer runs this (brick-movies-prepare.timer), one mpv at a time and at low
priority, so the player never waits for the share to list itself or works out a picture. It
stops while a film or a game is open and carries on next time.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

import structlog

from .library import Library, write_json

log = structlog.get_logger("brick-movies")
LENGTH = re.compile(r"LENGTH=([\d.]+)")
STILL_AT = "20%"  # past the titles, before the plot's surprises


def find(root: Path) -> list[str]:
    """Every 480p film and episode on the share (a Pi 4 decodes those with ease); none if it can't be read."""
    try:
        return [film.relative_to(root).as_posix() for folder in ("480p/movies", "480p/tv") for film in (root / folder).rglob("*.mp4")]
    except OSError as error:  # the share went away
        log.warning("can't list the films", error=str(error))
        return []


def still(film: Path, target: Path) -> float:
    """One frame of a film as a JPEG; returns the film's length, 0 if mpv couldn't read it."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            done = subprocess.run(
                ["nice", "-n", "19", "mpv", "--no-config", "--no-audio", "--no-sub", "--hr-seek=no", "--frames=1", f"--start={STILL_AT}",
                 "--vo=image", "--vo-image-format=jpg", "--vo-image-jpeg-quality=85", f"--vo-image-outdir={folder}",
                 "--vf=scale=iw*sar:ih,setsar=1", "--term-playing-msg=LENGTH=${=duration}", str(film)],
                capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            log.warning("mpv took too long", film=str(film))
            return 0
        frames = list(Path(folder).glob("*.jpg"))
        length = LENGTH.search(done.stdout)
        if not frames or not length:
            log.warning("mpv gave no picture", film=str(film), code=done.returncode, error=done.stderr[-300:])
            return 0
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".tmp")
        shutil.copyfile(frames[0], partial)
        partial.replace(target)
        return float(length[1])


def prepare(library: Library, root: Path, paths: list[str], busy: Callable[[], bool],
            make: Callable[[Path, Path], float] = still) -> dict[str, int]:
    """Bring the list up to date, then fill in what's missing."""
    index = library.index()
    if paths:
        index = {path: index.get(path, 0) for path in paths}
        write_json(library.index_file, index)
    missing = [path for path, seconds in index.items() if not seconds or not library.still(path).exists()]
    made = failed = 0
    for path in missing:
        if busy():
            break
        if seconds := make(root / path, library.still(path)):
            index[path] = seconds
            made += 1
            write_json(library.index_file, index)
        else:
            failed += 1
            log.warning("no still", film=path)
    return {"titles": len(index), "made": made, "failed": failed, "left": len(missing) - made - failed}

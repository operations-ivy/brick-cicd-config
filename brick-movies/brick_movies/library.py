"""The films and shows, and where each was left.

The list is everything in 480p on the movies share, kept in a local file so the
player opens at once. Positions are in a small JSON file, one entry per film or
episode watched.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import structlog

log = structlog.get_logger("brick-movies")
DONE = 0.95  # watched this far, it starts from the top again
STARTED = 20  # seconds; less than this isn't worth resuming
SUFFIX = re.compile(r"\s*\((?:19|20)\d\d\)$")  # "Akira (1988)"


@dataclass
class Title:
    """A film or an episode (path), or a show (episodes)."""

    name: str
    path: str = ""
    seconds: float = 0
    at: float = 0
    when: float = 0  # last watched
    episodes: list[Title] = field(default_factory=list)

    @property
    def is_show(self) -> bool:
        return bool(self.episodes)

    @property
    def current(self) -> Title:
        """What opening this title plays: itself, or a show's next episode."""
        return self.episodes[self.next_episode] if self.is_show else self

    @property
    def picture(self) -> str:
        """The path whose still stands for this title."""
        return self.current.path

    @property
    def next_episode(self) -> int:
        """The episode watched last, else the first."""
        return max(range(len(self.episodes)), key=lambda number: self.episodes[number].when)


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    partial.replace(path)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:  # nothing saved yet
        return {}
    except (OSError, ValueError) as error:
        log.warning("can't read it; starting empty", file=str(path), error=str(error))
        return {}
    return data if isinstance(data, dict) else {}


def episode_name(show: str, parts: tuple[str, ...], stem: str) -> str:
    """An episode's name without its show's, which the list already says; a folder inside the show stays."""
    name = stem
    if name.casefold().startswith(show.casefold()):
        name = name[len(show):].lstrip(" -")
    if name.isdigit():
        name = f"Episode {int(name)}"
    if parts and not stem.casefold().startswith(parts[-1].casefold()):
        name = f"{parts[-1]} - {name}"
    return name or stem


def titles(paths: Iterable[str], lengths: dict[str, float], positions: dict[str, dict]) -> tuple[list[Title], list[Title]]:
    """(films, shows) from the share's paths: 480p/movies/X.mp4, 480p/tv/Show/[Part/]X.mp4.
    Part-watched ones come first, the latest first; the rest from A to Z."""
    films, shows = [], {}
    for path in sorted(paths, key=str.casefold):
        where = PurePosixPath(path)
        parts = where.parts
        known = positions.get(path, {})
        title = Title(SUFFIX.sub("", where.stem), path, seconds=lengths.get(path) or known.get("seconds", 0),
                      at=known.get("at", 0), when=known.get("when", 0))
        if len(parts) == 3 and parts[1] == "movies":
            films.append(title)
        elif len(parts) >= 4 and parts[1] == "tv":
            title.name = episode_name(parts[2], parts[3:-1], where.stem)
            shows.setdefault(parts[2], Title(parts[2])).episodes.append(title)
    for show in shows.values():
        show.when = max(episode.when for episode in show.episodes)

    def order(title: Title) -> tuple:
        recent = title.when if title.is_show or title.at else 0
        return (not recent, -recent, title.name.casefold())

    return sorted(films, key=order), sorted(shows.values(), key=order)


class Library:
    """The files behind the list, all under one state folder."""

    def __init__(self, state_dir: Path, now: Callable[[], float] = time.time):
        self.index_file = state_dir / "index.json"  # {path: seconds (0: not measured yet)}
        self.positions_file = state_dir / "positions.json"
        self.stills = state_dir / "stills"
        self.now = now

    def index(self) -> dict[str, float]:
        return read_json(self.index_file)

    def load(self) -> tuple[list[Title], list[Title]]:
        index = self.index()
        return titles(index, index, read_json(self.positions_file))

    def still(self, path: str) -> Path:
        return self.stills / f"{path}.jpg"

    def left_still(self, path: str) -> Path:
        """The very frame a part-watched film was left at."""
        return self.stills / f"{path}.left.jpg"

    def save(self, title: Title, at: float, seconds: float) -> None:
        """Remember where a film was left; near its end or its start, only that it was watched."""
        positions = read_json(self.positions_file)
        title.seconds = seconds or title.seconds
        title.at = at if at >= STARTED and (not title.seconds or at < title.seconds * DONE) else 0
        title.when = self.now()
        positions[title.path] = {"at": round(title.at, 1), "seconds": round(title.seconds), "when": round(title.when)}
        write_json(self.positions_file, positions)

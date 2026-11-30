"""brick9000's own copies of the movies and shows, on the SD card.

Every film and episode presto picked for brick9000 has a path under the
store (~/videos, the same relative path as on the movies share). Until it's
downloaded that path is a hard link to one short "Downloading" clip, the
placeholder, so the playlists list everything at no cost in space. Picking a
placeholder in RetroArch is what asks for the download (brick_retro's daemon
sees which file RetroArch opened, and fetch.py brings it over).

A real copy nobody has played for KEEP_DAYS turns back into a placeholder, and
when the card runs short before a download, the copies played longest ago go
first. Two small JSON files beside the other state: presto's list with each
film's size (written by the timer), and when each film was last played
(written by the daemon only, so the two never race).
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import time
from pathlib import Path
from typing import Any

PLACEHOLDER = ".downloading.mp4"  # in the store's root; every placeholder links to it
PART = ".part"  # a download in progress: <film>.mp4.part beside it
KEEP_DAYS = 7
DAY = 86400


class Store:
    def __init__(self, root: Path, state_dir: Path, clip: Path):
        self.root, self.state_dir, self.clip = root, state_dir, clip
        self.placeholder = root / PLACEHOLDER

    # ------------------------------------------------------------ placeholders
    def ensure_placeholder(self) -> None:
        """The store's copy of the Downloading clip (hard links need it on the same disk)."""
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.placeholder.exists() or self.placeholder.stat().st_size != self.clip.stat().st_size:
            tmp = self.placeholder.with_name(PLACEHOLDER + ".tmp")
            shutil.copyfile(self.clip, tmp)
            tmp.replace(self.placeholder)  # the old links keep the old clip until restocked

    def is_placeholder(self, path: Path) -> bool:
        try:
            return path.samefile(self.placeholder)
        except OSError:
            return False

    def is_copy(self, path: Path) -> bool:
        """A real, downloaded film: placeholders are hard links (more than one
        name), a real copy has only its own; partial downloads don't count."""
        try:
            st = path.stat()
        except OSError:
            return False
        return (stat.S_ISREG(st.st_mode) and st.st_nlink == 1
                and not path.name.endswith(PART) and path != self.placeholder)

    def to_placeholder(self, path: Path) -> None:
        tmp = path.with_name(path.name + ".link")
        tmp.unlink(missing_ok=True)
        os.link(self.placeholder, tmp)
        tmp.replace(path)

    def rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    # ------------------------------------------------------------ the list
    def stock(self, wanted: dict[str, int]) -> dict[str, int]:
        """Make the store match presto's list ({relative path: bytes}): a placeholder
        for each film it lacks, and whatever is no longer listed removed. Writes the
        list beside the state for the daemon (it needs each film's size)."""
        self.ensure_placeholder()
        placeholders = copies = 0
        for rel, size in wanted.items():
            path = self.root / rel
            if self.is_copy(path) and path.stat().st_size == size:
                copies += 1
                continue
            if not self.is_placeholder(path):  # missing, or linked to an older clip
                path.parent.mkdir(parents=True, exist_ok=True)
                self.to_placeholder(path)
            placeholders += 1
        removed = 0
        for path in self.files():
            rel = self.rel(path).removesuffix(PART)
            if rel not in wanted:
                path.unlink()
                removed += 1
        self._prune_dirs()
        self._write("wanted", wanted)
        return {"copies": copies, "placeholders": placeholders, "removed": removed}

    def files(self) -> list[Path]:
        """Every film path, placeholder or copy or partial, under the store."""
        return [p for p in self.root.rglob("*") if p.is_file() and p != self.placeholder
                and not p.name.startswith(PLACEHOLDER)]

    def _prune_dirs(self) -> None:
        for d, _, _ in os.walk(self.root, topdown=False):  # children first
            if (path := Path(d)) != self.root and not any(path.iterdir()):
                path.rmdir()

    def wanted(self) -> dict[str, int]:
        return self._read("wanted")

    # ------------------------------------------------------------ plays and eviction
    def played(self, rel: str, now: float | None = None) -> None:
        plays = self._read("played")
        plays[rel] = time.time() if now is None else now
        self._write("played", plays)

    def last_played(self) -> dict[str, float]:
        return self._read("played")

    def evict(self, now: float | None = None, keep_days: float = KEEP_DAYS) -> list[str]:
        """Copies not played for keep_days back to placeholders, and partial
        downloads that old dropped. A copy with no play recorded counts from
        when it was downloaded (its file's mtime is set then)."""
        now = time.time() if now is None else now
        plays = self.last_played()
        gone = []
        for path in self.files():
            rel = self.rel(path)
            if path.name.endswith(PART):
                if now - path.stat().st_mtime > keep_days * DAY:
                    path.unlink()
                continue
            if not self.is_copy(path):
                continue
            if now - plays.get(rel, path.stat().st_mtime) > keep_days * DAY:
                self.to_placeholder(path)
                gone.append(rel)
        return gone

    def make_room(self, need: int, reserve: int, keep: str = "") -> bool:
        """Free `need` bytes plus `reserve` on the card, turning the copies played
        longest ago back into placeholders (never `keep`). False if it can't."""
        plays = self.last_played()
        copies = sorted((p for p in self.files() if self.is_copy(p) and self.rel(p) != keep),
                        key=lambda p: plays.get(self.rel(p), p.stat().st_mtime))
        while shutil.disk_usage(self.root).free < need + reserve:
            if not copies:
                return False
            self.to_placeholder(copies.pop(0))
        return True

    # ------------------------------------------------------------ state files
    def _file(self, key: str) -> Path:
        return self.state_dir / f"videos-{key}.json"

    def _read(self, key: str) -> dict[str, Any]:
        try:
            return json.loads(self._file(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # Missing (the first run) or unreadable: start empty. The list is
            # rewritten every 15 minutes; losing plays only shortens a stay.
            return {}

    def _write(self, key: str, value: dict[str, Any]) -> None:
        path = self._file(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(value, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

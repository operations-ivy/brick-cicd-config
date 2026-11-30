"""Bring one film from the movies share onto the SD card, through Wi-Fi stalls.

The copy itself runs in a child process (`python3 -m brick_retro fetch SRC
DST`): a read on the CIFS share can hang in the kernel for a minute when
Wi-Fi stalls, and only a process (not a thread) can be killed out of that.
It appends to DST.part, so a new child picks up where the last one stopped.
The daemon's Download watches the .part grow, kills a child that stops
making progress, starts another, and swaps the finished file in.
"""

from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from .store import PART

CHUNK = 1 << 20  # 1 MiB a read: progress shows, and a stall is noticed, quickly
WAITING_SECONDS = 10  # no new bytes this long: the progress says "waiting on Wi-Fi"


def copy(src: Path, dst_part: Path, chunk: int = CHUNK) -> None:
    """Append the rest of src to dst_part (the child's whole job). The lock
    keeps two children off one file: one left running by a brick-retro restart
    (KillMode=process) finishes first, and this one then finds nothing left."""
    with open(dst_part, "ab") as fout:
        fcntl.flock(fout, fcntl.LOCK_EX)
        fout.seek(0, os.SEEK_END)
        with open(src, "rb") as fin:
            fin.seek(fout.tell())
            while block := fin.read(chunk):
                fout.write(block)
                fout.flush()
        os.fsync(fout.fileno())


def part_of(dst: Path) -> Path:
    return dst.with_name(dst.name + PART)


class Download:
    """One film on its way: call tick() about once a second."""

    def __init__(self, rel: str, src: Path, dst: Path, size: int, now: float,
                 stall_seconds: float = 45, spawn: Callable[[], subprocess.Popen] | None = None):
        self.rel, self.src, self.dst, self.size = rel, src, dst, size
        self.stall_seconds = stall_seconds
        self.spawn = spawn or self._spawn
        self.proc: subprocess.Popen | None = None
        self.got = self._have()
        self.progress_at = self.started_at = now
        self.retries = 0
        self.done = False

    def _spawn(self) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, "-m", "brick_retro", "fetch", str(self.src), str(self.dst)],
                                start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _have(self) -> int:
        try:
            return part_of(self.dst).stat().st_size
        except OSError:
            return 0

    def stalled(self, now: float, after: float = WAITING_SECONDS) -> bool:
        """No new bytes for a while: Wi-Fi is the hold-up."""
        return now - self.progress_at >= after

    def tick(self, now: float) -> None:
        if self.done:
            return
        got = self._have()
        if got > self.got:
            self.got, self.progress_at = got, now
        if self.proc is not None and self.proc.poll() is None:  # copying
            if now - max(self.progress_at, self.started_at) >= self.stall_seconds:
                self.kill()  # stuck on a read; the next tick starts another
                self.retries += 1
            return
        exited = self.proc is not None
        self.proc = None
        if self.got >= self.size:
            self._finish()
            return
        if exited:
            self.retries += 1  # it quit early: the share errored
        self.proc = self.spawn()
        self.started_at = now  # a new child gets its own stall_seconds

    def _finish(self) -> None:
        part = part_of(self.dst)
        try:
            size = part.stat().st_size
        except FileNotFoundError:
            size = -1  # removed under us (the film left presto's list): start over
        if size != self.size:
            part.unlink(missing_ok=True)  # or the share's copy changed: start over
            self.got = 0
            return
        part.replace(self.dst)  # over the placeholder link: the film is here
        self.done = True

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)  # SIGKILL gets through a CIFS wait
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass  # reaped on a later poll()
        self.proc = None

    def percent(self) -> int:
        return min(100, self.got * 100 // self.size) if self.size else 100

    def status(self, label: str, now: float) -> str:
        mb = 1_000_000
        text = f"Downloading {label}: {self.percent()}% ({self.got // mb} of {self.size // mb} MB)"
        return text + ", waiting on Wi-Fi" if self.stalled(now) else text


def main(src: str, dst: str) -> int:
    copy(Path(src), part_of(Path(dst)))
    return 0

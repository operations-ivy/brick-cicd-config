"""mpv, as a part: it opens, plays and draws one film into a texture."""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from pathlib import Path

import mpv

from .screen import FilmTexture, lookup_address

QUIETER = 79.4  # mpv's volume is cubic: this is 6 dB down, as RetroArch is here (the cabinet's speaker is loud)


@ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint)
def no_fence(_condition: int, _flags: int) -> None:
    """glFenceSync for mpv: none. Drawing into a texture, mpv 0.40 makes one per frame and
    never frees it, each an open file: a film stopped after 40 seconds, at 1024 of them."""


class Film:
    def __init__(self, wake: Callable[[], None]):
        # ao=pulse: RetroArch's own notes on this machine (brick9000/retroarch/retroarch.cfg).
        self.player = mpv.MPV(vo="libmpv", ao="pulse", hwdec="no", profile="fast", pause=True, keep_open=True, hr_seek="no",
                              volume=QUIETER, sub_visibility=False, vd_lavc_dr="no", cache=True, demuxer_max_bytes="64MiB", demuxer_max_back_bytes="16MiB")
        address = lookup_address()
        fence = ctypes.cast(no_fence, ctypes.c_void_p).value
        # Kept: mpv calls it later.
        self._lookup = mpv.MpvGlGetProcAddressFn(lambda _context, name: fence if name == b"glFenceSync" else address(name))
        self.context = mpv.MpvRenderContext(self.player, "opengl", opengl_init_params={"get_proc_address": self._lookup})
        self.context.update_cb = wake
        self.texture = FilmTexture()
        self.path = ""
        self.ready = False  # its first frame is in the texture

    def open(self, root: Path, path: str, at: float) -> None:
        """Open a film paused; draw() says when its picture is there."""
        self.path, self.ready = path, False
        self.player.pause = True
        self.player.loadfile(str(root / path), start=str(at))

    def close(self) -> None:
        self.path, self.ready = "", False
        self.player.command("stop")

    def draw(self) -> bool:
        """Draw the film's newest frame, if there is one."""
        if not self.context.update() or not self.path:
            return False
        width, height = self.player.dwidth, self.player.dheight
        if width is None or height is None:
            return False
        self.texture.resize((width, height))
        self.context.render(opengl_fbo={"w": width, "h": height, "fbo": self.texture.target}, flip_y=False, block_for_target_time=False)
        self.ready = True
        return True

    @property
    def at(self) -> float:
        return self.player.time_pos or 0

    @property
    def seconds(self) -> float:
        return self.player.duration or 0

    @property
    def over(self) -> bool:
        return bool(self.path and self.player.eof_reached)

    def skip(self, seconds: float) -> None:
        self.player.command_async("seek", seconds, "relative")

    def toggle_subtitles(self) -> str:
        if not any(track["type"] == "sub" for track in self.player.track_list):
            return "No subtitles"
        self.player.sub_visibility = not self.player.sub_visibility
        return "Subtitles on" if self.player.sub_visibility else "Subtitles off"

    def shutdown(self) -> None:
        self.context.free()
        self.player.terminate()

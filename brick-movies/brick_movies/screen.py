"""Textures on the graphics chip: pictures, the film and the menu's pieces, with the scanlines over all of it.

One small shader draws everything. The scanlines are one multiplication in it,
which is why they cost nothing here: the status board's were a layer the
browser had to blend over the whole page again for every change.
"""

from __future__ import annotations

import ctypes
import os

os.environ.setdefault("SDL_VIDEODRIVER", "wayland")
os.environ.setdefault("PYOPENGL_PLATFORM", "egl")
import OpenGL  # noqa: E402
import pygame  # noqa: E402
from OpenGL import GLES2 as gl  # noqa: E402
from PIL import Image  # noqa: E402

from .paint import HEIGHT, WIDTH  # noqa: E402

OpenGL.ERROR_CHECKING = False  # a check after every call costs time; only after the imports, which need it on

VERTEX = """
attribute vec2 corner; uniform vec4 box; uniform vec2 screen; varying vec2 at;
void main() {
    at = corner;
    vec2 spot = (box.xy + corner * box.zw) / screen;
    gl_Position = vec4(spot.x * 2.0 - 1.0, 1.0 - spot.y * 2.0, 0.0, 1.0);
}"""
FRAGMENT = """
precision mediump float;
varying vec2 at; uniform sampler2D picture; uniform float flip, strength, scanlines;
void main() {
    vec4 color = texture2D(picture, vec2(at.x, flip > 0.5 ? 1.0 - at.y : at.y));
    float line = mod(gl_FragCoord.y, 3.0) < 1.0 ? 1.0 - scanlines : 1.0;
    gl_FragColor = vec4(color.rgb * line, color.a * strength);
}"""
UNPACK_ROW_LENGTH = 0x0CF2  # OpenGL ES 3's; not in the ES 2 module
SCANLINES = 0.28  # how dark the dark line in three is: brick-status's


def lookup_address() -> ctypes._CFuncPtr:
    egl = ctypes.CDLL("libEGL.so.1")
    egl.eglGetProcAddress.restype = ctypes.c_void_p
    egl.eglGetProcAddress.argtypes = [ctypes.c_char_p]
    return egl.eglGetProcAddress


def compiled(kind: int, source: str) -> int:
    shader = gl.glCreateShader(kind)
    gl.glShaderSource(shader, source)
    gl.glCompileShader(shader)
    if not gl.glGetShaderiv(shader, gl.GL_COMPILE_STATUS):
        raise RuntimeError(gl.glGetShaderInfoLog(shader))
    return shader


class Texture:
    def __init__(self) -> None:
        self.name = int(gl.glGenTextures(1))
        self.size = (0, 0)
        gl.glBindTexture(gl.GL_TEXTURE_2D, self.name)
        for option in (gl.GL_TEXTURE_MIN_FILTER, gl.GL_TEXTURE_MAG_FILTER):
            gl.glTexParameteri(gl.GL_TEXTURE_2D, option, gl.GL_LINEAR)
        for option in (gl.GL_TEXTURE_WRAP_S, gl.GL_TEXTURE_WRAP_T):
            gl.glTexParameteri(gl.GL_TEXTURE_2D, option, gl.GL_CLAMP_TO_EDGE)

    def fill(self, size: tuple[int, int], pixels: bytes | None = None) -> None:
        gl.glBindTexture(gl.GL_TEXTURE_2D, self.name)
        gl.glPixelStorei(gl.GL_UNPACK_ALIGNMENT, 1)
        gl.glPixelStorei(UNPACK_ROW_LENGTH, 0)  # mpv leaves its own behind
        gl.glTexImage2D(gl.GL_TEXTURE_2D, 0, gl.GL_RGBA, *size, 0, gl.GL_RGBA, gl.GL_UNSIGNED_BYTE, pixels)
        self.size = size

    def show(self, image: Image.Image) -> Texture:
        self.fill(image.size, image.convert("RGBA").tobytes())
        return self


class FilmTexture(Texture):
    """A texture mpv draws the film into."""

    def __init__(self) -> None:
        super().__init__()
        self.target = int(gl.glGenFramebuffers(1))

    def resize(self, size: tuple[int, int]) -> None:
        if size == self.size:
            return
        self.fill(size)
        gl.glBindFramebuffer(gl.GL_FRAMEBUFFER, self.target)
        gl.glFramebufferTexture2D(gl.GL_FRAMEBUFFER, gl.GL_COLOR_ATTACHMENT0, gl.GL_TEXTURE_2D, self.name, 0)


class Screen:
    def __init__(self) -> None:
        pygame.display.init()
        for attribute, value in ((pygame.GL_CONTEXT_PROFILE_MASK, pygame.GL_CONTEXT_PROFILE_ES),
                                 (pygame.GL_CONTEXT_MAJOR_VERSION, 3), (pygame.GL_CONTEXT_MINOR_VERSION, 1)):
            pygame.display.gl_set_attribute(attribute, value)
        pygame.display.set_caption("brick-movies")
        pygame.display.set_mode((WIDTH, HEIGHT), pygame.OPENGL | pygame.DOUBLEBUF | pygame.FULLSCREEN, vsync=1)
        pygame.mouse.set_visible(False)
        self.program = gl.glCreateProgram()
        gl.glAttachShader(self.program, compiled(gl.GL_VERTEX_SHADER, VERTEX))
        gl.glAttachShader(self.program, compiled(gl.GL_FRAGMENT_SHADER, FRAGMENT))
        gl.glBindAttribLocation(self.program, 0, "corner")
        gl.glLinkProgram(self.program)
        if not gl.glGetProgramiv(self.program, gl.GL_LINK_STATUS):
            raise RuntimeError(gl.glGetProgramInfoLog(self.program))
        self.spots = {name: gl.glGetUniformLocation(self.program, name)
                      for name in ("box", "screen", "flip", "strength", "scanlines")}
        self.corners = (ctypes.c_float * 8)(0, 0, 1, 0, 0, 1, 1, 1)

    def begin(self) -> None:
        """Every frame sets its own state: mpv changes it while drawing the film."""
        gl.glBindFramebuffer(gl.GL_FRAMEBUFFER, 0)
        gl.glViewport(0, 0, WIDTH, HEIGHT)
        gl.glDisable(gl.GL_SCISSOR_TEST)
        gl.glEnable(gl.GL_BLEND)
        gl.glBlendFunc(gl.GL_SRC_ALPHA, gl.GL_ONE_MINUS_SRC_ALPHA)
        gl.glUseProgram(self.program)
        gl.glActiveTexture(gl.GL_TEXTURE0)
        gl.glBindBuffer(gl.GL_ARRAY_BUFFER, 0)
        gl.glEnableVertexAttribArray(0)
        gl.glVertexAttribPointer(0, 2, gl.GL_FLOAT, False, 0, self.corners)
        gl.glUniform2f(self.spots["screen"], WIDTH, HEIGHT)
        gl.glUniform1f(self.spots["scanlines"], SCANLINES)
        gl.glClearColor(0, 0, 0, 1)
        gl.glClear(gl.GL_COLOR_BUFFER_BIT)

    def draw(self, texture: Texture, box: tuple[float, float, float, float], strength: float = 1) -> None:
        if strength <= 0 or not texture.size[0]:
            return
        gl.glBindTexture(gl.GL_TEXTURE_2D, texture.name)
        gl.glUniform4f(self.spots["box"], *box)
        gl.glUniform1f(self.spots["flip"], 0)
        gl.glUniform1f(self.spots["strength"], strength)
        gl.glDrawArrays(gl.GL_TRIANGLE_STRIP, 0, 4)

    def end(self) -> None:
        pygame.display.flip()


def placed(size: tuple[int, int], fill: float) -> tuple[float, float, float, float]:
    """A picture centred on the screen: fill 0 shows all of it, 1 covers the screen, between is the way there."""
    width, height = size
    if not width or not height:
        return 0, 0, 0, 0
    whole, cover = sorted((WIDTH / width, HEIGHT / height))
    scale = whole + (cover - whole) * fill
    return (WIDTH - width * scale) / 2, (HEIGHT - height * scale) / 2, width * scale, height * scale

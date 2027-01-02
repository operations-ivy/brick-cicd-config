"""The movie player: the list over the picked film's picture, and the film itself.

Why it feels quick: the picture is a small JPEG shown at once, and while you
look at it the film is already opening behind it, paused where you left it. So
playing is only un-pausing it and sliding the list away. Nothing is drawn
while nothing changes, which keeps the cabinet cool.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from pathlib import Path

import pygame
import structlog
from PIL import Image

from . import paint
from .film import Film
from .library import Library, Title
from .menu import SKIP, Do, Key, Menu
from .screen import Screen, Texture, placed

log = structlog.get_logger("brick-movies")
KEYS = {pygame.K_UP: Key.UP, pygame.K_DOWN: Key.DOWN, pygame.K_LEFT: Key.LEFT, pygame.K_RIGHT: Key.RIGHT,
        pygame.K_RETURN: Key.ENTER, pygame.K_i: Key.BACK}  # COIN sends i
SIDE = pygame.K_ESCAPE
BOUNCE = {Key.ENTER: 0.15, Key.BACK: 0.15}  # the buttons send phantom presses 16-120 ms after a release
STICK_BOUNCE = 0.04
SETTLED = 0.25  # seconds on a title before its film starts opening
FADE, SLIDE, BAR = 0.12, 0.35, 0.18
BAR_STAYS = 2.6
SAVE_EVERY = 20
WIDEST = 900  # pixels; the stills are 480p
WAKE = pygame.USEREVENT + 1


class Motion:
    """A number on its way to another, eased, in a fixed time."""

    def __init__(self, value: float, seconds: float):
        self.start = self.end = value
        self.seconds, self.began = seconds, 0.0

    def to(self, end: float, now: float) -> None:
        if end != self.end:
            self.start, self.end, self.began = self.at(now), end, now

    def at(self, now: float) -> float:
        share = min(1.0, (now - self.began) / self.seconds)
        return self.start + (self.end - self.start) * (1 - (1 - share) ** 3)

    def moving(self, now: float) -> bool:
        return self.start != self.end and now - self.began < self.seconds


class Stills:
    """The latest pictures shown, ready on the graphics chip, and the neighbours loaded ahead."""

    def __init__(self, library: Library, keep: int = 24):
        self.library, self.keep = library, keep
        self.textures: OrderedDict[tuple, Texture] = OrderedDict()

    def get(self, title: Title) -> Texture | None:
        path = title.picture
        film = title.episodes[title.next_episode] if title.is_show else title
        for file in ((self.library.left_still(path), self.library.still(path)) if film.at else (self.library.still(path),)):
            try:
                key = (file, file.stat().st_mtime_ns)
            except OSError:
                continue
            if key not in self.textures:
                try:
                    with Image.open(file) as picture:
                        picture.draft("RGB", (WIDEST, WIDEST))
                        image = picture.convert("RGBA")
                except OSError:
                    continue
                texture = self.textures.popitem(last=False)[1] if len(self.textures) >= self.keep else Texture()
                self.textures[key] = texture.show(image)
            self.textures.move_to_end(key)
            return self.textures[key]
        return None


class App:
    def __init__(self, library: Library, root: Path, flag: Path):
        self.library, self.root, self.flag = library, root, flag
        self.screen = Screen()
        self.film = Film(wake=lambda: pygame.event.post(pygame.event.Event(WAKE)))
        self.menu = Menu(*library.load())
        self.stills = Stills(library)
        self.pieces = {name: Texture() for name in ("list", "header", "footer", "about", "bar", "message")}
        self.pieces["shade"] = Texture().show(paint.shade())
        self.said: dict[str, object] = {}
        now = time.monotonic()
        self.list_out, self.bar_out, self.fade = Motion(0, SLIDE), Motion(0, BAR), Motion(1, FADE)
        self.picture: Texture | None = None
        self.before: Texture | None = None
        self.picked_at, self.bar_until, self.saved_at = now, 0.0, now
        self.state, self.trouble, self.trouble_until = "", "", 0.0
        self.released: dict[Key, float] = {}
        self.waiting = False  # play was pressed before the film was ready
        self.pressed_at = 0.0
        self.running = self.dirty = True
        self.was_moving = False
        self.pick_changed(now)

    # ------------------------------------------------------------ what's picked
    def pick_changed(self, now: float) -> None:
        title = self.menu.title
        picture = self.stills.get(title) if title else None
        if picture is not self.picture:
            self.before, self.picture = self.picture, picture
            self.fade = Motion(0, FADE)
            self.fade.to(1, now)
        self.picked_at = now
        if self.film.path and (not title or title.picture != self.film.path):
            self.film.close()

    def open_ahead(self, now: float) -> None:
        """Once the pick has settled, open its film behind the picture, and load the pictures next to it."""
        title = self.menu.title
        if not title or self.film.path or now - self.picked_at < SETTLED or self.trouble_until > now:
            return
        film = title.episodes[title.next_episode] if title.is_show else title
        self.film.open(self.root, film.path, film.at)
        for step in (1, -1, 2):
            self.stills.get(self.menu.items[(self.menu.pick + step) % len(self.menu.items)])

    # ------------------------------------------------------------ buttons
    def press(self, key: Key, now: float) -> None:
        do = self.menu.press(key)
        self.dirty = True
        if do is Do.NOTHING:
            self.pick_changed(now)
        elif do is Do.LEAVE:
            self.running = False
        elif do is Do.PLAY:
            self.play(now)
        elif do is Do.STOP:
            self.stop(now)
        else:
            if do is Do.PAUSE:
                self.film.player.pause = not self.film.player.pause
                self.state = "Paused" if self.film.player.pause else ""
            elif do is Do.SUBTITLES:
                self.state = self.film.toggle_subtitles()
            else:
                self.film.skip(SKIP if do is Do.FORWARD else -SKIP)
            self.show_bar(now)

    def show_bar(self, now: float) -> None:
        self.bar_until = now + BAR_STAYS
        self.bar_out.to(1, now)

    def play(self, now: float) -> None:
        title = self.menu.playing
        if self.film.path != title.path:
            self.film.open(self.root, title.path, title.at)
        self.pressed_at, self.waiting, self.state = now, True, ""
        self.list_out.to(1, now)
        log.info("play", film=title.path, at=round(title.at), ready=self.film.ready)

    def begin(self, now: float) -> None:
        """The film's first frame is here: go."""
        self.waiting, self.saved_at = False, now
        self.film.player.pause = False
        self.show_bar(now)
        log.info("playing", film=self.film.path, wait_ms=round((now - self.pressed_at) * 1000))

    def stop(self, now: float) -> None:
        title = self.menu.playing
        self.film.player.pause = True
        if not self.waiting:
            left = self.library.left_still(title.path)
            left.parent.mkdir(parents=True, exist_ok=True)
            try:
                self.film.player.screenshot_to_file(str(left), includes="video")
            except Exception:  # the picture is a nicety: the position matters
                log.warning("no picture of where it was left", film=title.path)
            self.library.save(title, 0 if self.film.over else self.film.at, self.film.seconds)
            log.info("stopped", film=title.path, at=round(title.at))
        self.waiting = False
        self.menu.playing = None
        self.film.close()
        self.list_out.to(0, now)
        self.bar_out.to(0, now)
        self.pick_changed(now)

    def failed(self, now: float) -> None:
        self.menu.playing, self.waiting = None, False
        self.film.close()
        self.list_out.to(0, now)
        self.trouble, self.trouble_until = "Can't open this film: is sprawl-worker-3 on?", now + 5
        log.warning("film did not open", film=self.menu.title.path)

    def events(self, now: float) -> None:
        for event in pygame.event.get():
            if event.type == pygame.QUIT or (event.type == pygame.KEYDOWN and event.key == SIDE):
                self.flag.unlink(missing_ok=True)  # the board puts the screen to sleep on this press
                self.running = False
            elif event.type in (pygame.KEYDOWN, pygame.KEYUP) and (key := KEYS.get(event.key)):
                if event.type == pygame.KEYUP:
                    self.released[key] = now
                elif now - self.released.get(key, 0) >= BOUNCE.get(key, STICK_BOUNCE):
                    self.press(key, now)
            elif event.type in (pygame.WINDOWEXPOSED, pygame.WINDOWFOCUSGAINED):
                self.dirty = True

    # ------------------------------------------------------------ drawing
    def say(self, name: str, what: object, make) -> None:
        """Repaint a piece only when it says something else."""
        if self.said.get(name) != what:
            self.said[name] = what
            self.pieces[name].show(make())

    def draw(self, now: float) -> None:
        menu, out, bar = self.menu, self.list_out.at(now), self.bar_out.at(now)
        title = menu.playing or menu.title
        if out < 1:
            row = [(item.name, item.at) for item in (menu.items[number] for number in menu.window(paint.ROWS))]
            self.say("list", (menu.slot, menu.pick, tuple(row), paint.tab(menu)), lambda: paint.listing(menu))
            self.say("header", (menu.on_shows, time.strftime("%H:%M")), lambda: paint.header(menu.on_shows, time.strftime("%H:%M")))
            self.say("footer", (menu.slot, bool(title and title.at), bool(title and title.is_show)), lambda: paint.footer(menu))
            if title:
                self.say("about", (title.name, title.at, title.seconds), lambda: paint.about(title))
        if bar > 0 and menu.playing:
            at, seconds = self.film.at, self.film.seconds
            self.say("bar", (title.name, int(at), int(seconds), self.state), lambda: paint.playing(title.name, at, seconds, self.state))
        self.screen.begin()
        fill = 1 - out
        faded = self.fade.at(now)
        if self.before and faded < 1:
            self.screen.draw(self.before, placed(self.before.size, fill))
        if self.picture and not (menu.playing and not self.waiting):
            self.screen.draw(self.picture, placed(self.picture.size, fill), faded)
        if menu.playing and self.film.ready:
            self.screen.draw(self.film.texture, placed(self.film.texture.size, fill))
        pieces = self.pieces
        if out < 1:
            self.screen.draw(pieces["shade"], (0, 0, paint.WIDTH, paint.HEIGHT), fill)
            self.screen.draw(pieces["header"], (0, -72 * out, paint.WIDTH, 68))
            self.screen.draw(pieces["list"], (24 - 540 * out, 92, 500, 690))
            self.screen.draw(pieces["footer"], (0, 802 + 66 * out, paint.WIDTH, 62))
            if title:
                self.screen.draw(pieces["about"], (560, 500 + 40 * out, 564, 260), fill)
        if bar > 0:
            self.screen.draw(pieces["bar"], (0, paint.HEIGHT - 210 * bar, paint.WIDTH, 210))
        if self.trouble_until > now:
            self.say("message", self.trouble, lambda: paint.message(self.trouble))
            self.screen.draw(pieces["message"], (226, 397, 700, 70))
        self.screen.end()

    # ------------------------------------------------------------ the loop
    def step(self) -> None:
        now = time.monotonic()
        self.events(now)
        if not self.menu.playing:
            self.open_ahead(now)
        fresh = self.film.draw()
        if self.waiting and self.film.ready:
            self.begin(now)
        elif self.waiting and now - self.pressed_at > 12:
            self.failed(now)
        if self.menu.playing and not self.waiting:
            if self.film.over:
                self.stop(now)
            elif now - self.saved_at > SAVE_EVERY and not self.film.player.pause:  # a power cut loses 20 seconds
                self.saved_at = now
                self.library.save(self.menu.playing, self.film.at, self.film.seconds)
            if now > self.bar_until and not self.film.player.pause:
                self.bar_out.to(0, now)
                self.state = "" if self.bar_out.at(now) == 0 else self.state
        moving = any(motion.moving(now) for motion in (self.list_out, self.bar_out, self.fade))
        minute = self.said.get("header", (0, ""))[1] != time.strftime("%H:%M") and not self.menu.playing
        if self.dirty or moving or minute or (fresh and self.menu.playing) or self.was_moving:
            self.draw(time.monotonic())
            self.dirty = self.trouble_until > now
        else:
            # Asleep until a button or the film's next frame.
            waiting_to_open = not self.menu.playing and not self.film.path
            if event := pygame.event.wait(50 if waiting_to_open or self.menu.playing else 500):
                pygame.event.post(event)
        self.was_moving = moving  # one more frame, so a motion ends where it should

    def run(self) -> None:
        pygame.key.set_repeat(350, 70)  # the stick held scrolls
        try:
            while self.running:
                self.step()
        finally:
            if self.menu.playing:
                self.stop(time.monotonic())
            self.film.shutdown()
            pygame.quit()

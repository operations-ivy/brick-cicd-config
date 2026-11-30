"""brick-retro: retro games on brick9000 (RetroArch over the board).

    python3 -m brick_retro            # the daemon: launches RetroArch for a pad
    python3 -m brick_retro games      # rewrite the playlists, import old saves
    python3 -m brick_retro thumbnails # fetch missing box art, titles and screenshots
    python3 -m brick_retro videos     # the Movies and TV playlists, from presto's picks
    python3 -m brick_retro fetch SRC DST  # copy one film onto the SD card (the daemon runs it)

Turning a paired controller on opens RetroArch's game list over the board;
quitting RetroArch, or holding Home for 3 seconds, shows the board again.
Home held + D-pad up/down sets the volume. A RetroArch stuck waiting on I/O
(a film on the movies share when Wi-Fi stalls) is killed after STUCK_SECONDS.
While RetroArch runs, brick-status keeps the screen on (the flag file).
Picking a film or episode that isn't on the SD card yet shows a Downloading
screen with its progress, and plays it when it has arrived (store.py, fetch.py).
"""

import contextlib
import http.client
import os
import select
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import structlog

from . import fetch, games, logs, thumbnails, videos
from . import retro_metrics as rm
from .fetch import Download
from .pads import ABS_HAT0Y, Launcher, Volume, is_pad
from .store import Store

log = structlog.get_logger("brick-retro")
HOME = Path.home()


def env(name: str, default: str) -> str:
    return os.environ.get(f"BRICK_RETRO_{name}", default)


ROM_DIR = Path(env("ROM_DIR", str(HOME / "games/roms")))
SAVE_DIR = Path(env("SAVE_DIR", str(HOME / "games/saves")))
PLAYLIST_DIR = Path(env("PLAYLIST_DIR", str(HOME / ".config/retroarch/playlists")))
# Multi-disc games, one .m3u each (games.disc_games).
M3U_DIR = Path(env("M3U_DIR", str(HOME / "games/m3u")))
# The PS1 games converted for the PSP, as sync-roms mirrors them (games.link_eboots).
EBOOT_DIR = Path(env("EBOOT_DIR", str(HOME / "games/eboots")))
THUMB_DIR = Path(env("THUMB_DIR", str(HOME / ".config/retroarch/thumbnails")))
# Which thumbnails thumbnails.py has looked for and the server doesn't have.
THUMB_STATE = Path(env("THUMB_STATE", str(HOME / ".local/state/brick-retro/thumbnail-misses.json")))
CORE_DIR = Path(env("CORE_DIR", "/usr/lib/aarch64-linux-gnu/libretro"))
# BIOS files (sync-roms copies them; retroarch.cfg's system_directory).
SYSTEM_DIR = Path(env("SYSTEM_DIR", str(HOME / "games/system")))
APPEND_CONFIG = env("CONFIG", str(Path(__file__).resolve().parents[2] / "brick9000/retroarch/retroarch.cfg"))
# A CRT look for every console: crt-pi, a Raspberry Pi friendly CRT shader
# (brick9000/retroarch/shaders, vendored). BRICK_RETRO_SHADER= (empty) turns it off.
SHADER = env("SHADER", str(Path(__file__).resolve().parents[2] / "brick9000/retroarch/shaders/crt-pi.glslp"))
# brick9000's movies and shows (videos.py): presto's list, the share they play from.
VIDEOS_URL = env("VIDEOS_URL", "https://presto.brick.nozdormu.cloud/api/media/sync?device=brick9000")
MOVIES_MOUNT = Path(env("MOVIES_MOUNT", "/mnt/brick/movies"))
# brick9000's own copies (store.py), and the clip a film not downloaded yet links to.
VIDEO_DIR = Path(env("VIDEO_DIR", str(HOME / "videos")))
STATE_DIR = Path(env("STATE_DIR", str(HOME / ".local/state/brick-retro")))
DOWNLOADING_CLIP = Path(__file__).resolve().parents[2] / "brick9000/retroarch/downloading.mp4"
# Room left on the SD card after a download (saves, states, the OS).
VIDEO_RESERVE = int(float(env("VIDEO_RESERVE_GB", "10")) * 1e9)
# RetroArch's network commands (retroarch.cfg's network_cmd_*): SHOW_MSG for progress.
COMMAND_PORT = int(env("COMMAND_PORT", "55355"))
FLAG = Path(env("FLAG", os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "brick-retro.playing")))


def retroarch_running() -> bool:
    return subprocess.run(["pgrep", "-x", "retroarch"], stdout=subprocess.DEVNULL).returncode == 0


def retroarch_command(shader: str = SHADER) -> list[str]:
    """RetroArch with brick9000's settings, and the CRT shader for every core."""
    cmd = ["retroarch", "--appendconfig", APPEND_CONFIG]
    if shader:
        cmd += ["--set-shader", shader]
    return cmd


def start_retroarch(content: Path | None = None) -> None:
    log.info("starting RetroArch", content=str(content) if content is not None else None)
    rm.LAUNCHES.inc()
    cmd = retroarch_command()
    if content is not None:
        cmd.append(str(content))  # a film plays in RetroArch's built-in player straight away
    # Its own session: restarting brick-retro (a deploy) leaves a game alone.
    subprocess.Popen(cmd, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def restart_retroarch(content: Path) -> None:
    """Close RetroArch and open it again on content (a film that just arrived)."""
    subprocess.run(["pkill", "-TERM", "-x", "retroarch"])
    for _ in range(20):
        if not retroarch_running():
            break
        time.sleep(0.25)
    else:
        subprocess.run(["pkill", "-KILL", "-x", "retroarch"])
    start_retroarch(content)


def send_retroarch_command(command: str, port: int = COMMAND_PORT) -> None:
    """One of RetroArch's network commands, over UDP. Best effort: RetroArch
    may be starting or gone, and a lost progress message doesn't matter."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s, contextlib.suppress(OSError):
        s.sendto(command.encode(), ("127.0.0.1", port))


def retroarch_pids() -> list[str]:
    return subprocess.run(["pgrep", "-x", "retroarch"], capture_output=True, text=True).stdout.split()


def retroarch_stuck(proc: Path = Path("/proc")) -> bool:
    """Whether a RetroArch is in uninterruptible sleep (state D): waiting on a
    read that hasn't come back, like a film on the share when Wi-Fi stalls."""
    for pid in retroarch_pids():
        try:
            stat = (proc / pid / "stat").read_text()
        except OSError:
            continue  # it quit meanwhile
        if stat.rpartition(")")[2].split()[:1] == ["D"]:
            return True
    return False


class StuckWatch:
    """True once RetroArch has been stuck at every tick for `seconds`, then it
    starts over: a read or two in D state is normal, a frozen picture for a
    minute isn't."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.since: float | None = None

    def tick(self, stuck: bool, now: float) -> bool:
        if not stuck:
            self.since = None
            return False
        if self.since is None:
            self.since = now
        if now - self.since < self.seconds:
            return False
        self.since = None
        return True


def kill_stuck_retroarch() -> None:
    # SIGKILL gets through a CIFS wait (killable); SIGTERM would never be handled.
    log.warning("RetroArch stuck waiting on I/O: killing it (Home opens it again)")
    rm.CLOSES.inc(reason="stuck")
    subprocess.run(["pkill", "-KILL", "-x", "retroarch"])


def _open_paths(pid_dir: Path):
    """The paths a process has open (raises OSError if it has gone)."""
    for fd in (pid_dir / "fd").iterdir():
        try:
            yield fd.readlink()
        except OSError:
            continue  # closed meanwhile


def retroarch_open(root: Path, proc: Path = Path("/proc")) -> list[Path]:
    """The files under root RetroArch has open: its video player (the builtin
    ffmpeg core) keeps the film open while it's loaded."""
    found = []
    for pid in retroarch_pids():
        try:
            found += [p for p in _open_paths(proc / pid) if p.is_relative_to(root)]
        except OSError:
            continue  # it quit meanwhile
    return found


def video_playing(mount: Path = MOVIES_MOUNT, proc: Path = Path("/proc"), store: Path = VIDEO_DIR) -> bool:
    """Whether RetroArch has a film open, off the share or the SD card."""
    return bool(retroarch_open(mount, proc) or retroarch_open(store, proc))


class Videos:
    """Download-to-play, one tick a second: RetroArch opening a placeholder
    (the Downloading clip under a film's name) asks for that film. Its progress
    shows over the clip; once it's here, RetroArch reopens on it. Leaving the
    Downloading screen lets the download finish without playing it. Playing a
    copy keeps it on the card (store.py evicts after a week unplayed)."""

    def __init__(self, store: Store, mount: Path, opened: Callable[[], list[Path]] | None = None,
                 send: Callable[[str], None] = send_retroarch_command,
                 play: Callable[[Path], None] = restart_retroarch, reserve: int = VIDEO_RESERVE):
        self.store, self.mount, self.reserve = store, mount, reserve
        self.opened = opened or (lambda: retroarch_open(store.root))
        self.send, self.play = send, play
        self.download: Download | None = None
        self.told_at = float("-inf")
        self.noted: dict[str, float] = {}  # when each playing copy was last written down

    def label(self, rel: str) -> str:
        where = videos.entry(rel)
        return where[1] if where else Path(rel).stem

    def tick(self, now: float) -> None:
        opened = self.opened()
        self._note_played(opened, now)
        asked = next((p for p in opened if self.store.is_placeholder(p)), None)
        asked_rel = self.store.rel(asked) if asked is not None else None
        if asked is not None:
            self._ask(asked_rel, asked, now)
        self._advance(asked_rel, now)

    def _say(self, message: str, now: float, every: float) -> None:
        """A message over the picture, at most once every `every` seconds."""
        if now - self.told_at >= every:
            self.send(f"SHOW_MSG {message}")
            self.told_at = now

    def _note_played(self, opened: list[Path], now: float) -> None:
        for path in opened:
            if self.store.is_copy(path):
                rel = self.store.rel(path)
                if now - self.noted.get(rel, 0) >= 60:
                    self.store.played(rel, now)
                    self.noted[rel] = now

    def _advance(self, asked_rel: str | None, now: float) -> None:
        d = self.download
        if d is None:
            return
        d.tick(now)
        if not d.done:
            if asked_rel == d.rel:
                self._say(d.status(self.label(d.rel), now), now, 2)
            return
        self.download = None
        log.info("video downloaded", video=d.rel, retries=d.retries)
        rm.VIDEO_DOWNLOADS.inc()
        self.store.played(d.rel, now)
        if asked_rel == d.rel:
            self.play(d.dst)  # still on its Downloading screen: play it
        else:
            self.send(f"SHOW_MSG {self.label(d.rel)} is here")

    def _ask(self, rel: str, path: Path, now: float) -> None:
        if self.download is not None and self.download.rel == rel:
            return
        size = self.store.wanted().get(rel)
        if size is None:
            self._say("Not on brick9000's list any more", now, 5)
            return
        if not self.store.make_room(size, self.reserve, keep=rel):
            self._say("Not enough room on the SD card for this one", now, 5)
            return
        if self.download is not None:
            self.download.kill()  # another film was picked: its .part waits for next time
        log.info("video asked for", video=rel, bytes=size)
        self.download = Download(rel, self.mount / rel, path, size, now)


def stop_retroarch() -> None:
    log.info("no controller for a while: closing RetroArch (it saves a state first)")
    rm.CLOSES.inc(reason="idle")
    subprocess.run(["pkill", "-TERM", "-x", "retroarch"])


def force_quit_retroarch() -> None:
    log.info("Home held: closing RetroArch")
    rm.CLOSES.inc(reason="home")
    subprocess.run(["pkill", "-TERM", "-x", "retroarch"])
    for _ in range(10):
        if not retroarch_running():
            return
        time.sleep(0.5)
    subprocess.run(["pkill", "-KILL", "-x", "retroarch"])


def trusted_pads() -> list[str]:
    out = subprocess.run(["bluetoothctl", "devices", "Trusted"], capture_output=True, text=True).stdout
    macs = [line.split()[1] for line in out.splitlines() if line.startswith("Device ")]
    pads = []
    for mac in macs:
        info = subprocess.run(["bluetoothctl", "info", mac], capture_output=True, text=True).stdout
        if "Icon: input-gaming" in info:
            pads.append(mac)
    return pads


def redial() -> None:
    """Ask the trusted pads to reconnect, in the background (a page takes seconds)."""
    def run():
        for mac in trusted_pads():
            try:
                subprocess.run(["bluetoothctl", "connect", mac], capture_output=True, timeout=15)
            except subprocess.TimeoutExpired:
                log.info("pad didn't answer the redial", mac=mac)  # off or asleep; next pad
    threading.Thread(target=run, daemon=True).start()


# The Picade's speaker is very loud at full volume: never above MAX_VOLUME,
# in ten even notches up to it.
MAX_VOLUME = float(env("MAX_VOLUME", "0.5"))


def change_volume(step: int) -> None:
    # PipeWire's default sink (the Picade's DAC); WirePlumber remembers it.
    notch = f"{MAX_VOLUME / 10:.3f}{'+' if step > 0 else '-'}"
    subprocess.run(["wpctl", "set-volume", "-l", str(MAX_VOLUME), "@DEFAULT_AUDIO_SINK@", notch])


def set_flag(on: bool) -> None:
    if on:
        FLAG.touch()
    else:
        FLAG.unlink(missing_ok=True)


def daemon() -> None:
    import evdev  # apt: python3-evdev; imported here so tests don't need it

    def scan() -> dict[str, "evdev.InputDevice"]:
        found = {}
        for path in evdev.list_devices():
            try:
                d = evdev.InputDevice(path)
            except OSError:
                continue
            keys = set(d.capabilities().get(evdev.ecodes.EV_KEY, []))
            if is_pad(d.name, keys):
                found[path] = d
            else:
                d.close()
        return found

    pads = scan()
    launcher = Launcher(retroarch_running, start_retroarch, stop_retroarch, redial,
                        idle_exit_seconds=float(env("IDLE_EXIT_SECONDS", "900")), known=set(pads),
                        watching=video_playing,
                        video_exit_seconds=float(env("VIDEO_EXIT_SECONDS", str(4 * 3600))))
    volume = Volume(change_volume)
    stuck = StuckWatch(float(env("STUCK_SECONDS", "60")))
    films = Videos(Store(VIDEO_DIR, STATE_DIR, DOWNLOADING_CLIP), MOVIES_MOUNT)
    log.info("brick-retro up", pads=len(pads))
    while True:
        home = False
        readable, _, _ = select.select(list(pads.values()), [], [], 1.0)
        for d in readable:
            try:
                for e in d.read():
                    if e.type == evdev.ecodes.EV_KEY:
                        home |= volume.key(e.code, e.value, time.time())
                    elif e.type == evdev.ecodes.EV_ABS and e.code == ABS_HAT0Y:
                        volume.hat(e.value)
            except OSError:
                pass  # it disconnected; the rescan drops it
        current = scan()
        for path in set(pads) - set(current):
            log.info("controller gone", pad=pads[path].name)
        for path in set(current) - set(pads):
            log.info("controller connected", pad=current[path].name)
            rm.CONNECTS.inc()
        for path, d in current.items():
            if path in pads:
                d.close()
                current[path] = pads[path]
        for path in set(pads) - set(current):
            pads[path].close()
        pads = current
        if volume.held(time.time()) and retroarch_running():
            force_quit_retroarch()
            launcher.known = set(pads)  # and don't reopen it for the same pad
        if stuck.tick(retroarch_stuck(), time.monotonic()):
            kill_stuck_retroarch()
            launcher.known = set(pads)  # don't reopen it by itself: Home does
        launcher.tick(set(pads), home)
        films.tick(time.time())
        running = retroarch_running()
        set_flag(running)
        rm.RUNNING.set(int(running))
        rm.PADS.set(len(pads))
        rm.flush()


def main() -> None:
    logs.configure("brick-retro")
    if sys.argv[1:] == ["games"]:
        games.link_eboots(EBOOT_DIR, ROM_DIR)
        counts = games.write_playlists(ROM_DIR, PLAYLIST_DIR, CORE_DIR, M3U_DIR, SYSTEM_DIR)
        rm.write_games(counts)
        copied = games.import_saves(ROM_DIR, SAVE_DIR)
        log.info("playlists written", games=counts, saves_imported=len(copied))
        return
    if sys.argv[1:] == ["thumbnails"]:
        counts = thumbnails.sync(PLAYLIST_DIR, THUMB_DIR, THUMB_STATE,
                                 rate=float(env("THUMB_RATE", "1000000")))
        rm.write_thumbnails(counts)
        log.info("thumbnails synced", thumbnails=counts)
        return
    if sys.argv[1:2] == ["fetch"] and len(sys.argv) == 4:
        sys.exit(fetch.main(sys.argv[2], sys.argv[3]))
    if sys.argv[1:] == ["videos"]:
        store = Store(VIDEO_DIR, STATE_DIR, DOWNLOADING_CLIP)
        if evicted := store.evict():
            log.info("videos unplayed for a week, back to placeholders", videos=evicted)
        try:
            counts = videos.sync(VIDEOS_URL, store, PLAYLIST_DIR)
        except (OSError, ValueError, http.client.HTTPException) as e:
            # presto or brick2000 down: the old playlists still play once it's back,
            # and a failed unit would turn the board red over a cluster outage.
            log.warning("videos: presto's list unavailable, playlists unchanged", error=str(e))
            return
        log.info("video playlists written", videos=counts)
        return
    daemon()


if __name__ == "__main__":
    main()

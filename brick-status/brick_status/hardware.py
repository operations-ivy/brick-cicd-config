"""The front-panel buttons and the HDMI screen."""

import select
import subprocess
import time
from collections.abc import Callable

import structlog

log = structlog.get_logger(__name__)


class Debouncer:
    """Drop key-downs that are really contact bounce.

    The arcade buttons bounce: on brick9000 a release was sometimes followed
    by a second key-down 16-120ms later, even after holding the button for
    half a second. So the window runs from the last key-up, not the last
    key-down.
    """

    def __init__(self, window: float = 0.15):
        self.window = window
        self._released: dict[int, float] = {}

    def press(self, code: int, t: float) -> bool:
        released = self._released.get(code)
        return released is None or t - released >= self.window

    def release(self, code: int, t: float) -> None:
        self._released[code] = t


LEND_CHECK = 0.1  # seconds between looks at whether another program wants the buttons


class Grab:
    """Keeps the buttons to this program, except while they're lent to another.

    It only changes hands with every button up: a program that sees a press but
    not its release takes the button as held, and misses its next press.
    """

    def __init__(self, device, lent: Callable[[], bool]):
        self.device, self.lent = device, lent
        self.grabbed = False

    def settle(self) -> None:
        wanted = not self.lent()
        if wanted == self.grabbed or self.device.active_keys():
            return
        if wanted:
            self.device.grab()
        else:
            self.device.ungrab()
        self.grabbed = wanted


def watch_buttons(device_name: str, on_key: Callable[[int], None],
                  on_release: Callable[[int], None] | None = None,
                  lent: Callable[[], bool] = lambda: False) -> None:
    """Call on_key(code) for each key press on the named input device, forever,
    and on_release(code) for each key-up, each key-down through the Debouncer.

    The device is grabbed so presses only reach brick-status, not Chromium
    (Space would scroll the page, arrows would move around it). While lent()
    says so (the movie player is open), they reach the program on screen too.
    """
    import evdev  # apt: python3-evdev; imported here so tests don't need it

    debounce = Debouncer()
    while True:
        device = None
        for path in evdev.list_devices():
            d = evdev.InputDevice(path)
            if device is None and d.name == device_name:
                device = d
            else:
                d.close()
        if device is None:
            log.warning("input device not found, retrying", device=device_name)
            time.sleep(10)
            continue
        try:
            grab = Grab(device, lent)
            log.info("reading buttons", device=device.path)
            while True:
                grab.settle()
                if not select.select([device], [], [], LEND_CHECK)[0]:
                    continue
                for event in device.read():
                    if event.type != evdev.ecodes.EV_KEY:
                        continue
                    if event.value == 1 and debounce.press(event.code, event.timestamp()):
                        on_key(event.code)
                    elif event.value == 0:
                        debounce.release(event.code, event.timestamp())
                        if on_release is not None:
                            on_release(event.code)
        except OSError as e:
            log.warning("input device lost", error=str(e))
            time.sleep(5)


class Screen:
    """Turns the HDMI output on and off with wlopm (labwc supports its protocol)."""

    def __init__(self, wlopm: str = "wlopm"):
        self.wlopm = wlopm
        self.on: bool | None = None

    def set(self, on: bool) -> None:
        if on == self.on:
            return
        try:
            subprocess.run([self.wlopm, "--on" if on else "--off", "*"],
                           check=True, capture_output=True, timeout=10)
            self.on = on
        except (OSError, subprocess.SubprocessError) as e:
            # Usually the compositor isn't up yet; the next tick retries.
            log.warning("wlopm failed", error=str(e))

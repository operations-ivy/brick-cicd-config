"""brick-status: the status board daemon on brick9000.

Polls Prometheus, serves the board page Chromium shows in kiosk mode, reads
the front-panel buttons, drives the plasma button lights and the screen, and
pages a phone about problems that need a person (notify.py).

    python3 -m brick_status                # the daemon
    python3 -m brick_status notify --test  # send a test page
"""

import argparse
import os
import socket
import threading
import time
from pathlib import Path

import structlog

from . import board_metrics as bm
from . import (bus, bus_view, cameras, check, checks, host, lamp, lights, logs, night_shift, notify, party,
               party_sound, shipped, side, since, units, web)
from .board import ACTIVE, QUIET, Board
from .config import (BUTTON_ACTIONS, BUTTON_KEYS, CRT_BUTTON, KEY_CHECK_SIDE, KEY_LAMP, KEY_LEFT, KEY_PARTY,
                     KEY_RIGHT, KEY_WAKE, VIEWS, Settings)
from .hardware import Screen, watch_buttons

log = structlog.get_logger("brick-status")


class Status:
    """The latest check results, shared between the poller and the web server."""

    def __init__(self):
        self._lock = threading.Lock()
        self._summary = checks.summarize([])
        self._host = {"sshd": None, "internet": None}
        self._vitals: list[dict] = []
        self.updated = 0.0

    def set(self, summary: dict, host_state: dict, vitals: list[dict]) -> None:
        with self._lock:
            self._summary = summary
            self._host = host_state
            self._vitals = vitals
            self.updated = time.time()

    def get(self) -> dict:
        with self._lock:
            return {**self._summary, "host": self._host, "vitals": self._vitals}


def ntfy_from(settings: Settings) -> notify.Ntfy | None:
    topic = notify.read_topic(settings.ntfy_topic_file)
    if not topic:
        log.warning("no ntfy topic: pages are not sent", path=settings.ntfy_topic_file)
        return None
    return notify.Ntfy(settings.ntfy_url, topic, settings.ntfy_click)


def poll(settings: Settings, status: Status, wake: threading.Event) -> None:
    prom = checks.Prometheus(settings.prometheus_url)
    jenkins = checks.Jenkins(settings.jenkins_url, settings.jenkins_user, settings.jenkins_password)
    hostname = socket.gethostname()
    local = host.LocalVitals(hostname)
    state = Path(settings.notify_dir)
    pager = notify.Pager(state / "notify.json", state / "incidents.jsonl")
    ntfy = ntfy_from(settings)
    announcer = bus.start(settings, state)
    clock = since.Since(state / "anomalies-since.json")
    warm = since.TempWarnings()
    own_deploy = shipped.self_deploy(host=hostname.split(".")[0])  # every deploy restarts brick-status
    while True:
        started = time.monotonic()
        try:
            try:
                vitals = checks.cluster_vitals(prom)
            except Exception as e:  # shown as missing rows; the checks report the outage
                log.warning("vitals query failed", error=str(e))
                vitals = []
            vitals.append(local.read())
            warm.mark(vitals)
            internet = host.internet_up()
            summary = checks.summarize(checks.collect(prom, jenkins, internet)
                                       + units.board_checks(prom, hostname))
            hidden = checks.hidden_jobs(settings.board_file)
            jobs = checks.recent_jobs(jenkins)
            summary["recent"] = checks.recent_builds(jobs, hidden)
            summary["hidden_jobs"] = sorted(hidden)
            summary["nightshift"] = night_shift.rows(
                prom, jobs, checks.board_config(settings.board_file).get("night_shift"))
            summary["shipped"] = shipped.shipped(prom, jobs, own_deploy)
            sshd = host.sshd_running()
            host_state = {"sshd": sshd, "internet": internet}
            summary["since"] = clock.observe(
                since.anomaly_keys(summary, vitals, host_state, hostname), time.time())
            status.set(summary, host_state, vitals)
            wake.set()
            problems = notify.find_problems(summary, internet, vitals)
            pager.observe(*problems, time.time(), lambda problem: notify.facts(problem, summary, vitals))
            if announcer is not None:
                bm.BUS_EVENTS.inc(announcer.observe(*problems, time.time()))
            if notify.paused(settings.pages_paused_file):
                bm.PAGES.inc(notify.hold(pager), result="paused")
            elif internet:  # otherwise each send would stall the poll until it timed out
                sent, failed = notify.deliver(pager, ntfy)
                bm.PAGES.inc(sent, result="sent")
                bm.PAGES.inc(failed, result="failed")
            bm.record_summary(summary)
            bm.INTERNET.set(1 if internet else 0)
            bm.SSHD.set(1 if sshd else 0)
            bm.OPEN.set(len(pager.open))
            bm.QUEUED.set(len(pager.outbox))
            bm.POLLS.inc(result="ok")
        except Exception:
            # Keep polling; a dead poller would leave the board showing stale data.
            log.exception("poll failed", seconds=round(time.monotonic() - started, 3))
            bm.POLLS.inc(result="error")
        bm.POLL_SECONDS.set(time.monotonic() - started)
        bm.POLLED_AT.set(time.time())
        time.sleep(settings.poll_seconds)


NAMED_KEYS = {KEY_WAKE: "side", KEY_CHECK_SIDE: "check_side", KEY_LAMP: "lamp", KEY_PARTY: "party",
              KEY_LEFT: "left", KEY_RIGHT: "right"}


def button_name(code: int) -> str:
    """A cabinet key as a metric label: the view a button picks, or what it does."""
    if code in NAMED_KEYS:
        return NAMED_KEYS[code]
    if code in BUTTON_KEYS:
        i = BUTTON_KEYS.index(code)
        if i < len(BUTTON_ACTIONS):
            return BUTTON_ACTIONS[i]
        return "crt" if i == CRT_BUTTON else f"button{i + 1}"
    return "other"


def send_test_page(settings: Settings) -> None:
    ntfy = ntfy_from(settings)
    if ntfy is None:
        raise SystemExit(f"no ntfy topic in {settings.ntfy_topic_file}; run brick9000/install.sh")
    local = host.LocalVitals(socket.gethostname())
    time.sleep(1)  # CPU % is measured between two reads
    ntfy.send(notify.test_message(local.read()))
    print("Test page sent.")


def start_kafka_batteries(settings: Settings) -> cameras.KafkaBatteries | None:
    """The Ring batteries' Kafka reader, running, or None (and why) when the
    board can only poll Home Assistant."""
    if not settings.kafka_password:
        log.info("batteries from Home Assistant only", reason="no BRICK_STATUS_KAFKA_PASSWORD")
    elif cameras.Consumer is None:
        log.info("batteries from Home Assistant only", reason="no python3-confluent-kafka")
    else:
        batteries = cameras.KafkaBatteries(
            cameras.kafka_config(settings.kafka_bootstrap, settings.kafka_user, settings.kafka_password,
                                 settings.kafka_ca_file),
            settings.kafka_topic)
        threading.Thread(target=batteries.run, daemon=True).start()
        return batteries
    return None


def main() -> None:
    logs.configure("brick-status")
    settings = Settings.from_env()
    parser = argparse.ArgumentParser(prog="brick_status")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("notify", help="phone pages").add_argument(
        "--test", action="store_true", required=True, help="send a test page")
    args = parser.parse_args()
    if args.command == "notify":
        send_test_page(settings)
        return

    board = Board(VIEWS, settings.active_seconds, settings.quiet, settings.wake_seconds,
                  settings.sleep_morning, settings.board_state)
    status = Status()
    plasma = lights.Plasma(settings.plasma_url)
    screen = Screen(settings.wlopm)
    wake = threading.Event()  # set when anything changed, so lights react at once
    check_press = check.DoublePress()

    def start_check() -> None:
        started = check.start_job(settings.jenkins_url, settings.check_job, settings.webhook_secret_file)
        plasma.answer("check-started" if started else "check-unreachable")

    lamp_config = lamp.LampConfig.load(settings.lamp_file or lamp.DEFAULT_FILE)
    home_assistant = lamp.HomeAssistant(settings.ha_url, settings.ha_token)
    lamp_watch = lamp.LampWatch(home_assistant, lamp_config.entity)
    camera_watch = cameras.CameraWatch(home_assistant, settings.board_file, start_kafka_batteries(settings))

    def lamp_answered(gesture: str, answer: str) -> None:
        bm.LAMP.inc(gesture=gesture, result="unreachable" if answer == lamp.UNREACHABLE else "ok")
        # The lamp works in quiet hours too (that's when the night light is
        # for), but the button lights stay dark then.
        if board.mode(time.time()) != QUIET:
            plasma.answer(answer)
        lamp_watch.poke()  # the board shows the new state within a couple of seconds

    show = party.Show()
    lamp_party = party.LampParty(home_assistant, lamp_config.entity, show)
    sound = party_sound.Player(Path(settings.party_sound))
    threading.Thread(target=sound.prepare, daemon=True).start()

    def start_show() -> None:
        fresh = show.start()
        plasma.party()
        sound.play()
        log.info("party started", fresh=fresh)
        if fresh and lamp_config.enabled:
            threading.Thread(target=lamp_party.run, daemon=True).start()

    lamp_button = lamp.LampButton(
        lamp.Lamp(lamp_config, home_assistant),
        lamp.Gestures(lamp_config.double_seconds, lamp_config.long_seconds), lamp_answered)

    side_button = side.SideButton(board, settings.long_wake_seconds, settings.side_long_seconds,
                                  changed=wake.set)

    def on_release(code: int) -> None:
        if code == KEY_LAMP:
            lamp_button.release()
        elif code == KEY_WAKE:
            side_button.release()

    def on_key(code: int) -> None:
        now = time.time()
        bm.BUTTONS.inc(button=button_name(code))
        if code == KEY_LAMP:
            # Not while a game is open (COIN is a game's button then). It
            # doesn't wake the board: the lamp is for the room, not the screen.
            if lamp_config.enabled and not os.path.exists(settings.retro_flag):
                lamp_button.press()
            return
        if code == KEY_PARTY:
            # Any time, quiet hours too; not while a game is open (1UP is a
            # game's button then).
            if not os.path.exists(settings.retro_flag):
                start_show()
                wake.set()
            return
        if code == KEY_WAKE:
            if os.path.exists(settings.retro_flag):
                log.info("side button", did="ignored", reason="a game is open")
            else:
                side_button.press()
        elif code == KEY_CHECK_SIDE:  # twice: Jenkins' check-all
            if board.mode(now) != QUIET and not os.path.exists(settings.retro_flag):
                board.wake(now)
                if check_press.press(now):
                    threading.Thread(target=start_check, daemon=True).start()
                else:
                    plasma.answer("check-armed")
        elif code in BUTTON_KEYS:
            i = BUTTON_KEYS.index(code)
            if i < len(BUTTON_ACTIONS):
                board.press_view(VIEWS.index(BUTTON_ACTIONS[i]), now)
            elif i == CRT_BUTTON:
                # Not while a game is open: it's a game's button then.
                if os.path.exists(settings.retro_flag):
                    log.info("CRT button", crt="ignored", reason="a game is open")
                elif (full := board.toggle_crt(now)) is not None:
                    log.info("CRT button", crt="full screen" if full else "panel")
            else:  # a free button: input, nothing more
                board.wake(now)
        elif code in (KEY_LEFT, KEY_RIGHT):
            board.step_view(1 if code == KEY_RIGHT else -1, now)
        else:  # any other cabinet key counts as input (ignored while it's off)
            board.wake(now)
        wake.set()

    threading.Thread(target=poll, args=(settings, status, wake), daemon=True).start()
    threading.Thread(target=watch_buttons,
                     args=(settings.input_device_name, on_key, on_release, {KEY_LAMP}),
                     daemon=True).start()
    threading.Thread(target=lamp_button.run, daemon=True).start()
    threading.Thread(target=side_button.run, daemon=True).start()
    if lamp_config.enabled:
        threading.Thread(target=lamp_watch.run, daemon=True).start()
    threading.Thread(target=camera_watch.run, daemon=True).start()
    view = bus_view.start(settings, settings.board_file)
    threading.Thread(target=web.serve, args=(settings, board, status, lamp_watch if lamp_config.enabled else None,
                                             show, camera_watch, view),
                     daemon=True).start()
    log.info("brick-status up", prometheus=settings.prometheus_url,
             board=f"http://{settings.http_host}:{settings.http_port}")

    while True:
        wake.wait(timeout=1.0)
        wake.clear()
        now = time.time()
        if os.path.exists(settings.retro_flag):  # a game is open over the board
            board.keep_awake(now, 60)
        mode = board.mode(now)
        bm.one_hot(bm.MODE, "mode", mode, ("idle", "active", "quiet"))
        bm.one_hot(bm.VIEW, "view", board.views[board.view(now)], board.views)
        summary = status.get()
        showing = show.on()
        screen.set(mode != QUIET or showing)  # the show lights the screen at night too
        if showing:
            continue  # the button lights are the show's (its display outranks the board's)

        lights_state = "off" if mode == QUIET else "active" if mode == ACTIVE else "idle"
        bm.one_hot(bm.LIGHTS, "state", lights_state, ("off", "active", "idle"))
        if mode == QUIET:
            plasma.off()
        elif mode == ACTIVE:
            plasma.buttons(lights.view_states(summary), VIEWS, settings.button_slots, board.view(now))
        else:  # idle: the lights show the most important event
            all_checks = [c for g in summary["groups"].values() for c in g["checks"]]
            plasma.show(lights.idle_pattern(all_checks))


if __name__ == "__main__":
    main()

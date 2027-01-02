"""Settings, read from BRICK_STATUS_* environment variables."""

import os
from dataclasses import dataclass, field
from datetime import time

from .board import QuietSchedule

# brick9000's schedule: off overnight until 2026-10-09, then off through the
# work week (Monday 00:00 to Friday 16:00) and on all weekend.
DEFAULT_QUIET = ("00:00-06:00; 2026-10-09: Mon 00:01-Mon 16:00, Tue 00:00-Tue 16:00, "
                 "Wed 00:00-Wed 16:00, Thu 00:00-Thu 16:00, Fri 00:00-Fri 16:00")

# The board's screens (the redesign, brick-cicd-config#45; #173): home (everything on
# one screen, with what shipped lately), the cluster's lists (wigle-sync's checks
# among them), the night shift (scheduled work: CronJobs and Jenkins' timers),
# the anomalies, and every node's health over the whole screen (#193). The
# recent builds ("builds") left the buttons in #173, used once in a week; its
# page code and data stay, unused, in case it comes back.
VIEWS = ["overview", "cluster", "nightshift", "anomalies", "nodes"]
# What the six front-panel buttons do, in BUTTON_KEYS order: the top row picks
# a screen, the bottom row the anomalies' own page (the user, 2026-11-07) and
# the nodes' (button 5, the user, 2026-11-29). The sixth enlarges the CRT to the
# whole screen and back (CRT_BUTTON; button 5 from 2026-11-09 until the nodes
# took it; the check button moved off to the side, KEY_CHECK_SIDE).
# Shorter than BUTTON_KEYS: the rest do other things.
BUTTON_ACTIONS = list(VIEWS)
CRT_BUTTON = 5  # BUTTON_KEYS index: the CRT full screen and back

# Linux key codes the picade overlay's gpio_keys device sends for the six
# front-panel buttons (two rows of three), top row left to right, then the
# bottom row left to right. Checked on the hardware.
BUTTON_KEYS = [29, 56, 57, 42, 44, 45]
KEY_LEFT = 105
KEY_RIGHT = 106
# The button on the cabinet's left side (KEY_ESC): sleep and wake
# (board.Board.side_button). Checked on the hardware.
KEY_WAKE = 1
# The button on the cabinet's right side (ENT, KEY_ENTER): pressed twice, it
# starts Jenkins' check-all job (check.py; the user, 2026-11-12). No game uses
# it. Button 6 was the check button too until the CRT took it (2026-11-29).
KEY_CHECK_SIDE = 28
# The cabinet's front-right button (1UP, KEY_O): twenty seconds of light show on
# the buttons and the screen (party.py, #152). Checked on the hardware.
KEY_PARTY = 24
# The cabinet's front-left button (COIN, KEY_I): the movie player (brick-movies),
# and back to the board from it.
KEY_COIN = 23


def _ints(value: str) -> list[int]:
    return [int(v) for v in value.split(",") if v.strip()]


@dataclass
class Settings:
    prometheus_url: str = "https://prometheus.brick.nozdormu.cloud"
    # Jenkins runs on the cluster (jenkins/), through brick9000's own proxy;
    # read as its read-only brick-status user, whose password is in the env file.
    jenkins_url: str = "https://jenkins.brick.nozdormu.cloud"
    jenkins_user: str = "brick-status"
    jenkins_password: str = ""
    poll_seconds: float = 15.0
    http_host: str = "127.0.0.1"
    http_port: int = 8765
    # The plasma API (brick-plasma/), on this machine.
    plasma_url: str = "http://127.0.0.1:8766"
    # Seconds after the last button press before the board goes back to idle.
    active_seconds: float = 120.0
    cmatrix: str = "cmatrix"
    # The overview's CRT window plays these in turn (matrix.PROGRAMS names),
    # each for crt_minutes; ones that aren't installed are skipped. cmatrix only
    # (the user, 2026-11-08); the gallery is still there to name here.
    crt_programs: list[str] = field(default_factory=lambda: ["cmatrix"])
    crt_minutes: float = 360.0
    # When the screen and lights are off; see board.QuietSchedule for the format.
    quiet: QuietSchedule = field(default_factory=lambda: QuietSchedule.parse(DEFAULT_QUIET))
    # How long the side button turns everything on for, while it's quiet.
    wake_seconds: float = 1800.0
    # How long holding the side button keeps it on, when it's on already
    # (the user, 2026-11-23: 12 hours instead of the 30 minutes).
    long_wake_seconds: float = 12 * 3600.0
    # How long the side button is held before it counts as a hold.
    side_long_seconds: float = 0.8
    # A side-button sleep ends by this time of day at the latest, so one on a
    # Friday evening doesn't last the weekend (nothing is quiet then).
    sleep_morning: time = time(8, 0)
    # The check button's job, and Jenkins' webhook secret (install.sh's
    # copy for brick9000's Jenkins jobs; never logged).
    check_job: str = "check-all"
    # Home Assistant, as its Board user, for the Ring cameras' batteries when
    # Kafka can't give them (the token is in the env file, put there by
    # home-assistant's scripts/setup).
    ha_url: str = "https://homeassistant.brick.nozdormu.cloud"
    ha_token: str = ""
    # The Ring cameras' batteries from Kafka's home-assistant.batteries
    # (cameras.py), over the cluster's LAN listener: TLS from the cluster CA
    # and the brick-status KafkaUser's password (both put on brick9000 by
    # brick9000/kafka-credentials). No password: Home Assistant is polled.
    # bricktop only: every broker is advertised there, and it's the node that
    # keeps its Wi-Fi; the others are on the cable, off the LAN's mDNS
    # (brick-k8s-config kafka/kafka.yaml, 2026-12-10).
    kafka_bootstrap: str = "bricktop.local:31090"
    kafka_topic: str = "home-assistant.batteries"
    kafka_user: str = "brick-status"
    kafka_password: str = ""
    kafka_ca_file: str = os.path.expanduser("~/.config/brick-status/kafka-ca.crt")
    # The notification bus (bus.py, brick-k8s-config#46): the board's problems
    # as events on this topic, with the same user and listener. Beside the
    # phone pages, not instead of them.
    bus_topic: str = "notifications"
    bus_link: str = "https://status.brick.nozdormu.cloud"
    board_file: str = ""  # board.yaml: hidden_jobs (checks.hidden_jobs)
    webhook_secret_file: str = os.path.expanduser("~/.config/brick-jenkins/secrets/webhook_secret")
    # Plasma LED slot (0-9, 4 LEDs each) for each of the six buttons, in
    # BUTTON_KEYS order. brick9000's chain runs right to left along the top
    # row, then left to right along the bottom.
    button_slots: list[int] = field(default_factory=lambda: [2, 1, 0, 3, 4, 5])
    # brick-retro keeps this file while RetroArch is open: the screen stays on.
    retro_flag: str = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "brick-retro.playing")
    # brick-movies keeps this one while it's open: the keys are the player's.
    movies_flag: str = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "brick-movies.playing")
    movies_unit: str = "brick-movies.service"
    input_device_name: str = "gpio_keys"
    wlopm: str = "wlopm"
    # The volume page: wpctl, and the loudest its 100% goes as a fraction of the
    # DAC's full volume. Keep it the same as BRICK_RETRO_MAX_VOLUME.
    wpctl: str = "wpctl"
    max_volume: float = 0.5
    # Phone pages (notify.py). The topic name is the only thing keeping others
    # from reading or sending pages, so it lives in its own file, made by
    # install.sh; with no file, nothing is sent.
    ntfy_url: str = "https://ntfy.sh"
    ntfy_topic_file: str = os.path.expanduser("~/.config/brick-status/ntfy_topic")
    # While this file exists, no page goes out, whatever the topic file says,
    # and pages made meanwhile are dropped rather than queued (the user's
    # pause on everything that reaches the phone, 2026-10-26).
    pages_paused_file: str = os.path.expanduser("~/.config/brick-status/pages-paused")
    # Where tapping a page goes: the board's mirror, which only opens at home
    # (the name points at a LAN address). Empty for nowhere.
    ntfy_click: str = "https://status.brick.nozdormu.cloud"
    # The name the party button's show puts on screen and in the footer
    # (party.py). Set per cabinet in the env file; keep personal names there,
    # not in this public repo.
    party_name: str = "PARTY"
    # Open problems, unsent pages, and the incident log the weekly report reads.
    notify_dir: str = os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "brick-status")

    @classmethod
    def from_env(cls) -> "Settings":
        s = cls()
        env = os.environ.get
        s.prometheus_url = env("BRICK_STATUS_PROMETHEUS_URL", s.prometheus_url).rstrip("/")
        s.poll_seconds = float(env("BRICK_STATUS_POLL_SECONDS", s.poll_seconds))
        name = env("BRICK_STATUS_PARTY_NAME", "").strip() or s.party_name
        s.party_name = name[:16].upper()
        s.jenkins_url = env("BRICK_STATUS_JENKINS_URL", s.jenkins_url).rstrip("/")
        s.jenkins_user = env("BRICK_STATUS_JENKINS_USER", s.jenkins_user)
        s.jenkins_password = env("BRICK_STATUS_JENKINS_PASSWORD", s.jenkins_password)
        s.http_host = env("BRICK_STATUS_HTTP_HOST", s.http_host)
        s.http_port = int(env("BRICK_STATUS_HTTP_PORT", s.http_port))
        s.plasma_url = env("BRICK_STATUS_PLASMA_URL", s.plasma_url).rstrip("/")
        s.active_seconds = float(env("BRICK_STATUS_ACTIVE_SECONDS", s.active_seconds))
        s.input_device_name = env("BRICK_STATUS_INPUT_DEVICE", s.input_device_name)
        s.retro_flag = env("BRICK_STATUS_RETRO_FLAG", s.retro_flag)
        s.movies_flag = env("BRICK_STATUS_MOVIES_FLAG", s.movies_flag)
        s.wlopm = env("BRICK_STATUS_WLOPM", s.wlopm)
        s.wpctl = env("BRICK_STATUS_WPCTL", s.wpctl)
        s.max_volume = float(env("BRICK_STATUS_MAX_VOLUME", s.max_volume))
        s.cmatrix = env("BRICK_STATUS_CMATRIX", s.cmatrix)
        if v := env("BRICK_STATUS_CRT_PROGRAMS"):
            s.crt_programs = [n.strip() for n in v.split(",") if n.strip()]
        s.crt_minutes = float(env("BRICK_STATUS_CRT_MINUTES", s.crt_minutes))
        if v := env("BRICK_STATUS_QUIET"):
            s.quiet = QuietSchedule.parse(v)
        elif env("BRICK_STATUS_QUIET_START") and env("BRICK_STATUS_QUIET_END"):
            # The older daily-only settings.
            s.quiet = QuietSchedule.parse(f'{env("BRICK_STATUS_QUIET_START")}-{env("BRICK_STATUS_QUIET_END")}')
        s.wake_seconds = float(env("BRICK_STATUS_WAKE_SECONDS", s.wake_seconds))
        s.long_wake_seconds = float(env("BRICK_STATUS_LONG_WAKE_SECONDS", s.long_wake_seconds))
        s.side_long_seconds = float(env("BRICK_STATUS_SIDE_LONG_SECONDS", s.side_long_seconds))
        s.check_job = env("BRICK_STATUS_CHECK_JOB", s.check_job)
        s.ha_url = env("BRICK_STATUS_HA_URL", s.ha_url).rstrip("/")
        s.ha_token = env("BRICK_STATUS_HA_TOKEN", s.ha_token)
        s.kafka_bootstrap = env("BRICK_STATUS_KAFKA_BOOTSTRAP", s.kafka_bootstrap)
        s.kafka_topic = env("BRICK_STATUS_KAFKA_TOPIC", s.kafka_topic)
        s.kafka_user = env("BRICK_STATUS_KAFKA_USER", s.kafka_user)
        s.kafka_password = env("BRICK_STATUS_KAFKA_PASSWORD", s.kafka_password)
        s.kafka_ca_file = env("BRICK_STATUS_KAFKA_CA_FILE", s.kafka_ca_file)
        s.bus_topic = env("BRICK_STATUS_BUS_TOPIC", s.bus_topic)
        s.bus_link = env("BRICK_STATUS_BUS_LINK", s.bus_link)
        s.board_file = env("BRICK_STATUS_BOARD_FILE", s.board_file)
        s.webhook_secret_file = env("BRICK_STATUS_WEBHOOK_SECRET_FILE", s.webhook_secret_file)
        if v := env("BRICK_STATUS_SLEEP_MORNING"):
            s.sleep_morning = time.fromisoformat(v)
        if v := env("BRICK_STATUS_BUTTON_SLOTS"):
            s.button_slots = _ints(v)
        s.ntfy_url = env("BRICK_STATUS_NTFY_URL", s.ntfy_url).rstrip("/")
        s.ntfy_topic_file = env("BRICK_STATUS_NTFY_TOPIC_FILE", s.ntfy_topic_file)
        s.pages_paused_file = env("BRICK_STATUS_PAGES_PAUSED_FILE", s.pages_paused_file)
        s.ntfy_click = env("BRICK_STATUS_NTFY_CLICK", s.ntfy_click)
        s.notify_dir = env("BRICK_STATUS_NOTIFY_DIR", s.notify_dir)
        return s

    @property
    def party_sound(self) -> str:
        """The party button's sound, made at start (party_sound.py)."""
        return os.path.join(self.notify_dir, "party.wav")

    @property
    def board_state(self) -> str:
        """The side button's sleep, kept across restarts (board.Board)."""
        return os.path.join(self.notify_dir, "board.json")

"""The notification bus on the board (brick-k8s-config#46, step 5's second
half): what's firing anywhere in the homelab, on the Anomalies page (button 4)
and in its count on Home.

FiringEvents reads Kafka's `notifications` topic from its start (it keeps 7
days) and keeps the newest event of each key while it's firing; its resolve
removes it. So a restart rebuilds what's firing, and nothing is committed.
board.yaml's `bus.subscriptions` (brick_observe.notify's rules, first match
wins, action `show` or `hide`) choose what the board shows, read again every
`RULES_SECONDS`. By default the board's own events (source brick-status) are
hidden, since its checks already show them, and the rest at warning or worse
are shown.

Off without BRICK_STATUS_KAFKA_PASSWORD, python3-confluent-kafka or
brick-observe, as for the batteries and bus.py.
"""

import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

import structlog

from . import cameras, checks
from .bus import brick_notify

log = structlog.get_logger(__name__)

SHOW, HIDE = "show", "hide"
# board.yaml's bus.subscriptions when it has none, or none the board can read.
DEFAULT_RULES = [
    {"sources": ["brick-status"], "action": HIDE},
    {"min_severity": "warning", "action": SHOW},
]
RULES_SECONDS = 30.0


class FiringEvents:
    """Every event on the bus that's still firing, by key. run() loops for
    ever: start it as a daemon thread. It's live while the brokers answered
    within `live_seconds`."""

    def __init__(self, config: dict, topic: str, live_seconds: float = 120.0,
                 check_seconds: float = 30.0, clock: Callable[[], float] = time.monotonic):
        self.config, self.topic = config, topic
        self.live_seconds, self.check_seconds, self.clock = live_seconds, check_seconds, clock
        # Read by other threads, replaced whole by run(): no lock.
        self.firing: dict[str, Any] = {}
        self._answered_at: float | None = None

    def live(self) -> bool:
        return self._answered_at is not None and self.clock() - self._answered_at < self.live_seconds

    def take(self, value: bytes | None) -> None:
        try:
            event = brick_notify.Event.from_json(value)
        except brick_notify.InvalidEvent as e:
            log.warning("not a notification event", topic=self.topic, error=str(e))
            return
        firing = dict(self.firing)  # a copy, swapped in whole: no lock
        if event.state == "resolved":
            firing.pop(event.key, None)
        else:
            firing[event.key] = event
        self.firing = firing

    def answered(self) -> None:
        if not self.live():
            log.info("kafka answering", topic=self.topic)
        self._answered_at = self.clock()

    def run(self) -> None:
        partition = cameras.TopicPartition(self.topic, 0)  # the topic has one
        consumer = cameras.Consumer(self.config)
        consumer.assign([cameras.TopicPartition(self.topic, 0, cameras.OFFSET_BEGINNING)])
        checked = float("-inf")
        while True:
            if (message := consumer.poll(5.0)) is not None:
                if error := message.error():  # a refused password or ACL shows here
                    log.warning("kafka error", topic=self.topic, error=str(error))
                else:
                    self.take(message.value())
            if self.clock() - checked >= self.check_seconds:
                checked = self.clock()
                try:  # the brokers answering, not only a quiet topic
                    consumer.get_watermark_offsets(partition, timeout=10)
                except cameras.KafkaException as e:
                    if self.live():
                        log.warning("kafka unreachable", topic=self.topic, error=str(e))
                else:
                    self.answered()


def subscriptions(board: Mapping[str, Any]) -> list:
    """board.yaml's bus.subscriptions, each action show or hide; ValueError if
    the board can't read them."""
    rules = (board.get("bus") or {}).get("subscriptions") or DEFAULT_RULES
    if not isinstance(rules, list):
        raise ValueError("bus.subscriptions is not a list")
    subs = brick_notify.subscriptions(rules)
    for i, sub in enumerate(subs):
        if sub.action not in (SHOW, HIDE):
            raise ValueError(f"subscription {i}: action {sub.action!r} is not {SHOW} or {HIDE}")
    return subs


def row(event: Any) -> dict:
    return {"source": event.source, "kind": event.kind, "subject": event.subject,
            "severity": event.severity, "text": event.text, "time": event.time, "link": event.link}


class BusView:
    """/api/state's `bus`: whether Kafka answers, and the firing events
    board.yaml's subscriptions show, newest first."""

    def __init__(self, events: FiringEvents, board_file: str = "",
                 clock: Callable[[], float] = time.monotonic):
        self.events, self.board_file, self.clock = events, board_file, clock
        self._subs: list = []
        self._read_at = float("-inf")

    def _rules(self) -> list:
        if self.clock() - self._read_at >= RULES_SECONDS:
            self._read_at = self.clock()
            try:
                self._subs = subscriptions(checks.board_config(self.board_file))
            except ValueError as e:
                log.warning("board.yaml bus.subscriptions unreadable; the defaults instead", error=str(e))
                self._subs = brick_notify.subscriptions(DEFAULT_RULES)
        return self._subs

    def get(self) -> dict:
        subs = self._rules()
        shown = [e for e in self.events.firing.values()
                 if (sub := brick_notify.match(subs, e)) is not None and sub.action == SHOW]
        return {"live": self.events.live(),
                "events": [row(e) for e in sorted(shown, key=lambda e: e.time, reverse=True)]}


def start(settings, board_file: str = "") -> BusView | None:
    """The board's view of the bus, its reader running; None (and why) when it's off."""
    if not settings.kafka_password:
        log.info("bus view off", reason="no BRICK_STATUS_KAFKA_PASSWORD")
    elif cameras.Consumer is None:
        log.info("bus view off", reason="no python3-confluent-kafka")
    elif brick_notify is None:
        log.info("bus view off", reason="no brick-observe")
    else:
        events = FiringEvents(
            cameras.kafka_config(settings.kafka_bootstrap, settings.kafka_user, settings.kafka_password,
                                 settings.kafka_ca_file),
            settings.bus_topic)
        threading.Thread(target=events.run, daemon=True).start()
        return BusView(events, board_file)
    return None

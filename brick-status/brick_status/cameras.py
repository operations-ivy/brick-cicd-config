"""The Ring cameras' batteries, for the board's LAMP · SPEAKER · RING tile.

Which cameras, and their names on the board, are board.yaml's `cameras`, each
with its battery sensor in Home Assistant (the Ring integration).

Home Assistant writes every change of a battery sensor to Kafka's
home-assistant.batteries topic (home-assistant: ha/kafka.yaml), keyed by
entity_id. KafkaBatteries reads that topic from the start and keeps the
newest reading of each sensor, so a change shows on the board at once. A
camera Kafka hasn't given a reading for, or every camera while Kafka can't be
reached, is read from Home Assistant's API instead (as the Board user, like
the lamp), every minute.
"""

import json
import time
from collections.abc import Callable
from typing import Any

import structlog

from . import checks
from .lamp import HomeAssistant

try:  # python3-confluent-kafka (install.sh); without it, only Home Assistant
    from confluent_kafka import OFFSET_BEGINNING, Consumer, KafkaException, TopicPartition
except ImportError:
    Consumer = None

log = structlog.get_logger(__name__)


def percent(value: Any) -> int | None:
    """A sensor state as a whole percent, or None when it isn't a number
    (unavailable, unknown)."""
    try:
        return round(float(value))
    except (TypeError, ValueError):
        return None


def battery(ha: HomeAssistant, entity: str) -> int | None:
    """The sensor's charge from Home Assistant's API, or None."""
    if (data := ha.state(entity)) is None:
        return None
    return percent(data.get("state"))


def reading(payload: bytes) -> int | None:
    """A topic record's charge: the value is the sensor's state as JSON."""
    try:
        return percent(json.loads(payload).get("state"))
    except (ValueError, AttributeError):
        return None


def configured(board: dict) -> list[tuple[str, str]]:
    """board.yaml's cameras: (name on the board, battery sensor)."""
    return [(str(c["name"]), str(c["battery"]))
            for c in board.get("cameras") or []
            if isinstance(c, dict) and c.get("name") and c.get("battery")]


def kafka_config(bootstrap: str, user: str, password: str, ca_file: str) -> dict:
    """librdkafka's settings for the cluster's LAN listener. The group is
    never joined (the partition is assigned) and nothing is committed: every
    start reads the compacted topic from the beginning."""
    return {
        "bootstrap.servers": bootstrap,
        "security.protocol": "SASL_SSL",
        "sasl.mechanisms": "SCRAM-SHA-512",
        "sasl.username": user,
        "sasl.password": password,
        "ssl.ca.location": ca_file,
        "group.id": user,
        "enable.auto.commit": False,
    }


class KafkaBatteries:
    """The newest reading of each battery sensor in the topic. run() loops
    for ever: start it as a daemon thread. It's live while the brokers
    answered within `live_seconds`."""

    def __init__(self, config: dict, topic: str, live_seconds: float = 120.0,
                 check_seconds: float = 30.0, clock: Callable[[], float] = time.monotonic):
        self.config, self.topic = config, topic
        self.live_seconds, self.check_seconds, self.clock = live_seconds, check_seconds, clock
        # Read by other threads, replaced whole by run(): no lock.
        self.readings: dict[str, int | None] = {}
        self._answered_at: float | None = None

    def live(self) -> bool:
        return self._answered_at is not None and self.clock() - self._answered_at < self.live_seconds

    def take(self, key: bytes | None, value: bytes | None) -> None:
        if not key:
            return
        entity = key.decode()
        readings = dict(self.readings)  # a copy, swapped in whole: no lock
        if value is None:  # a tombstone: the sensor is gone
            readings.pop(entity, None)
        else:
            readings[entity] = reading(value)
        self.readings = readings

    def answered(self) -> None:
        if not self.live():
            log.info("kafka answering", topic=self.topic)
        self._answered_at = self.clock()

    def run(self) -> None:
        consumer = Consumer(self.config)
        consumer.assign([TopicPartition(self.topic, 0, OFFSET_BEGINNING)])
        checked = float("-inf")
        while True:
            if (message := consumer.poll(5.0)) is not None:
                if error := message.error():  # a refused password or ACL shows here
                    log.warning("kafka error", topic=self.topic, error=str(error))
                else:
                    self.take(message.key(), message.value())
            if self.clock() - checked >= self.check_seconds:
                checked = self.clock()
                try:  # the brokers answering, not only a quiet topic
                    consumer.get_watermark_offsets(TopicPartition(self.topic, 0), timeout=10)
                except KafkaException as e:
                    if self.live():
                        log.warning("kafka unreachable", topic=self.topic, error=str(e))
                else:
                    self.answered()


class CameraWatch:
    """Every camera's battery for the board: Kafka's reading while it's live
    and has one, else Home Assistant's, polled every `every` seconds for
    just those cameras. run() loops for ever: start it as a daemon thread."""

    def __init__(self, ha: HomeAssistant, board_file: str = "",
                 kafka: KafkaBatteries | None = None, every: float = 60.0):
        self.ha, self.board_file, self.kafka, self.every = ha, board_file, kafka, every
        # Read by the web thread, replaced whole by run(): no lock.
        self._cameras: list[tuple[str, str]] = []
        self._polled: dict[str, int | None] = {}

    def _fresh(self) -> dict[str, int | None]:
        return self.kafka.readings if self.kafka is not None and self.kafka.live() else {}

    def get(self) -> list[dict]:
        fresh = self._fresh()
        return [{"name": name, "battery": fresh[entity], "via": "kafka"} if entity in fresh
                else {"name": name, "battery": self._polled.get(entity), "via": "ha"}
                for name, entity in self._cameras]

    def refresh(self) -> None:
        self._cameras = configured(checks.board_config(self.board_file))
        fresh = self._fresh()
        self._polled = {entity: battery(self.ha, entity)
                        for _, entity in self._cameras if entity not in fresh}

    def run(self) -> None:
        while True:
            self.refresh()
            time.sleep(self.every)

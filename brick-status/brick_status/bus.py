"""The board's problems on the notification bus (brick-k8s-config#46):
Kafka's `notifications` topic, which any device, service or app reads and
picks from (brick-observe's brick_observe.notify has the event's schema).

The same problems notify.py pages about (notify.find_problems), announced
in three steps, so each consumer chooses how early it wants to hear:

- `warning` the poll a problem first shows up;
- `critical` once it has lasted its page hold (notify.HOLDS), the moment a
  page would go out, paused or not;
- `resolved` when it clears (only when the poll could see its kind, as for
  pages).

This sits beside the phone pages and changes nothing about them: notify.py,
its ntfy settings and the pause file are untouched.

Events go out through one long-lived Kafka producer, which queues and
retries while Kafka is unreachable (up to BUS_TIMEOUT). Only the open
problems are kept across restarts (bus.json); events still queued when
brick-status stops are lost.

Event kinds (source `brick-status`, subject the host where there is one):

| Problem | Kind |
| --- | --- |
| unreachable | `board.prometheus.unreachable` |
| control-plane | `cluster.control-plane.down` |
| node | `cluster.node.down` |
| upnp | `network.upnp.forward-open` |
| wigle | `wigle-sync.stuck` |
| disk | `host.disk.full` |
"""

import json
import os
import tempfile
from pathlib import Path

import structlog

from .notify import DISK_LIMIT, HOLDS, Problem

try:  # brick-observe (brick9000/install.sh); without it, no bus
    from brick_observe import notify as bus
except ImportError:
    bus = None

log = structlog.get_logger("brick-status.bus")

SOURCE = "brick-status"
# librdkafka's queue: how long an event waits for Kafka before it's dropped.
BUS_TIMEOUT_MS = 3_600_000

KINDS = {
    "unreachable": "board.prometheus.unreachable",
    "control-plane": "cluster.control-plane.down",
    "node": "cluster.node.down",
    "upnp": "network.upnp.forward-open",
    "wigle": "wigle-sync.stuck",
    "disk": "host.disk.full",
}
# Plain English, one line each: firing, then resolved. {subject} is a host.
TEXTS = {
    "unreachable": ("The board can't reach Prometheus, though the internet is up",
                    "The board reaches Prometheus again"),
    "control-plane": ("The control plane is down", "The control plane is back"),
    "node": ("{subject} is NotReady", "{subject} is Ready again"),
    "upnp": ("A UPnP port forward to the internet is open", "No unexpected UPnP forwards are open"),
    "wigle": ("wigle-sync's last sync is failing", "wigle-sync is syncing again"),
    "disk": (f"{{subject}}'s disk is over {DISK_LIMIT:.0f}%", f"{{subject}}'s disk is under {DISK_LIMIT:.0f}% again"),
}


def event(problem: Problem, severity: str, resolved: bool = False, link: str = ""):
    """The problem as a bus event (brick_observe.notify.Event)."""
    firing, cleared = TEXTS[problem.kind]
    text = (cleared if resolved else firing).format(subject=problem.subject)
    return bus.Event(source=SOURCE, kind=KINDS[problem.kind], severity=severity,
                     subject=problem.subject or problem.kind, text=text, link=link,
                     state="resolved" if resolved else "firing")


class Announcer:
    """Turns each poll's problems into bus events, remembering open problems
    (and the severity announced for each) in a small JSON file."""

    def __init__(self, state_path: Path, send, holds: dict[str, float] = HOLDS, link: str = ""):
        self.state_path, self.send, self.holds, self.link = state_path, send, holds, link
        try:
            self.open: dict[str, dict] = json.loads(state_path.read_text()).get("open", {})
        except (OSError, ValueError):
            self.open = {}

    def observe(self, problems: list[Problem], seen: set[str], now: float) -> int:
        """Announce what changed in this poll; returns how many events went out."""
        current = {p.key: p for p in problems}
        sent, changed = 0, False
        for key, p in current.items():
            if key not in self.open:
                self.open[key] = {"kind": p.kind, "subject": p.subject, "since": now, "severity": None}
        for key, entry in list(self.open.items()):
            problem = Problem(entry["kind"], entry["subject"])
            if key in current:
                severity = "critical" if now - entry["since"] >= self.holds[problem.kind] else "warning"
                if severity != entry["severity"]:
                    sent += self._send(event(problem, severity, link=self.link))
                    entry["severity"] = severity
                    changed = True
            elif problem.kind in seen or key in seen:
                sent += self._send(event(problem, entry["severity"] or "warning", resolved=True, link=self.link))
                del self.open[key]
                changed = True
        if changed:
            self._save()
        return sent

    def _send(self, e) -> int:
        try:
            self.send(e)
        except Exception as error:  # the producer's queue is full, say: the board carries on
            log.warning("bus event not queued", kind=e.kind, subject=e.subject, error=str(error))
            return 0
        log.info("bus event", kind=e.kind, subject=e.subject, severity=e.severity, state=e.state)
        return 1

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, prefix=".bus-")
        with os.fdopen(fd, "w") as f:
            json.dump({"open": self.open}, f)
        os.replace(tmp, self.state_path)


def start(settings, state_dir: Path) -> Announcer | None:
    """The announcer with its producer, or None (and why) when the bus is off."""
    if bus is None:
        log.info("notification bus off", reason="no brick-observe")
        return None
    if not settings.kafka_password:
        log.info("notification bus off", reason="no BRICK_STATUS_KAFKA_PASSWORD")
        return None
    try:
        config = bus.kafka_config(settings.kafka_bootstrap, user=settings.kafka_user,
                                  password=settings.kafka_password, ca_file=settings.kafka_ca_file)
        producer = bus.Producer(config | {"message.timeout.ms": str(BUS_TIMEOUT_MS)}, topic=settings.bus_topic)
    except Exception as e:  # e.g. no python3-confluent-kafka
        log.warning("notification bus off", reason=str(e))
        return None
    log.info("notification bus on", topic=settings.bus_topic)
    return Announcer(state_dir / "bus.json", producer.send, link=settings.bus_link)

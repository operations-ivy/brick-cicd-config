"""bus.py: the board's problems as notification-bus events. Needs brick-observe
(brick9000/install.sh); skipped where it isn't installed."""

import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

from brick_status import bus, notify
from brick_status.notify import Problem

# Not notify.HOLDS: shorter, and upnp's 0 is what test_no_hold_is_critical_at_once needs.
HOLDS = {"node": 600, "upnp": 0, "disk": 3600, "unreachable": 1800, "control-plane": 1800, "wigle": 36000}


@unittest.skipIf(bus.brick_notify is None, "brick-observe isn't installed")
class AnnouncerTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sent = []
        self.announcer = self.make()

    def make(self):
        return bus.Announcer(self.dir / "bus.json", self.sent.append, holds=HOLDS, link="https://status.example")

    def steps(self):
        return [(e.kind, e.subject, e.severity, e.state) for e in self.sent]

    def test_warning_then_critical_then_resolved(self):
        node = Problem("node", "brick666")
        self.assertEqual(self.announcer.observe([node], {"node"}, 0), 1)
        self.announcer.observe([node], {"node"}, 300)    # still a warning: nothing new
        self.announcer.observe([node], {"node"}, 600)    # held long enough to page
        self.announcer.observe([], {"node"}, 900)
        self.assertEqual(self.steps(), [
            ("cluster.node.down", "brick666", "warning", "firing"),
            ("cluster.node.down", "brick666", "critical", "firing"),
            ("cluster.node.down", "brick666", "critical", "resolved"),
        ])
        self.assertEqual(self.sent[0].key, self.sent[2].key)
        self.assertEqual(self.sent[0].text, "brick666 is NotReady")
        self.assertEqual(self.sent[2].text, "brick666 is Ready again")
        self.assertEqual(self.sent[0].link, "https://status.example")

    def test_no_hold_is_critical_at_once(self):
        self.announcer.observe([Problem("upnp")], {"upnp"}, 0)
        self.assertEqual(self.steps(), [("network.upnp.forward-open", "upnp", "critical", "firing")])

    def test_a_problem_out_of_sight_has_not_cleared(self):
        self.announcer.observe([Problem("node", "brick666")], {"node"}, 0)
        self.announcer.observe([], set(), 60)            # Prometheus unreachable: can't tell
        self.assertEqual(len(self.sent), 1)
        self.announcer.observe([], {"node"}, 120)
        self.assertEqual(self.sent[-1].state, "resolved")
        self.assertEqual(self.sent[-1].severity, "warning")

    def test_disk_is_seen_per_host(self):
        disk = Problem("disk", "brick2000")
        self.announcer.observe([disk], {"disk:brick2000"}, 0)
        self.announcer.observe([], {"disk:brick666"}, 60)
        self.assertEqual(len(self.sent), 1)
        self.announcer.observe([], {"disk:brick2000"}, 120)
        self.assertEqual(self.sent[-1].text, f"brick2000's disk is under {notify.DISK_LIMIT:.0f}% again")

    def test_an_unreadable_state_file_starts_empty(self):
        (self.dir / "bus.json").write_text("[1, 2]")
        self.assertEqual(self.make().open, {})
        (self.dir / "bus.json").write_text("{not json")
        self.assertEqual(self.make().open, {})

    def test_open_problems_survive_a_restart(self):
        self.announcer.observe([Problem("node", "brick666")], {"node"}, 0)
        self.assertEqual(json.loads((self.dir / "bus.json").read_text())["open"]["node:brick666"]["severity"],
                         "warning")
        again = self.make()
        again.observe([Problem("node", "brick666")], {"node"}, 30)  # not announced twice
        self.assertEqual(len(self.sent), 1)

    def test_a_failed_send_does_not_stop_the_poll(self):
        def refuse(event):
            raise BufferError("queue full")
        announcer = bus.Announcer(self.dir / "other.json", refuse, holds=HOLDS)
        self.assertEqual(announcer.observe([Problem("upnp")], {"upnp"}, 0), 0)

    def test_every_problem_kind_has_an_event(self):
        self.assertEqual(set(bus.KINDS), set(notify.HOLDS))
        self.assertEqual(set(bus.TEXTS), set(notify.HOLDS))
        for kind in notify.HOLDS:
            for resolved in (False, True):
                with self.subTest(kind=kind, resolved=resolved):
                    e = bus.event(Problem(kind, "brick666"), "warning", resolved)
                    self.assertNotRegex(e.text, r"[{}]")


class StartTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def settings(self, **overrides):
        values = dict(kafka_password="", kafka_bootstrap="k:1", kafka_user="brick-status", kafka_ca_file="",
                      bus_topic="notifications", bus_link="")
        return SimpleNamespace(**(values | overrides))

    def test_off_without_a_password(self):
        self.assertIsNone(bus.start(self.settings(), self.dir))

    @unittest.skipIf(bus.brick_notify is None, "brick-observe isn't installed")
    def test_off_when_the_producer_cannot_start(self):
        with unittest.mock.patch.object(bus.brick_notify, "Producer", side_effect=ImportError("no confluent_kafka")):
            self.assertIsNone(bus.start(self.settings(kafka_password="x"), self.dir))


if __name__ == "__main__":
    unittest.main()

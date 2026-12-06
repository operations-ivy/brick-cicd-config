"""bricktop/bricktop_hub.py against a fake hub (stdlib unittest; no liquidctl needed)."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bricktop_hub as hub

STATUS = [("Fan 1 control mode", None, ""), ("Fan 1 duty", 50, "%"), ("Fan 1 speed", 0, "rpm"),
          ("Fan 2 control mode", "DC", ""), ("Fan 2 duty", 50, "%"), ("Fan 2 speed", 1045, "rpm"),
          ("Fan 3 control mode", "DC", ""), ("Fan 3 duty", 50, "%"), ("Fan 3 speed", 1048, "rpm"),
          ("Noise level", 56, "dB")]


class FakeDevice:
    def __init__(self, status=STATUS):
        self.status = status
        self.calls = []

    def get_status(self):
        return self.status

    def set_fixed_speed(self, channel, duty):
        self.calls.append(("speed", channel, duty))

    def set_color(self, channel, mode, colors, speed="normal"):
        self.calls.append(("color", channel, mode, tuple(colors[0]), len(colors)))


class Curve(unittest.TestCase):
    def test_points_and_between(self):
        self.assertEqual(hub.duty_for(30), 35)
        self.assertEqual(hub.duty_for(55), 45)
        self.assertEqual(hub.duty_for(60), 52)  # halfway from 45 to 60, rounded
        self.assertEqual(hub.duty_for(90), 100)

    def test_never_below_the_floor(self):
        self.assertEqual(hub.duty_for(-10, ((0, 0), (100, 100))), hub.FLOOR)

    def test_up_at_once_down_with_hysteresis(self):
        self.assertEqual(hub.next_duty(None, 40), 35)  # first reading sets it
        self.assertEqual(hub.next_duty(45, 65), 60)  # hotter: up
        self.assertIsNone(hub.next_duty(60, 64))  # a degree cooler: within the hysteresis
        self.assertEqual(hub.next_duty(60, 55), 48)  # well cooler: down to the curve at 57 °C

    def test_small_changes_are_not_sent_but_100_is(self):
        self.assertIsNone(hub.next_duty(45, 56))  # +1.5 %
        self.assertEqual(hub.next_duty(99, 90), 100)


class Sensors(unittest.TestCase):
    def fake_hwmon(self, chips):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for i, (name, files) in enumerate(chips):
            chip = root / f"hwmon{i}"
            chip.mkdir()
            (chip / "name").write_text(name + "\n")
            for f, text in files.items():
                (chip / f).write_text(text + "\n")
        return root

    def test_package_temperature_from_coretemp(self):
        root = self.fake_hwmon([("nvme", {"temp1_input": "56850"}),
                                ("coretemp", {"temp1_label": "Package id 0", "temp1_input": "32000",
                                              "temp2_label": "Core 0", "temp2_input": "90000"})])
        self.assertEqual(hub.cpu_temp(root), 32.0)

    def test_no_coretemp_is_an_error(self):
        with self.assertRaises(RuntimeError):
            hub.cpu_temp(self.fake_hwmon([("acpitz", {"temp1_input": "27800"})]))


class Status(unittest.TestCase):
    def test_parse(self):
        r = hub.parse_status(STATUS)
        self.assertEqual(r.fans["fan2"], hub.Fan(rpm=1045, duty=50))
        self.assertEqual(r.fans["fan1"], hub.Fan(rpm=0, duty=50))
        self.assertEqual(r.noise, 56.0)

    def test_a_stall_counts_after_three_polls(self):
        watch = hub.StallWatch()
        stalled = hub.parse_status([("Fan 2 duty", 50, "%"), ("Fan 2 speed", 0, "rpm"),
                                    ("Fan 3 duty", 50, "%"), ("Fan 3 speed", 1000, "rpm")])
        self.assertEqual(watch.update(stalled), [])
        self.assertEqual(watch.update(stalled), [])
        self.assertEqual(watch.update(stalled), ["fan2"])
        self.assertEqual(watch.update(hub.parse_status(STATUS)), [])  # spinning again: cleared


class Numbers(unittest.TestCase):
    def test_numbers_keep_their_precision(self):
        self.assertEqual(hub.number(1795920123.5), "1795920123.500")
        self.assertEqual(hub.number(56.0), "56")


class BoardState(unittest.TestCase):
    def answer(self, body):
        return mock.patch.object(hub.urllib.request, "urlopen",
                                 return_value=io.BytesIO(json.dumps(body).encode()))

    def test_states(self):
        for value, word in ((0, "ok"), (1, "active"), (3, "warn"), (4, "fail"), (9, "unknown")):
            body = {"data": {"result": [{"value": [0, str(value)]}]}}
            with self.subTest(value=value), self.answer(body):
                self.assertEqual(hub.board_state("http://p"), word)

    def test_no_answer_is_unknown(self):
        with self.answer({"data": {"result": []}}):
            self.assertEqual(hub.board_state("http://p"), "unknown")
        with mock.patch.object(hub.urllib.request, "urlopen", side_effect=OSError("down")):
            self.assertEqual(hub.board_state("http://p"), "unknown")


class Loop(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 1000.0
        self.dev = FakeDevice()

    def make(self, temp=lambda: 40.0, state=lambda: "ok"):
        return hub.Hub(self.dev, temp=temp, state=state, clock=lambda: self.now, wall=lambda: self.now,
                       textfile=self.dir / "bricktop_hub.prom")

    def test_first_step_sets_fans_light_and_writes_metrics(self):
        h = self.make()
        h.step()
        self.assertIn(("speed", "fan2", 35), self.dev.calls)
        self.assertIn(("speed", "fan3", 35), self.dev.calls)
        self.assertEqual([c for c in self.dev.calls if c[0] == "color"], [])  # ok: the show thread draws
        text = (self.dir / "bricktop_hub.prom").read_text()
        self.assertIn('bricktop_hub_fan_rpm{fan="fan2"} 1045', text)
        self.assertNotIn('fan="fan1"', text.split("bricktop_hub_fan_stalled")[0])  # the empty channel
        self.assertIn('bricktop_hub_light_state{state="ok"} 1', text)
        self.assertIn("bricktop_hub_target_duty_percent 35", text)
        self.assertTrue(text.endswith("\n"))
        self.assertIn("bricktop_hub_last_update_timestamp_seconds 1000\n", text)

    def test_unreadable_temperature_is_full_speed(self):
        def broken():
            raise OSError("gone")
        h = self.make(temp=broken)
        h.step()
        self.assertIn(("speed", "fan2", 100), self.dev.calls)
        self.assertNotIn("cpu_temp_celsius", (self.dir / "bricktop_hub.prom").read_text())

    def test_a_stalled_fan_is_full_speed(self):
        self.dev.status = [("Fan 2 duty", 50, "%"), ("Fan 2 speed", 0, "rpm"),
                           ("Fan 3 duty", 50, "%"), ("Fan 3 speed", 1000, "rpm")]
        h = self.make()
        for _ in range(3):
            h.step()
        self.assertEqual(h.duty, 100)
        self.assertIn('bricktop_hub_fan_stalled{fan="fan2"} 1', (self.dir / "bricktop_hub.prom").read_text())

    def test_the_light_changes_only_with_the_state_or_the_refresh(self):
        states = iter(["ok", "ok", "fail"])
        h = self.make(state=lambda: next(states))
        h.step()
        self.now += hub.LIGHT_POLL
        h.step()  # still ok: not set again
        self.now += hub.LIGHT_POLL
        h.step()  # fail
        colours = [c for c in self.dev.calls if c[0] == "color"]
        self.assertEqual([c[2] for c in colours], ["pulse"])  # ok is the show's, fail is set once

    def colour_calls(self):
        return [c for c in self.dev.calls if c[0] == "color"]

    def test_the_show_draws_while_ok_or_active(self):
        for state in sorted(hub.SHOW):
            with self.subTest(state=state):
                self.dev.calls.clear()
                h = self.make(state=lambda: state)
                h.step()
                h.draw()
                (_, _, mode, _, count), = self.colour_calls()
                self.assertEqual((mode, count), ("super-fixed", hub.STRIP_LEDS))

    def test_the_show_matches_the_pironman_nodes_frame(self):
        h = self.make()
        h.step()
        h.draw()
        (_, _, _, sent, _), = self.colour_calls()
        self.assertEqual(sent, hub.neon.to_pixel(hub.neon.frame(self.now, hub.STRIP_LEDS)[0]))

    def test_warn_fail_and_unknown_stop_the_show(self):
        for state in hub.LIGHTS:
            with self.subTest(state=state):
                self.dev.calls.clear()
                h = self.make(state=lambda: state)
                h.step()
                h.draw()  # draws nothing: the state's own colour stays
                self.assertEqual([c[2] for c in self.colour_calls()], [hub.LIGHTS[state][0]])

    def test_every_state_is_either_the_show_or_a_colour(self):
        self.assertEqual(hub.SHOW | set(hub.LIGHTS), set(hub.STATES.values()))
        self.assertFalse(hub.SHOW & set(hub.LIGHTS))

    def test_the_show_thread_draws_until_stopped(self):
        import threading
        h = self.make()
        h.step()
        stop = threading.Event()
        drawn = []
        h.draw = lambda: (drawn.append(1), len(drawn) >= 3 and stop.set())
        h.show(stop)
        self.assertEqual(len(drawn), 3)

    def test_a_failing_frame_backs_off_instead_of_spinning(self):
        h = self.make()
        stop = mock.Mock()
        stop.is_set.side_effect = [False, True]
        def broken():
            raise OSError("hub gone")
        h.draw = broken
        with self.assertLogs("bricktop-hub", "ERROR"):
            h.show(stop)
        stop.wait.assert_called_once_with(5.0)

    def test_the_fans_are_not_resent_when_nothing_changes(self):
        h = self.make()
        h.step()
        sent = len([c for c in self.dev.calls if c[0] == "speed"])
        h.step()
        self.assertEqual(len([c for c in self.dev.calls if c[0] == "speed"]), sent)


if __name__ == "__main__":
    unittest.main()

"""pisugar/pisugar_metrics.py: parsing pisugar-server's answers and the textfile (stdlib unittest; no PiSugar needed)."""

import socket
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pisugar_metrics as metrics

EASTERN = timezone(timedelta(hours=-5))
NOW = datetime(2026, 12, 20, 23, 16, 40, tzinfo=EASTERN)
TORGO = {
    "model": "PiSugar 3",
    "battery": "83.23709",
    "battery_v": "3.8333013",
    "battery_charging": "false",
    "battery_power_plugged": "false",
    "battery_allow_charging": "true",
    "safe_shutdown_level": "5",
    "rtc_time": "2026-12-20T23:16:42.000-05:00",
}


def asker_from(answers: dict[str, str]) -> metrics.Asker:
    def asker(question: str) -> str:
        if question not in answers:
            raise ValueError(f"no answer for {question}")
        return answers[question]

    return asker


def poll(answers: dict[str, str]) -> metrics.Reading:
    return metrics.poll(asker_from(answers), now=lambda: NOW)


class PollTest(unittest.TestCase):
    def test_a_pisugar_3(self):
        reading = poll(TORGO)
        self.assertEqual(reading.model, "PiSugar 3")
        self.assertAlmostEqual(reading.percent, 83.23709)
        self.assertAlmostEqual(reading.volts, 3.8333013)
        self.assertIs(reading.charging, False)
        self.assertIs(reading.plugged, False)
        self.assertIs(reading.charging_allowed, True)
        self.assertEqual(reading.shutdown_percent, 5)
        self.assertEqual(reading.rtc_offset, 2.0)
        self.assertTrue(reading.up)

    def test_an_older_model_without_every_field(self):
        """A PiSugar 2 has no battery_power_plugged: that one's left out."""
        older = {name: value for name, value in TORGO.items() if name != "battery_power_plugged"}
        reading = poll(older)
        self.assertIsNone(reading.plugged)
        self.assertTrue(reading.up)

    def test_nothing_answering(self):
        reading = poll({})
        self.assertFalse(reading.up)
        self.assertEqual(reading, metrics.Reading())

    def test_values_no_battery_can_have(self):
        """"I2C not connected" and the like come back where numbers belong."""
        broken = {**TORGO, "battery": "I2C not connected", "battery_v": "0", "rtc_time": "2000-01-01T00:00:00"}
        reading = poll(broken)
        self.assertIsNone(reading.percent)
        self.assertIsNone(reading.volts)
        self.assertIsNone(reading.rtc_offset)
        self.assertFalse(reading.up)


class RenderTest(unittest.TestCase):
    def test_every_metric(self):
        text = metrics.render(poll(TORGO), 1797826600.4)
        samples = [line for line in text.splitlines() if not line.startswith("#")]
        self.assertEqual(
            samples,
            [
                "pisugar_up 1",
                'pisugar_info{model="PiSugar 3"} 1',
                "pisugar_battery_percent 83.23709",
                "pisugar_battery_volts 3.8333013",
                "pisugar_battery_charging 0",
                "pisugar_power_plugged 0",
                "pisugar_charging_allowed 1",
                "pisugar_safe_shutdown_percent 5",
                "pisugar_rtc_offset_seconds 2",
                "pisugar_last_poll_timestamp_seconds 1797826600",
            ],
        )
        self.assertEqual(text.count("# TYPE"), len(samples))

    def test_down_still_says_so(self):
        text = metrics.render(metrics.Reading(), 1797826600)
        self.assertIn("pisugar_up 0\n", text)
        self.assertNotIn("pisugar_battery_percent", text)
        self.assertIn("pisugar_last_poll_timestamp_seconds", text)

    def test_a_model_label_is_escaped(self):
        text = metrics.render(metrics.Reading(model='Odd "one"'), 0)
        self.assertIn('pisugar_info{model="Odd \\"one\\""} 1', text)


class WriteTest(unittest.TestCase):
    def test_replaces_the_file_whole(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pisugar.prom"
            path.write_text("old\n")
            metrics.write_atomic(path, "new\n")
            self.assertEqual(path.read_text(), "new\n")
            self.assertEqual(sorted(entry.name for entry in Path(folder).iterdir()), ["pisugar.prom"])


class AskTest(unittest.TestCase):
    """Against a real socket standing in for pisugar-server."""

    def serve(self, reply: bytes) -> str:
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def answer_once():
            connection, _ = server.accept()
            with connection:
                connection.recv(64)
                connection.sendall(reply)

        threading.Thread(target=answer_once, daemon=True).start()
        return f"127.0.0.1:{server.getsockname()[1]}"

    def test_the_answer_after_the_colon(self):
        address = self.serve(b"battery: 83.2\n")
        self.assertEqual(metrics.ask("battery", address), "83.2")

    def test_an_answer_to_another_question_is_refused(self):
        address = self.serve(b"Invalid request.\n")
        with self.assertRaises(ValueError):
            metrics.ask("battery", address)


if __name__ == "__main__":
    unittest.main()

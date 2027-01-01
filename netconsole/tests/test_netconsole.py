"""netconsole/netconsole.py: who sends where, and what's journaled (stdlib unittest; no network needed)."""

import unittest
from unittest import mock

import netconsole


class Routing(unittest.TestCase):
    def test_no_node_sends_to_itself(self):
        for node in netconsole.NODES:
            with self.subTest(node=node):
                self.assertNotEqual(netconsole.receiver_of(node), node)
        self.assertEqual(netconsole.receiver_of(netconsole.RECEIVER), netconsole.BACKUP)

    def test_the_modules_parameter(self):
        route, neighbor = {"prefsrc": "10.77.0.24", "dev": "eth0"}, {"lladdr": "02:00:00:00:00:01"}
        expected = "netconsole=6665@10.77.0.24/eth0,6666@10.77.0.23/02:00:00:00:00:01"
        self.assertEqual(netconsole.target(route, neighbor, "10.77.0.23"), expected)

    def test_which_nodes_receive(self):
        for host, code in (("sprawl-worker-3", 0), ("sprawl-control-1", 0), ("sprawl-worker-1", 1), ("elsewhere", 2)):
            with (
                self.subTest(host=host),
                mock.patch.object(netconsole.socket, "gethostname", return_value=host),
                mock.patch("sys.stderr"),
            ):
                self.assertEqual(netconsole.main(["receives"]), code)


class Journal(unittest.TestCase):
    def test_lines_carry_their_senders_name(self):
        payload = b"[12.5] nvme nvme0: I/O timeout\n\n[12.6] bad byte \xff\n"
        first, second = netconsole.journal_lines(payload, "10.77.0.24")
        self.assertEqual(first, "sprawl-worker-2 kernel: [12.5] nvme nvme0: I/O timeout")
        self.assertTrue(second.startswith("sprawl-worker-2 kernel: [12.6] bad byte"))

    def test_strangers_are_ignored(self):
        self.assertEqual(netconsole.journal_lines(b"hello", "10.77.0.99"), [])


if __name__ == "__main__":
    unittest.main()

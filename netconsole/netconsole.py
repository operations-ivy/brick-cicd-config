#!/usr/bin/env python3
"""The k3s nodes' kernel messages, kept on another node (netconsole, UDP).

A node that loses its boot drive can't write down why: its journal is on that
drive. So the kernel itself sends warnings and worse over the wired segment,
with no disk or Kubernetes needed, and the receiving node journals them.
Every node sends to RECEIVER, which sends its own to BACKUP.

    python3 netconsole.py send       # load the kernel's sender, aimed at the receiver
    python3 netconsole.py receive    # print what arrives, for the journal
    python3 netconsole.py receives   # exit 0 if this node is one that receives
"""

import json
import socket
import subprocess
import sys

NODES = {
    "sprawl-control-1": "10.77.0.20",
    "sprawl-worker-1": "10.77.0.22",
    "sprawl-worker-2": "10.77.0.24",
    "sprawl-worker-3": "10.77.0.23",
    "sprawl-worker-4": "10.77.0.25",
}
RECEIVER, BACKUP = "sprawl-worker-3", "sprawl-control-1"
SEND_PORT, RECEIVE_PORT = 6665, 6666
CONSOLE_LEVEL = "5"  # warnings and worse: NVMe timeouts are warnings, and Pi OS's 3 hides them


def receiver_of(node: str) -> str:
    return BACKUP if node == RECEIVER else RECEIVER


def target(route: dict, neighbor: dict, address: str) -> str:
    """The module's parameter: from this address and interface, to that one.
    The kernel has no ARP here, so it needs the receiver's MAC."""
    return f"netconsole={SEND_PORT}@{route['prefsrc']}/{route['dev']},{RECEIVE_PORT}@{address}/{neighbor['lladdr']}"


def ip(*arguments: str) -> dict:
    done = subprocess.run(["ip", "-json", *arguments], check=True, capture_output=True, text=True)
    return next(iter(json.loads(done.stdout)), {})


def send(node: str) -> None:
    address = NODES[receiver_of(node)]
    # Also fills in the neighbor table. No answer fails, and systemd tries again.
    subprocess.run(["ping", "-c", "1", "-W", "2", address], check=True, stdout=subprocess.DEVNULL)
    parameter = target(ip("route", "get", address), ip("neigh", "show", address), address)
    subprocess.run(["dmesg", "--console-level", CONSOLE_LEVEL], check=True)
    subprocess.run(["modprobe", "netconsole", parameter], check=True)
    print(f"sending to {receiver_of(node)}")


def journal_lines(payload: bytes, address: str) -> list[str]:
    """One message as lines under its sender's name; nothing from a stranger."""
    names = {address: node for node, address in NODES.items()}
    if address not in names:
        return []
    return [
        f"{names[address]} kernel: {line}" for line in payload.decode(errors="replace").splitlines() if line.strip()
    ]


def receive(node: str) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.bind((NODES[node], RECEIVE_PORT))
        print(f"listening on {NODES[node]}:{RECEIVE_PORT}", flush=True)
        while True:
            payload, (address, _) = listener.recvfrom(65535)
            for line in journal_lines(payload, address):
                print(line, flush=True)


def main(arguments: list[str]) -> int:
    node = socket.gethostname().partition(".")[0]
    if node not in NODES:
        print(f"netconsole.py: {node} isn't in NODES", file=sys.stderr)
        return 2
    match arguments:
        case ["send"]:
            send(node)
        case ["receive"]:
            receive(node)
        case ["receives"]:
            return 0 if node in (RECEIVER, BACKUP) else 1
        case _:
            print("usage: netconsole.py send | receive | receives", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

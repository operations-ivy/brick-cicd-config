"""Checks on brick9000 itself: sshd, the internet connection, and its own vitals."""

import os
import socket
import subprocess

# Public DNS anycast addresses on three separate networks, all answering on 443.
# If none of them answers, it's the home internet that's down, not one far end.
INTERNET_PROBES = [("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443)]


def sshd_running() -> bool:
    """True if sshd is up, either as a service or socket-activated."""
    try:
        result = subprocess.run(["systemctl", "is-active", "--quiet", "ssh.service"], timeout=5)
        if result.returncode == 0:
            return True
        result = subprocess.run(["systemctl", "is-active", "--quiet", "ssh.socket"], timeout=5)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def start_unit(unit: str) -> bool:
    """Ask systemd for a user unit, without waiting for it; False if it couldn't be asked."""
    try:
        return subprocess.run(["systemctl", "--user", "--no-block", "start", unit], timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def internet_up(probes=INTERNET_PROBES, timeout: float = 2.0) -> bool:
    """True if any probe accepts a TCP connection."""
    for addr in probes:
        try:
            with socket.create_connection(addr, timeout=timeout):
                return True
        except OSError:
            continue
    return False


class LocalVitals:
    """brick9000's own CPU %, memory %, CPU temperature, root disk %, load and uptime.

    Read straight from /proc and /sys, not from Prometheus, so the board shows
    them when the cluster is down. CPU % is measured between calls.
    """

    def __init__(self, name: str):
        self.name = name
        self._cpu = self._cpu_times()

    @staticmethod
    def _cpu_times() -> tuple[int, int]:
        with open("/proc/stat") as f:
            fields = [int(v) for v in f.readline().split()[1:]]
        idle = fields[3] + fields[4]  # idle + iowait
        return idle, sum(fields)

    def read(self) -> dict:
        vitals = {"node": self.name}
        idle, total = self._cpu_times()
        d_idle, d_total = idle - self._cpu[0], total - self._cpu[1]
        self._cpu = (idle, total)
        if d_total > 0:
            vitals["cpu"] = round(100 * (1 - d_idle / d_total), 1)

        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, value = line.split(":", 1)
                mem[key] = int(value.split()[0])
        vitals["mem"] = round(100 * (1 - mem["MemAvailable"] / mem["MemTotal"]), 1)

        try:
            with open("/sys/class/thermal/thermal_zone0/temp") as f:
                vitals["temp"] = round(int(f.read()) / 1000, 1)
        except OSError:
            pass

        st = os.statvfs("/")
        vitals["disk"] = round(100 * (1 - st.f_bavail / st.f_blocks), 1)

        # For the nodes' page, as checks.VITALS_QUERIES gives the cluster's:
        # the 1-minute load as % of the cores, and seconds since boot.
        vitals["load"] = round(100 * os.getloadavg()[0] / (os.cpu_count() or 1), 1)
        with open("/proc/uptime") as f:
            vitals["uptime"] = round(float(f.read().split()[0]), 1)
        return vitals

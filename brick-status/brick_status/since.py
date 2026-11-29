"""How long each anomaly has been there, so the board can say when one has been
left for more than a day (the user, 2026-11-07: "if it stays around for more
than 24h something should indicate that I need to address it").

The keys are the names the board's Anomalies page shows (static/index.html,
findAnomalies): "<group>/<check>" for a check that isn't fine, "<node>/temp"
and "<node>/disk" past their warning levels, "internet", "brick9000/sshd".
First-seen times are kept in a small JSON file, so a restart or a deploy
doesn't reset the clock; an anomaly that clears is forgotten.
"""

import json
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

NOT_FINE = ("fail", "warn", "unknown")
# A Pi's temperature levels; an x86 node brings its own (temp_limits, checks.py).
TEMP_WARN_C = 70  # the page's TMP warning level
TEMP_FAIL_C = 80  # and its failure level
# A temperature warning clears only this far under its warning level, so a
# degree either side of it can't flap it on and off.
TEMP_HYSTERESIS_C = 2
TEMP_CLEAR_C = TEMP_WARN_C - TEMP_HYSTERESIS_C
DISK_WARN_PCT = 85  # and DSK's


def anomaly_keys(summary: dict, vitals: list[dict], host_state: dict, hostname: str) -> set[str]:
    """Every anomaly the board would show now, by the name it shows it under."""
    keys = {f"{group}/{c['name']}" for group, g in (summary.get("groups") or {}).items()
            for c in g.get("checks", []) if c.get("state") in NOT_FINE}
    for n in vitals:
        warn, _clear = temp_limits(n)
        if n.get("temp_warn", (n.get("temp") or 0) >= warn):
            keys.add(f"{n['node']}/temp")
        if (n.get("disk") or 0) >= DISK_WARN_PCT:
            keys.add(f"{n['node']}/disk")
    if host_state.get("internet") is False:
        keys.add("internet")
    if host_state.get("sshd") is False:
        keys.add(f"{hostname}/sshd")
    return keys


def temp_limits(vital: dict) -> tuple[float, float]:
    """A node's temperature warning level and the level it clears below: its own
    "temp_limits" (an x86 node, checks.py) or the Pi's TEMP_WARN_C/TEMP_CLEAR_C."""
    if limits := vital.get("temp_limits"):
        warn, _fail = limits
        return warn, warn - TEMP_HYSTERESIS_C
    return TEMP_WARN_C, TEMP_CLEAR_C


def temp_fail(vital: dict) -> float:
    """A node's temperature failure level: its own (temp_limits) or the Pi's."""
    if limits := vital.get("temp_limits"):
        _warn, fail = limits
        return fail
    return TEMP_FAIL_C


class TempWarnings:
    """Which nodes have a temperature warning: raised at the node's warning
    level, cleared below its clear level (temp_limits). `mark` sets each
    vital's "temp_warn", which the page and `anomaly_keys` read."""

    def __init__(self) -> None:
        self.warm: set[str] = set()

    def mark(self, vitals: list[dict]) -> None:
        for n in vitals:
            node, temp = n["node"], n.get("temp")
            warn, clear = temp_limits(n)
            if temp is None or temp < clear:
                self.warm.discard(node)
            elif temp >= warn:
                self.warm.add(node)
            n["temp_warn"] = node in self.warm


class Since:
    """First-seen times of the anomalies present now, kept in `path`."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        try:
            self.first = {str(k): float(v) for k, v in json.loads(self.path.read_text()).items()}
        except (OSError, ValueError, AttributeError):  # missing, corrupt, or not a dict: start over
            self.first = {}

    def observe(self, keys: set[str], now: float) -> dict[str, float]:
        """Remember when each of `keys` was first seen; forget the rest."""
        first = {k: self.first.get(k, now) for k in keys}
        if first != self.first:
            self.first = first
            self._save()
        return dict(first)

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.first))
            tmp.replace(self.path)
        except OSError as e:
            log.warning("anomaly times not saved", error=str(e))

"""Home Assistant's REST API, read as the board's Board user
(BRICK_STATUS_HA_TOKEN, put in the env file by home-assistant's scripts/setup):
the Ring cameras' batteries when Kafka can't give them (cameras.py)."""

import json
import urllib.request

import structlog

log = structlog.get_logger(__name__)


class HomeAssistant:
    """Entity states from Home Assistant's REST API, as its Board user."""

    def __init__(self, url: str, token: str, timeout: float = 5.0):
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def state(self, entity: str) -> dict | None:
        """The entity's whole state as Home Assistant has it ("state" and
        "attributes"), or None when it can't be asked."""
        if not self.token:
            return None
        request = urllib.request.Request(f"{self.url}/api/states/{entity}",
                                         headers={"Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read() or b"{}")
        except (OSError, ValueError) as e:
            log.warning("state unreadable", entity=entity, error=str(e))
            return None
        return data if isinstance(data, dict) else None

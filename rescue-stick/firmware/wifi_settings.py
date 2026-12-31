"""Before a build: write src/wifi_settings.h (gitignored) from the ESPHome
secrets the other ESP32s use, home-assistant's esphome/secrets.yaml."""

import json
import re
from pathlib import Path

Import("env")  # noqa: F821 - PlatformIO's

SECRETS = Path.home() / "code/home-assistant/esphome/secrets.yaml"
found = dict(re.findall(r"""^(wifi_\w+):\s*["']?(.*?)["']?\s*$""", SECRETS.read_text(), re.MULTILINE))
header = Path(env["PROJECT_DIR"]) / "src/wifi_settings.h"  # noqa: F821
header.touch(mode=0o600)
header.write_text(
    f"#pragma once\n#define WIFI_SSID {json.dumps(found['wifi_ssid'])}\n"
    f"#define WIFI_PASSWORD {json.dumps(found['wifi_password'])}\n")

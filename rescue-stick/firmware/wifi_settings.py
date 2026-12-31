"""Before a build: write src/wifi_settings.h (gitignored) from the ESPHome
secrets the other ESP32s use, home-assistant's esphome/secrets.yaml."""

import json
import re
from pathlib import Path

Import("env")  # noqa: F821 - PlatformIO's

SECRETS = Path.home() / "code/home-assistant/esphome/secrets.yaml"
# Quoted or bare, with or without a trailing comment. Anything else doesn't
# match, and the build stops on a KeyError.
SETTING = r"""^(wifi_\w+):[ \t]*(?:"([^"\\\n]*)"|'([^'\n]*)'|([^\s"'#].*?))(?:[ \t]+#.*)?[ \t]*$"""
found = {name: double or single or bare
         for name, double, single, bare in re.findall(SETTING, SECRETS.read_text(encoding="utf-8"), re.MULTILINE)}
header = Path(env["PROJECT_DIR"]) / "src/wifi_settings.h"  # noqa: F821
header.touch(mode=0o600)
header.write_text(
    f"#pragma once\n#define WIFI_SSID {json.dumps(found['wifi_ssid'], ensure_ascii=False)}\n"
    f"#define WIFI_PASSWORD {json.dumps(found['wifi_password'], ensure_ascii=False)}\n", encoding="utf-8")

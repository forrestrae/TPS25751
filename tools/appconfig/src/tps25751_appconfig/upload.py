"""Upload a config's image through one of the library's example sketches.

`appconfig upload` compiles the image a config built into an example sketch and flashes
the sketch with PlatformIO, from the library root:

- target `tps25751`: `example-load-patch-bundle`, which loads the image into the
  controller's RAM through Patch Burst Mode. For a board without a configuration
  EEPROM, with the controller in PTCH.
- target `eeprom`: `example-eeprom-auto-update`, which at power-up writes the image to
  the configuration EEPROM when the region the controller boots differs from it.

The sketch reads the header named by the TPS25751_PATCH_BUNDLE_HEADER macro, passed in
PLATFORMIO_BUILD_FLAGS, so no file of the library is edited for an upload.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from .config import LIBRARY_ROOT, ConfigError

ENVIRONMENTS = {"tps25751": "example-load-patch-bundle", "eeprom": "example-eeprom-auto-update"}
MACRO = "TPS25751_PATCH_BUNDLE_HEADER"
NO_LED_MACRO = "TPS25751_AUTO_UPDATE_NO_LED"


@dataclass(frozen=True)
class Plan:
    """The PlatformIO runs of one upload: the commands, their directory, and the environment."""
    commands: list[list[str]]
    cwd: Path
    env: dict[str, str]


def build_flag(header: Path) -> str:
    """The flag that names the header, quoted for PlatformIO's flag parser."""
    text = str(header)
    if any(c in text for c in "'\"\\\n"):
        raise ConfigError(f"{header}: the header path has a quote, backslash, or newline, which a build "
                          "flag cannot carry")
    return f"'-D{MACRO}=\"{text}\"'"


def plan(header: Path, target: str, *, port: str | None = None, compile_only: bool = False,
         monitor: bool = False, no_led: bool = False, environ: dict[str, str] | None = None, pio: str | None = None) -> Plan:
    if target not in ENVIRONMENTS:
        raise ConfigError(f"target {target!r} is not one of {', '.join(ENVIRONMENTS)}")
    if no_led and target != "eeprom":
        raise ConfigError("--no-led applies to --target eeprom only; the tps25751 sketch does not use the LED")
    if not header.is_file():
        raise ConfigError(f"{header}: the header does not exist; run appconfig build")
    pio = pio or shutil.which("pio")
    if pio is None:
        raise ConfigError("pio is not on PATH; install PlatformIO Core")
    env = dict(os.environ if environ is None else environ)
    flag = build_flag(header.resolve())
    if no_led:
        flag += f" -D{NO_LED_MACRO}"
    env["PLATFORMIO_BUILD_FLAGS"] = f"{env['PLATFORMIO_BUILD_FLAGS']} {flag}" if env.get(
        "PLATFORMIO_BUILD_FLAGS") else flag
    run = [pio, "run", "-e", ENVIRONMENTS[target]]
    if not compile_only:
        run += ["-t", "upload"]
        if port:
            run += ["--upload-port", port]
    commands = [run]
    if monitor and not compile_only:
        commands.append([pio, "device", "monitor", "-e", ENVIRONMENTS[target]] + (["-p", port] if port else []))
    return Plan(commands, LIBRARY_ROOT, env)

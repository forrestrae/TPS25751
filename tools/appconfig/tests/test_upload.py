"""`appconfig upload`: the PlatformIO runs it plans, faked so no test uploads anything."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tps25751_appconfig import cli, registers as regs, upload
from tps25751_appconfig.config import LIBRARY_ROOT, ConfigError

from test_config import work  # noqa: F401  (the fixture)

pytestmark = pytest.mark.skipif(not regs.DEFAULT_DATA_PATH.exists(), reason="register data checkout missing")


@pytest.fixture
def header(tmp_path) -> Path:
    h = tmp_path / "board_patch_bundle.h"
    h.write_text("#pragma once\n")
    return h


def test_tps25751_target_uploads_load_patch_bundle(header):
    p = upload.plan(header, "tps25751", environ={}, pio="pio")
    assert p.commands == [["pio", "run", "-e", "example-load-patch-bundle", "-t", "upload"]]
    assert p.cwd == LIBRARY_ROOT
    assert p.env["PLATFORMIO_BUILD_FLAGS"] == f"'-DTPS25751_PATCH_BUNDLE_HEADER=\"{header.resolve()}\"'"


def test_eeprom_target_with_port_and_monitor(header):
    p = upload.plan(header, "eeprom", port="/dev/cu.x", monitor=True, environ={}, pio="pio")
    assert p.commands == [
        ["pio", "run", "-e", "example-eeprom-auto-update", "-t", "upload", "--upload-port", "/dev/cu.x"],
        ["pio", "device", "monitor", "-e", "example-eeprom-auto-update", "-p", "/dev/cu.x"]]


def test_no_led_adds_the_macro_for_the_eeprom_target(header):
    p = upload.plan(header, "eeprom", no_led=True, environ={}, pio="pio")
    assert p.env["PLATFORMIO_BUILD_FLAGS"].endswith(" -DTPS25751_AUTO_UPDATE_NO_LED")
    assert "NO_LED" not in upload.plan(header, "eeprom", environ={}, pio="pio").env["PLATFORMIO_BUILD_FLAGS"]


def test_no_led_is_rejected_for_the_tps25751_target(header):
    with pytest.raises(ConfigError, match="--target eeprom only"):
        upload.plan(header, "tps25751", no_led=True, environ={}, pio="pio")


def test_compile_only_does_not_upload_or_monitor(header):
    p = upload.plan(header, "eeprom", compile_only=True, monitor=True, environ={}, pio="pio")
    assert p.commands == [["pio", "run", "-e", "example-eeprom-auto-update"]]


def test_existing_build_flags_are_kept(header):
    p = upload.plan(header, "tps25751", environ={"PLATFORMIO_BUILD_FLAGS": "-DX=1"}, pio="pio")
    assert p.env["PLATFORMIO_BUILD_FLAGS"].startswith("-DX=1 '-DTPS25751_PATCH_BUNDLE_HEADER=")


@pytest.mark.parametrize("name", ["a'b.h", 'a"b.h', "a\\b.h"])
def test_a_header_path_a_flag_cannot_carry_is_rejected(tmp_path, name):
    h = tmp_path / name
    h.write_text("")
    with pytest.raises(ConfigError, match="cannot carry"):
        upload.plan(h, "tps25751", environ={}, pio="pio")


def test_missing_header_and_missing_pio_are_named(tmp_path, header, monkeypatch):
    with pytest.raises(ConfigError, match="appconfig build"):
        upload.plan(tmp_path / "none.h", "tps25751", environ={}, pio="pio")
    monkeypatch.setattr(upload.shutil, "which", lambda name: None)
    with pytest.raises(ConfigError, match="pio is not on PATH"):
        upload.plan(header, "tps25751", environ={})


def test_unknown_target_is_rejected(header):
    with pytest.raises(ConfigError, match="not one of"):
        upload.plan(header, "flash", environ={}, pio="pio")


@pytest.fixture
def runs(monkeypatch):
    """Record the commands cli.cmd_upload runs; each returns the next code in `codes`."""
    calls: list[tuple[list[str], Path, dict]] = []
    codes: list[int] = []
    monkeypatch.setattr(upload.shutil, "which", lambda name: "/bin/pio")

    def fake_run(command, cwd, env, check):
        calls.append((command, cwd, env))
        return subprocess.CompletedProcess(command, codes.pop(0) if codes else 0)
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    return calls, codes


def test_upload_refuses_stale_outputs(work, runs, capsys):  # noqa: F811
    calls, _ = runs
    assert cli.main(["upload", str(work / "board.yaml"), "--target", "tps25751"]) == 1
    assert "appconfig build" in capsys.readouterr().err
    assert calls == []


def test_upload_runs_pio_with_the_built_header(work, runs, capsys):  # noqa: F811
    calls, _ = runs
    config = str(work / "board.yaml")
    assert cli.main(["build", config]) == 0
    assert cli.main(["upload", config, "--target", "eeprom", "--monitor"]) == 0
    assert [c[0][:4] for c in calls] == [["/bin/pio", "run", "-e", "example-eeprom-auto-update"],
                                          ["/bin/pio", "device", "monitor", "-e"]]
    header = (work / "build/board_patch_bundle.h").resolve()
    assert str(header) in calls[0][2]["PLATFORMIO_BUILD_FLAGS"]
    assert "writes the configuration EEPROM" in capsys.readouterr().err


def test_a_failed_upload_stops_before_the_monitor(work, runs):  # noqa: F811
    calls, codes = runs
    config = str(work / "board.yaml")
    cli.main(["build", config])
    codes.append(2)
    assert cli.main(["upload", config, "--target", "tps25751", "--monitor"]) == 1
    assert len(calls) == 1

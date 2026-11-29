"""The `appconfig` commands, on the native fixture image."""

from __future__ import annotations

import pytest

from tps25751_appconfig import cli, registers as regs
from tps25751_appconfig.image import FULL_FLASH_LOW, regions

from test_config import fixture_image, load_yaml, work  # noqa: F401  (the fixture)

pytestmark = pytest.mark.skipif(not regs.DEFAULT_DATA_PATH.exists(), reason="register data checkout missing")


def test_decompile_build_round_trip(work, capsys):  # noqa: F811
    assert cli.main(["build", str(work / "board.yaml")]) == 0
    assert (work / "build/board_lowRegion.bin").read_bytes() == fixture_image()
    full = (work / "build/board_fullFlash.bin").read_bytes()
    assert regions(full)[0][1] == fixture_image()
    assert full[:4] == FULL_FLASH_LOW.to_bytes(4, "little")
    assert "board_lowRegion.bin" in capsys.readouterr().out
    assert (work / "build/board_patch_bundle.h").read_text().startswith("#pragma once")


def test_decompile_from_full_flash_needs_a_base(work, capsys):  # noqa: F811
    cli.main(["build", str(work / "board.yaml")])
    flash = work / "build/board_fullFlash.bin"
    assert cli.main(["decompile", str(flash), "-o", str(work / "x.yaml")]) == 1
    assert "--base" in capsys.readouterr().err
    assert cli.main(["decompile", str(flash), "-o", str(work / "x.yaml"), "--base", "base.bin"]) == 0


def test_check_passes_then_names_the_stale_file(work, capsys):  # noqa: F811
    config = str(work / "board.yaml")
    assert cli.main(["check", config]) == 1  # nothing built yet
    assert "missing" in capsys.readouterr().err
    cli.main(["build", config])
    assert cli.main(["check", config]) == 0
    stale = work / "build/board_fullFlash.bin"
    raw = stale.read_bytes()
    stale.write_bytes(raw[:-1] + bytes([raw[-1] ^ 0xFF]))
    capsys.readouterr()
    assert cli.main(["check", config]) == 1
    err = capsys.readouterr().err
    assert "board_fullFlash.bin" in err and "stale" in err and "lowRegion" not in err


def test_rejected_input_exits_1_and_names_the_file(work, capsys):  # noqa: F811
    bad = work / "bad.yaml"
    bad.write_text("title: x\n")
    assert cli.main(["build", str(bad)]) == 1
    assert "bad.yaml" in capsys.readouterr().err
    assert cli.main(["build", str(work / "missing.yaml")]) == 1


def test_show_marks_locked_fields_and_changes(work, capsys):  # noqa: F811
    assert cli.main(["show", str(work / "board.yaml")]) == 0
    out = capsys.readouterr().out
    assert "firmware" in out and "[locked" in out
    assert cli.main(["show", str(work / "base.bin")]) == 0


def test_diff_lists_a_changed_field_only(work, capsys):  # noqa: F811
    doc = load_yaml(work / "board.yaml")
    key = next(k for k, v in doc["registers"].items() if "fields" in v)
    from test_config import edit

    field = next(f for f in doc["registers"][key]["fields"]
                 if not regs_field_hidden(key, f))
    old = doc["registers"][key]["fields"][field]
    new = "1h" if old == "0h" else "0h"

    def change(d):
        d["registers"][key]["fields"][field] = new
    edited = edit(work / "board.yaml", change)
    assert cli.main(["diff", str(work / "board.yaml"), str(edited)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1 and field in lines[0] and key in lines[0]
    # An image on one side and a config on the other.
    assert cli.main(["diff", str(work / "base.bin"), str(edited)]) == 0
    assert field in capsys.readouterr().out
    assert cli.main(["diff", str(work / "base.bin"), str(work / "board.yaml")]) == 0
    assert capsys.readouterr().out.strip() == "no differences"


def regs_field_hidden(key, field_key) -> bool:
    data = cli.load_data(None)
    return data.register(key).field(field_key).hidden

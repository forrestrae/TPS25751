"""Configs that change another config: `extends`, inheritance, and the overlay of records."""

from __future__ import annotations

from pathlib import Path

import pytest

from tps25751_appconfig import registers as regs
from tps25751_appconfig.config import ConfigError, build, load_config, resolve_records
from tps25751_appconfig.image import AppConfigImage

from test_config import data, fixture_image, work  # noqa: F401  (the fixtures)

pytestmark = pytest.mark.skipif(not regs.DEFAULT_DATA_PATH.exists(), reason="register data checkout missing")

SLEEP = "sleepconfig_sleeptime_1_2"
I2C_ADDR = "i2ccontrollerconfig_extdcdctargetaddr_88_7"  # tool_hidden in 64h
PDO4 = "txsourcecaps_txsourcepdo4_120_32"


def child(directory: Path, name: str, parent: str, registers: str = "", extra: str = "") -> Path:
    """A config that extends `parent`, with `registers` as YAML lines under registers:."""
    path = directory / name
    stem = path.stem
    text = (f"schema_version: 1\ntitle: {stem}\ndevice: TPS25751\nextends: {parent}\n{extra}"
            f"outputs:\n  low_region: build/{stem}_low.bin\n  full_flash: build/{stem}_full.bin\n"
            f"  header: build/{stem}.h\n")
    if registers:
        text += "registers:\n" + registers
    path.write_text(text)
    return path


def sleep_time(low: bytes, data) -> int:  # noqa: F811
    record = AppConfigImage(low).find(0x70)
    return data.register("70h").decode(record.data)[SLEEP]


def test_a_child_with_no_registers_builds_its_parent(work):  # noqa: F811
    path = child(work, "same.yaml", "board.yaml")
    assert build(load_config(path)).low_region == fixture_image()


def test_a_child_changes_one_field_and_inherits_the_rest(work, data):  # noqa: F811
    path = child(work, "sleep.yaml", "board.yaml",
                 f"  70h:\n    name: Sleep Control\n    fields:\n      {SLEEP}: 2h\n")
    low = build(load_config(path)).low_region
    base, out = AppConfigImage(fixture_image()), AppConfigImage(low)
    assert sleep_time(low, data) == 2
    assert [r.address for r in out.records if r.data != base.find(r.address).data] == [0x70]


def test_a_chain_of_three_applies_root_first(work, data):  # noqa: F811
    child(work, "mid.yaml", "board.yaml", f"  70h:\n    name: Sleep Control\n    fields:\n      {SLEEP}: 2h\n")
    leaf = child(work, "leaf.yaml", "mid.yaml", f"  70h:\n    name: Sleep Control\n    fields:\n      {SLEEP}: 3h\n")
    cfg = load_config(leaf)
    assert [c.path.name for c in cfg.chain] == ["board.yaml", "mid.yaml", "leaf.yaml"]
    assert sleep_time(build(cfg).low_region, data) == 3
    _, setters = resolve_records(cfg, data, AppConfigImage(fixture_image()))
    assert setters[(0x70, SLEEP)].path.name == "leaf.yaml"


def test_a_cycle_is_an_error(work):  # noqa: F811
    child(work, "a.yaml", "b.yaml")
    child(work, "b.yaml", "a.yaml")
    with pytest.raises(ConfigError, match="cycle"):
        load_config(work / "a.yaml")


def test_extends_must_name_a_config(work):  # noqa: F811
    path = child(work, "bin.yaml", "base.bin")
    with pytest.raises(ConfigError, match="not a config"):
        load_config(path)


def test_null_drops_a_record_and_needs_one_to_drop(work):  # noqa: F811
    path = child(work, "drop.yaml", "board.yaml", "  70h: null\n")
    assert AppConfigImage(build(load_config(path)).low_region).find(0x70) is None
    again = child(work, "again.yaml", "drop.yaml", "  70h: null\n")
    with pytest.raises(ConfigError, match=r"again.yaml.*has none"):
        build(load_config(again))


def test_a_subfield_keeps_the_inherited_bits_of_the_others(work, data):  # noqa: F811
    path = child(work, "pdo.yaml", "board.yaml",
                 f"  32h:\n    name: Transmit Source Capabilities\n    fields:\n      {PDO4}:\n"
                 "        subfields:\n          txsourcecaps_voltage_130_10: 15.00 V\n")
    register = data.register("32h")
    before = register.decode(AppConfigImage(fixture_image()).find(0x32).data)[PDO4]
    after = register.decode(AppConfigImage(build(load_config(path)).low_region).find(0x32).data)[PDO4]
    assert (after >> 10) & 0x3FF == 300  # 15.00 V in 50 mV
    assert after & ~(0x3FF << 10) == before & ~(0x3FF << 10)


def test_a_hidden_change_in_a_child_needs_unlock_and_names_the_child(work):  # noqa: F811
    entry = "  64h:\n    name: I2C Controller Config\n    fields:\n      " + I2C_ADDR
    bare = child(work, "hidden.yaml", "board.yaml", entry + ": 6Ah\n")
    with pytest.raises(ConfigError, match=rf"hidden.yaml.*{I2C_ADDR} is tool_hidden"):
        build(load_config(bare))
    unlocked = child(work, "unlocked.yaml", "board.yaml",
                     entry + ': {value: 6Ah, unlock: "a test of the lock"}\n')
    assert build(load_config(unlocked)).low_region != fixture_image()


def test_a_child_that_sets_a_hidden_field_back_needs_no_unlock(work):  # noqa: F811
    entry = "  64h:\n    name: I2C Controller Config\n    fields:\n      " + I2C_ADDR
    child(work, "unlocked.yaml", "board.yaml", entry + ': {value: 6Ah, unlock: "a test"}\n')
    back = child(work, "back.yaml", "unlocked.yaml", entry + ": 6Bh\n")
    assert build(load_config(back)).low_region == fixture_image()


def test_a_child_gives_fields_of_a_record_its_parent_gave_as_hex(work, data):  # noqa: F811
    record = AppConfigImage(fixture_image()).find(0x70)
    child(work, "hex.yaml", "board.yaml", f"  70h:\n    name: Sleep Control\n    hex: \"{record.data.hex(' ').upper()}\"\n")
    path = child(work, "fields.yaml", "hex.yaml", f"  70h:\n    name: Sleep Control\n    fields:\n      {SLEEP}: 2h\n")
    assert sleep_time(build(load_config(path)).low_region, data) == 2


def test_a_wrong_register_name_names_the_child(work):  # noqa: F811
    path = child(work, "name.yaml", "board.yaml", f"  70h:\n    name: Sleep\n    fields:\n      {SLEEP}: 2h\n")
    with pytest.raises(ConfigError, match=r"name.yaml: register 70h: name is 'Sleep'"):
        build(load_config(path))


def test_inherited_base_and_firmware_resolve_from_the_root(tmp_path, work):  # noqa: F811
    sub = work / "variants"
    sub.mkdir()
    path = child(sub, "deep.yaml", "../board.yaml")
    cfg = load_config(path)
    assert cfg.inherited("base")[1].path.name == "board.yaml"
    assert build(cfg).low_region == fixture_image()


def test_a_project_in_the_root_needs_ti_project_in_the_child(work):  # noqa: F811
    from test_project import fixture_project, tool_text
    (work / "base_raw.json").write_bytes(tool_text(fixture_project()))
    from tps25751_appconfig import cli
    assert cli.main(["decompile", str(work / "base.bin"), "-o", str(work / "root.yaml"),
                     "--project", "base_raw.json"]) == 0
    missing = child(work, "noproj.yaml", "root.yaml")
    with pytest.raises(ConfigError, match="outputs needs ti_project"):
        build(load_config(missing))
    given = child(work, "proj.yaml", "root.yaml").read_text().replace(
        "  header: build/proj.h\n", "  header: build/proj.h\n  ti_project: build/proj_raw.json\n")
    (work / "proj.yaml").write_text(given)
    assert build(load_config(work / "proj.yaml")).ti_project == (work / "base_raw.json").read_bytes()


# ---- decompile --changes-only and --extends, and resolve ----------------------------------

def sleep_variant(work, data) -> Path:  # noqa: F811
    """The fixture with Sleep Time 2h, as a low-region file."""
    image = AppConfigImage(fixture_image())
    register = data.register("70h")
    values = register.decode(image.find(0x70).data)
    values[SLEEP] = 2
    image.set(0x70, register.encode(values))
    path = work / "sleep.bin"
    path.write_bytes(image.build())
    return path


def test_changes_only_of_the_base_writes_no_registers(work):  # noqa: F811
    from tps25751_appconfig import cli
    out = work / "root.yaml"
    assert cli.main(["decompile", str(work / "base.bin"), "-o", str(out), "--changes-only"]) == 0
    assert "registers: {}" in out.read_text()
    assert build(load_config(out)).low_region == fixture_image()


def test_extends_writes_only_the_changed_field(work, data):  # noqa: F811
    from tps25751_appconfig import cli
    variant = sleep_variant(work, data)
    out = work / "variant.yaml"
    assert cli.main(["decompile", str(variant), "-o", str(out), "--extends", "board.yaml"]) == 0
    text = out.read_text()
    assert "extends: board.yaml" in text and "base:" not in text
    assert text.count("      ") == 1 and f"{SLEEP}: 2h" in text
    assert build(load_config(out)).low_region == variant.read_bytes()


def test_extends_writes_null_for_a_dropped_record(work):  # noqa: F811
    from tps25751_appconfig import cli
    image = AppConfigImage(fixture_image())
    image.remove(0x70)
    dropped = work / "dropped.bin"
    dropped.write_bytes(image.build())
    out = work / "dropped.yaml"
    assert cli.main(["decompile", str(dropped), "-o", str(out), "--extends", "board.yaml"]) == 0
    assert "  70h: null" in out.read_text()
    assert build(load_config(out)).low_region == dropped.read_bytes()


def test_extends_refuses_base_and_project(work, capsys):  # noqa: F811
    from tps25751_appconfig import cli
    assert cli.main(["decompile", str(work / "base.bin"), "-o", str(work / "x.yaml"),
                     "--extends", "board.yaml", "--base", "base.bin"]) == 1
    assert "--extends inherits" in capsys.readouterr().err


def test_resolve_marks_each_field_and_rebuilds_the_image(work, data, capsys):  # noqa: F811
    from tps25751_appconfig import cli
    path = child(work, "sleep.yaml", "board.yaml",
                 f"  70h:\n    name: Sleep Control\n    fields:\n      {SLEEP}: 2h\n")
    capsys.readouterr()
    assert cli.main(["resolve", str(path)]) == 0
    text = capsys.readouterr().out
    line = next(l for l in text.splitlines() if l.strip().startswith(SLEEP))
    assert line.rstrip().endswith("from sleep.yaml")
    assert "from board.yaml" in text or "from base" in text
    (work / "resolved.yaml").write_text(text.replace("build/sleep", "build/resolved"))
    assert build(load_config(work / "resolved.yaml")).low_region == build(load_config(path)).low_region


def test_a_child_gives_base_project_alone_and_inherits_the_image(work):  # noqa: F811
    from test_project import fixture_project, tool_text
    import hashlib
    raw = tool_text(fixture_project())
    (work / "base_raw.json").write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    extra = f"base:\n  project:\n    path: base_raw.json\n    sha256: {sha}\n"
    path = child(work, "proj.yaml", "board.yaml", extra=extra)
    path.write_text(path.read_text().replace("  header: build/proj.h\n",
                                             "  header: build/proj.h\n  ti_project: build/proj_raw.json\n"))
    cfg = load_config(path)
    assert cfg.base_image()[1].path.name == "board.yaml"
    assert cfg.base_entry("project")[1].path.name == "proj.yaml"
    built = build(cfg)
    assert built.low_region == fixture_image() and built.ti_project == raw


def test_a_child_base_path_needs_its_sha256(work):  # noqa: F811
    path = child(work, "half.yaml", "board.yaml", extra="base:\n  path: base.bin\n")
    with pytest.raises(ConfigError, match="sha256"):
        load_config(path)


def test_a_record_new_to_the_image_goes_in_address_order(work):  # noqa: F811
    image = AppConfigImage(fixture_image())
    addresses = [r.address for r in image.records]
    middle = addresses[len(addresses) // 2]
    child(work, "drop.yaml", "board.yaml", f"  {middle:X}h: null\n")
    from tps25751_appconfig import cli
    assert cli.main(["decompile", str(work / "base.bin"), "-o", str(work / "back.yaml"),
                     "--extends", "drop.yaml"]) == 0
    built = AppConfigImage(build(load_config(work / "back.yaml")).low_region)
    assert [r.address for r in built.records] == addresses

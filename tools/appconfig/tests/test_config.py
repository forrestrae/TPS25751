"""The config file: load, validate, build, and every rule that rejects."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from tps25751_appconfig import cli
from tps25751_appconfig import registers as regs
from tps25751_appconfig.config import ConfigError, build, load_config, load_data, load_yaml, output_paths
from tps25751_appconfig.image import AppConfigImage

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "test/test_native/test_TPS25751AppConfigImage/AppConfigFixture.h"
EXAMPLE = ROOT / "tools/appconfig/examples/example.yaml"
# A local board workspace, linked here by the developer and ignored by git (README).
WORKSPACE = ROOT / "tools/appconfig/workspace"

pytestmark = pytest.mark.skipif(not regs.DEFAULT_DATA_PATH.exists(), reason="register data checkout missing")


def fixture_image() -> bytes:
    """The fixture, zero-filled to the end of its 0x600-byte app config area."""
    body = re.search(r"kAppConfigFixture\[\] = \{(.*?)\};", FIXTURE.read_text(), re.S).group(1)
    data = bytes(int(t, 16) for t in re.findall(r"0x([0-9A-Fa-f]{2})", body))
    return data + bytes(0x680 - len(data))


@pytest.fixture(scope="module")
def data():
    return load_data()


@pytest.fixture
def work(tmp_path):
    """A directory holding the fixture as base.bin and its decompiled config, board.yaml."""
    (tmp_path / "base.bin").write_bytes(fixture_image())
    out = tmp_path / "board.yaml"
    assert cli.main(["decompile", str(tmp_path / "base.bin"), "-o", str(out)]) == 0
    return tmp_path


def edit(path: Path, change) -> Path:
    """Load a config as a plain dict, apply `change`, and write it back."""
    doc = load_yaml(path)
    change(doc)
    out = path.with_name("edited.yaml")
    YAML(typ="safe", pure=True).dump(doc, out)
    return out


def a_record_with_hidden_field(work, data):
    doc = load_yaml(work / "board.yaml")
    for key, entry in doc["registers"].items():
        if "fields" in entry:
            register = data.register(key)
            hidden = [f for f in register.fields if f.hidden]
            if hidden:
                return key, hidden[0]
    pytest.skip("the fixture has no record with a tool_hidden field")


def test_decompiled_fixture_rebuilds_the_fixture(work):
    built = build(load_config(work / "board.yaml"))
    assert built.low_region == fixture_image()
    assert built.header.startswith("#pragma once")


def test_decompile_writes_every_record_by_field(work, data):
    doc = load_yaml(work / "board.yaml")
    base = AppConfigImage(fixture_image())
    assert [regs.register_key(r.address) for r in base.records] == list(doc["registers"])
    for key, entry in doc["registers"].items():
        if "fields" in entry:
            assert set(entry["fields"]) == {f.key for f in data.register(key).fields}


def test_a_field_the_file_leaves_out_keeps_the_base_value(work):
    text = (work / "board.yaml").read_text()
    victim = re.search(r"^      ([a-z0-9_]+): .*$", text, re.M)
    (work / "board.yaml").write_text(text.replace(victim.group(0) + "\n", "", 1))
    assert build(load_config(work / "board.yaml")).low_region == fixture_image()


def test_a_record_new_to_the_image_needs_every_field(work):
    first = next(iter(load_yaml(work / "board.yaml")["registers"]))

    def drop(doc):
        doc["registers"][first] = None
    dropped = edit(work / "board.yaml", drop)
    (work / "child.yaml").write_text(
        f"schema_version: 1\ntitle: c\ndevice: TPS25751\nextends: {dropped.name}\n"
        "outputs: {low_region: c.bin, full_flash: cf.bin, header: c.h}\n"
        f"registers:\n  {first}:\n    name: {load_yaml(work / 'board.yaml')['registers'][first]['name']}\n"
        f"    fields:\n      {next(iter(load_yaml(work / 'board.yaml')['registers'][first]['fields']))}: 0h\n")
    with pytest.raises(ConfigError, match=r"child.yaml.*missing"):
        build(load_config(work / "child.yaml"))


def test_unknown_field_key_is_named(work):
    def change(doc):
        key, entry = next((k, v) for k, v in doc["registers"].items() if "fields" in v)
        entry["fields"]["no_such_field_1_1"] = "0h"
    with pytest.raises(ConfigError, match="no_such_field_1_1"):
        build(load_config(edit(work / "board.yaml", change)))


def test_wrong_register_name_is_named(work):
    def change(doc):
        key = next(iter(doc["registers"]))
        doc["registers"][key]["name"] = "Not The Name"
    with pytest.raises(ConfigError, match="Not The Name"):
        build(load_config(edit(work / "board.yaml", change)))


def test_register_not_in_the_data_is_named(work):
    def change(doc):
        doc["registers"]["EEh"] = {"name": "Nothing", "hex": "00"}
    with pytest.raises(ConfigError, match="EEh"):
        build(load_config(edit(work / "board.yaml", change)))


def test_hex_length_mismatch_is_named(work):
    def change(doc):
        key = next(iter(doc["registers"]))
        doc["registers"][key] = {"name": doc["registers"][key]["name"], "hex": "00 00"}
    with pytest.raises(ConfigError, match=r"hex is 2 bytes"):
        build(load_config(edit(work / "board.yaml", change)))


def test_hex_record_equal_to_the_base_builds(work):
    base = AppConfigImage(fixture_image())
    def change(doc):
        key = next(iter(doc["registers"]))
        doc["registers"][key] = {"name": doc["registers"][key]["name"],
                                 "hex": base.records[0].data.hex(" ").upper()}
    assert build(load_config(edit(work / "board.yaml", change))).low_region == fixture_image()


def test_changed_hidden_field_needs_unlock(work, data):
    key, hidden = a_record_with_hidden_field(work, data)
    new = "0h" if work and regs.format_value(hidden, 1) != "0h" else "1h"
    current = load_yaml(work / "board.yaml")["registers"][key]["fields"][hidden.key]
    new = "1h" if current == "0h" else "0h"

    def change(doc):
        doc["registers"][key]["fields"][hidden.key] = new
    with pytest.raises(ConfigError, match=hidden.key) as e:
        build(load_config(edit(work / "board.yaml", change)))
    assert "tool_hidden" in str(e.value) and "unlock" in str(e.value)

    def with_unlock(doc):
        doc["registers"][key]["fields"][hidden.key] = {"value": new, "unlock": "test change"}
    assert build(load_config(edit(work / "board.yaml", with_unlock))).low_region != fixture_image()


def test_base_hash_mismatch_is_an_error_naming_both(work):
    def change(doc):
        doc["base"]["sha256"] = "0" * 64
    with pytest.raises(ConfigError, match="base.sha256") as e:
        build(load_config(edit(work / "board.yaml", change)))
    assert "0" * 64 in str(e.value)


def test_firmware_mismatch_is_an_error(work):
    def change(doc):
        doc["firmware"] = "1h"
    with pytest.raises(ConfigError, match="firmware is 1h"):
        build(load_config(edit(work / "board.yaml", change)))


def test_register_data_mismatch_is_a_warning(work):
    def change(doc):
        doc["register_data"]["sha256"] = "0" * 64
        doc["register_data"]["sources"] = ["OTHER"]
    built = build(load_config(edit(work / "board.yaml", change)))
    assert len(built.warnings) == 2
    assert "0" * 64 in built.warnings[1] and "OTHER" in built.warnings[0]


def test_duplicate_keys_are_rejected(work):
    path = work / "board.yaml"
    path.write_text(path.read_text() + "title: again\n")
    with pytest.raises(ConfigError, match="board.yaml"):
        load_config(path)


def test_schema_violation_names_the_place(work):
    def change(doc):
        key = next(k for k, v in doc["registers"].items() if "fields" in v)
        field = next(iter(doc["registers"][key]["fields"]))
        doc["registers"][key]["fields"][field] = 5
    with pytest.raises(ConfigError, match="schema: at registers/"):
        load_config(edit(work / "board.yaml", change))


def test_a_record_the_file_leaves_out_comes_from_the_base(work):
    def change(doc):
        del doc["registers"][next(iter(doc["registers"]))]
    assert build(load_config(edit(work / "board.yaml", change))).low_region == fixture_image()


def test_null_drops_a_record(work):
    def change(doc):
        doc["registers"][next(iter(doc["registers"]))] = None
    built = build(load_config(edit(work / "board.yaml", change)))
    assert len(AppConfigImage(built.low_region).records) == len(AppConfigImage(fixture_image()).records) - 1


def test_header_fields_keep_defaults_unless_given(work):
    def change(doc):
        key = next(iter(doc["registers"]))
        doc["registers"][key].update({"ports": "3h", "offset": 2, "flags": 1})
    rec = AppConfigImage(build(load_config(edit(work / "board.yaml", change))).low_region).records[0]
    assert (rec.ports, rec.offset, rec.flags) == (3, 2, 1)


def test_example_builds_on_the_fixture(tmp_path, data):
    (tmp_path / "base").mkdir()
    (tmp_path / "base/fixture_lowRegion.bin").write_bytes(fixture_image())
    shutil.copy(EXAMPLE, tmp_path / "example.yaml")
    built = build(load_config(tmp_path / "example.yaml"), data)
    assert built.warnings == []
    base = AppConfigImage(fixture_image())
    out = AppConfigImage(built.low_region)
    assert [r.address for r in out.records] == [r.address for r in base.records]
    changed = [regs.register_key(r.address) for r in out.records if r.data != base.find(r.address).data]
    assert changed == ["32h"]
    pdos = data.register("32h").decode(out.find(0x32).data)
    assert pdos["txsourcecaps_numvalidpdos_0_3"] == 1
    assert pdos["txsourcecaps_txsourcepdo1_24_32"] & 0xFFFFF == 0x12C | (100 << 10)  # 3.00 A, 5.00 V


def workspace_configs() -> list[Path]:
    """The configs in the workspace: a board folder, or a folder of board folders."""
    if not WORKSPACE.is_dir():
        return []
    return sorted([*WORKSPACE.glob("*.yaml"), *WORKSPACE.glob("*/*.yaml")])


@pytest.mark.skipif(not workspace_configs(), reason="no board workspace at tools/appconfig/workspace")
@pytest.mark.parametrize("config", workspace_configs(), ids=lambda p: p.name)
def test_workspace_config_builds_its_outputs(config, data):
    cfg = load_config(config)
    built = build(cfg, data)
    paths = output_paths(cfg)
    for kind, content in built.contents().items():
        if kind != "header":  # the header names the build; the images and the project file must match
            assert content == paths[kind].read_bytes(), kind

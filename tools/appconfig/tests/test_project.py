"""TI's project file (_raw.json): parsing and the build of outputs.ti_project."""

from __future__ import annotations

import dataclasses
import json

import pytest

from tps25751_appconfig import cli, registers as regs
from tps25751_appconfig.config import ConfigError, build, load_config
from tps25751_appconfig.image import AppConfigImage
from tps25751_appconfig.project import ProjectError, build_project, parse_project

from test_config import data, edit, fixture_image, load_yaml, work  # noqa: F401  (the fixtures)

pytestmark = pytest.mark.skipif(not regs.DEFAULT_DATA_PATH.exists(), reason="register data checkout missing")

# The registers TI's tool derives and does not store, as in the 4S_VAPCELL_F60 export.
DERIVED = {0x17, 0x2B, 0x47, 0x55, 0x56, 0x62, 0x64, 0x95}


def fixture_project() -> dict:
    """A project file for the fixture in TI's layout: questionnaire, then the stored records."""
    entries = [{"register": 0x06, "data": [0] * 8}]
    entries += [{"register": r.address, "data": list(r.data)}
                for r in AppConfigImage(fixture_image()).records if r.address not in DERIVED]
    entries.append({"register": 0x98, "data": [0] * 11})
    entries.sort(key=lambda e: e["register"])
    return {"questionnaire": {"device": "TPS25751", "toolBuildVersion": "2.0.2", "answers": [None, 0, 4],
                              "vendorId": "0000", "productId": "0000", "version": "1.0.0.2"},
            "configuration": {"data": {"selected_ace": entries}}}


def tool_text(doc: dict) -> bytes:
    return json.dumps(doc, indent=2).encode()


@pytest.fixture
def proj(work):  # noqa: F811
    """`work` with the fixture's project file and a config, board.yaml, that builds it."""
    (work / "base_raw.json").write_bytes(tool_text(fixture_project()))
    out = work / "board.yaml"
    assert cli.main(["decompile", str(work / "base.bin"), "-o", str(out), "--project", "base_raw.json"]) == 0
    return work


def entries(raw: bytes) -> dict[int, list[int]]:
    return {e["register"]: e["data"] for e in json.loads(raw)["configuration"]["data"]["selected_ace"]}


def test_unchanged_config_writes_the_project_byte_for_byte(proj):
    doc = load_yaml(proj / "board.yaml")
    assert doc["base"]["project"]["path"] == "base_raw.json"
    assert doc["outputs"]["ti_project"] == "build/board_raw.json"
    assert build(load_config(proj / "board.yaml")).ti_project == (proj / "base_raw.json").read_bytes()


def test_a_changed_record_changes_only_its_entry(proj):
    def change(doc):
        doc["registers"]["70h"]["fields"]["sleepconfig_sleeptime_1_2"] = "2h"
    raw = build(load_config(edit(proj / "board.yaml", change))).ti_project
    before, after = entries((proj / "base_raw.json").read_bytes()), entries(raw)
    assert [a for a in before if before[a] != after[a]] == [0x70]
    assert json.loads(raw)["questionnaire"] == fixture_project()["questionnaire"]


def test_a_change_to_a_derived_register_is_an_error(proj, data):
    register = data.register("64h")
    field = next(f for f in register.fields if f.hidden and "reserved" not in f.key)

    def change(doc):
        old = doc["registers"]["64h"]["fields"][field.key]
        value = 1 if old == "0h" else 0
        doc["registers"]["64h"]["fields"][field.key] = {"value": f"{value:X}h", "unlock": "test"}
    with pytest.raises(ConfigError, match=r"64h is not in the project file"):
        build(load_config(edit(proj / "board.yaml", change)))


def test_dropping_a_record_is_an_error(proj):
    for key, text in (("70h", "the configuration drops it; TI's tool would keep it"),
                      ("64h", "derived by TI's tool and the configuration drops it")):
        def change(doc, key=key):
            doc["registers"][key] = None
        with pytest.raises(ConfigError, match=text):
            build(load_config(edit(proj / "board.yaml", change)))


def test_check_names_a_stale_project_file(proj, capsys):
    config = str(proj / "board.yaml")
    assert cli.main(["build", config]) == 0
    (proj / "build/board_raw.json").write_text("{}")
    capsys.readouterr()
    assert cli.main(["check", config]) == 1
    assert "board_raw.json" in capsys.readouterr().err


def test_project_hash_mismatch_is_an_error(proj):
    (proj / "base_raw.json").write_bytes(tool_text(fixture_project()) + b" ")
    with pytest.raises(ConfigError, match="base.project.sha256"):
        build(load_config(proj / "board.yaml"))


def test_decompile_needs_the_project_file(work, capsys):  # noqa: F811
    assert cli.main(["decompile", str(work / "base.bin"), "-o", str(work / "x.yaml"), "--project", "no.json"]) == 1
    assert "--project" in capsys.readouterr().err


@pytest.mark.parametrize("doc, message", [
    ({"questionnaire": {"device": "TPS25750"}, "configuration": {"data": {"selected_ace": []}}}, "TPS25750"),
    ({"questionnaire": {}}, "no questionnaire.device"),
    ({"questionnaire": {"device": "TPS25751"},
      "configuration": {"data": {"selected_ace": [{"register": 1, "data": [256]}]}}}, "byte data"),
    ({"questionnaire": {"device": "TPS25751"},
      "configuration": {"data": {"selected_ace": [{"register": 1, "data": []}] * 2}}}, "listed twice"),
])
def test_parse_rejects_a_malformed_project(doc, message):
    with pytest.raises(ProjectError, match=message):
        parse_project(json.dumps(doc).encode(), "p.json")


def test_parse_rejects_text_that_is_not_json():
    with pytest.raises(ProjectError, match="not JSON"):
        parse_project(b"{", "p.json")


def test_changed_ports_of_a_stored_record_is_an_error():
    base = AppConfigImage(fixture_image())
    built = AppConfigImage(fixture_image())
    built.records[0] = dataclasses.replace(built.records[0], ports=built.records[0].ports ^ 1)
    address = built.records[0].address
    project = fixture_project()
    if address in DERIVED:
        pytest.skip("first record is derived")
    with pytest.raises(ProjectError, match="ports, offset, or flags"):
        build_project(project, base, built, "p")


def test_a_questionnaire_only_project_gets_its_entries_from_the_register_data(work, data):  # noqa: F811
    questionnaire = {"questionnaire": fixture_project()["questionnaire"]}
    (work / "q_raw.json").write_bytes(tool_text(questionnaire))
    out = work / "q.yaml"
    assert cli.main(["decompile", str(work / "base.bin"), "-o", str(out), "--project", "q_raw.json"]) == 0
    raw = build(load_config(out)).ti_project
    doc = json.loads(raw)
    assert doc["questionnaire"] == questionnaire["questionnaire"]
    listed = entries(raw)
    assert [f"{a:X}h" for a in listed] == list(data.project_registers)
    image = AppConfigImage(fixture_image())
    for address, bytes_ in listed.items():
        record = image.find(address)
        expected = list(record.data) if record else [0] * data.register(f"{address:X}h").length
        assert bytes_ == expected, f"{address:02X}h"
    assert not DERIVED & set(listed)

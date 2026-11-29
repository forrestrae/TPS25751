"""The register data: load, decode and encode, value parsing, subfields, and the lock."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from tps25751_appconfig import image, registers
from tps25751_appconfig.registers import RegisterError

HERE = Path(__file__).resolve().parent
EXAMPLE = HERE.parent / "examples" / "4S_VAPCELL_F60.yaml"
SERVER = registers.DEFAULT_DATA_PATH.parents[2]
FIXTURE = SERVER / "tests" / "fixtures" / "tps25751_appconfig_records.json"
BASE_IMAGE = Path("/Users/frae/Development/hardware/microphone-sensor/teensy_mic_sensor/PCB/eeprom/"
                  "4S_VAPCELL_F60/4S_VAPCELL_F60_TPS25751_F8091166_lowRegion.bin")

needs_data = pytest.mark.skipif(not registers.DEFAULT_DATA_PATH.exists(),
                                reason="sibling device-register-mcp-server checkout not found")


@pytest.fixture(scope="module")
def data():
    return registers.load_register_data()


@pytest.fixture(scope="module")
def raw_json():
    return json.loads(registers.DEFAULT_DATA_PATH.read_text())


def load_example():
    y = YAML(typ="safe")
    y.allow_duplicate_keys = False
    return y.load(EXAMPLE.read_text())


pytestmark = needs_data


# ---- loading -------------------------------------------------------------------------

def test_load_exposes_sha_and_sources(data):
    assert len(data.sha256) == 64
    assert data.sources == ["SLVUCR8B", "TOOL_XML_0.8"]
    cfg = load_example()
    assert cfg["register_data"]["sources"] == data.sources
    assert cfg["register_data"]["sha256"] == data.sha256


def test_lookup_by_offset_form_and_record_length(data):
    r = data.register("70h")
    assert (r.name, r.length) == ("Sleep Control", 1)
    assert data.register("98h").length == 11  # record_bytes, not width // 8
    assert data.register("27h").length == 14
    with pytest.raises(RegisterError, match="0x70"):
        data.register("0x70")
    with pytest.raises(RegisterError, match="no field"):
        r.field("nope")


def test_load_rejects_data_that_fails_its_schema(tmp_path):
    bad = tmp_path / "tps25751_registers_extracted.json"
    bad.write_text(json.dumps({"registers": []}))
    with pytest.raises(RegisterError, match="fails"):
        registers.load_register_data(bad, registers.DEFAULT_DATA_PATH.with_name(registers.SCHEMA_NAME))


# ---- decode and encode: the server's reference records ----------------------------------

RECORDS = json.loads(FIXTURE.read_text())["records"] if FIXTURE.exists() else []


def test_fixture_has_26_records():
    assert len(RECORDS) == 26


@pytest.mark.parametrize("record", RECORDS, ids=[r["address"] for r in RECORDS])
def test_record_round_trips_byte_identical(data, record):
    reg = data.register(registers.register_key(int(record["address"][:-1], 16)))
    blob = bytes.fromhex(record["data"])
    values = reg.decode(blob)
    assert set(values) == {f.key for f in reg.fields}
    assert reg.encode(values) == blob
    # every bit belongs to exactly one top-level field
    covered = [0] * reg.width
    for f in reg.fields:
        for b in range(f.lo, f.hi + 1):
            covered[b] += 1
    assert all(c == 1 for c in covered)


def test_decode_matches_library_register_classes(data):
    # 70h: include/TPS25751SleepControl (bit 0 mode allowed, bits 2:1 sleep time); fixture byte 0x03.
    sleep = data.register("70h").decode(b"\x03")
    assert sleep == {"sleepconfig_reserved_3_5": 0, "sleepconfig_sleeptime_1_2": 1,
                     "sleepconfig_sleepmodeallowed_0_1": 1}
    # 27h: the board record 05 09 14 00 1C 03 ...: PP1 config bits 10:8 = 1, PP3 config bits 18:16 = 4.
    g = data.register("27h").decode(bytes.fromhex("050914001c030000000000000000"))
    assert g["globalsystemconfig_pp1config_8_3"] == 1
    assert g["globalsystemconfig_pp3config_16_3"] == 4
    assert g["globalsystemconfig_ppcable1config_0_1"] == 1


def test_field_straddling_the_record_end(data):
    # 98h: width 96 bits, record_bytes 11. RESERVED 95-83 reaches past the record's 88 bits.
    reg = data.register("98h")
    f = reg.fields[0]
    assert (f.lo, f.hi, reg.length) == (83, 95, 11)
    assert reg.decode(b"\x00" * 11)[f.key] == 0
    values = reg.decode(b"\x00" * 11)
    values[f.key] = 0x1F
    assert reg.encode(values)[-1] == 0xF8
    values[f.key] = 0x20
    with pytest.raises(RegisterError, match="past the 11-byte record"):
        reg.encode(values)


def test_register_key_form():
    assert registers.register_key(0x06) == "6h"
    assert registers.register_key(0x70) == "70h"
    assert registers.register_key(0x7A) == "7Ah"


def test_decode_rejects_wrong_length(data):
    with pytest.raises(RegisterError, match="expected 1"):
        data.register("70h").decode(b"\x03\x00")


# ---- the example against the base image ---------------------------------------------------

@pytest.mark.skipif(not BASE_IMAGE.exists(), reason=f"base image {BASE_IMAGE.name} not present")
def test_example_fields_records_encode_to_the_base_image(data):
    cfg = load_example()
    img = image.AppConfigImage(BASE_IMAGE.read_bytes())
    checked = []
    for key, rec in cfg["registers"].items():
        if "fields" not in rec:
            continue
        reg = data.register(key)
        assert rec["name"] == reg.name
        blob, settings = reg.build_record(rec["fields"])
        base = img.find(int(key[:-1], 16))
        assert base is not None and blob == base.data, key
        # locked fields equal the base, so the lock passes for the whole file
        base_values = reg.decode(base.data)
        for k, s in settings.items():
            reg.check_lock(k, s, base_values[k])
        checked.append(key)
    assert checked == ["27h", "32h", "70h", "95h"]


def test_example_quantities_use_the_canonical_formatter(data):
    pdo = data.register("32h")
    max_current = pdo.field("txsourcecaps_txsourcepdo4_120_32").subfields[1]
    assert max_current.key == "txsourcecaps_maximumcurrent_120_10"
    assert registers.format_value(max_current, 0x12C) == "3.00 A"
    volts = {s.key: s for s in pdo.field("txsourcecaps_txsourcepdo4_120_32").subfields}
    assert registers.format_value(volts["txsourcecaps_voltage_130_10"], 0x190) == "20.00 V"
    assert registers.format_value(volts["txsourcecaps_voltage_130_10"], 0xB4) == "9.00 V"
    dc = data.register("95h")
    assert registers.format_value(dc.field("extdcdcparams_ilsbua_64_32"), 0x9C40) == "40000 uA/code"
    assert registers.format_value(dc.field("extdcdcparams_vcode0uv_32_32"), 0x2AB980) == "2800000 uV"
    assert registers.format_value(dc.field("extdcdcparams_icode0ua_96_32"), 0) == "0 uA"


def test_formatter_falls_back_to_hex(data):
    sleep = data.register("70h").field("sleepconfig_sleeptime_1_2")
    assert registers.format_value(sleep, 2) == "2h"  # values table, no unit
    volts = data.register("32h").field("txsourcecaps_txsourcepdo4_120_32").subfields[2]
    assert registers.format_value(volts, 0x3FF) == "3FFh"  # 51.15 V is above the scale's 48 V


def test_formatter_and_parser_agree_for_every_unit_field(data):
    n = 0
    for reg in data.registers.values():
        stack = list(reg.fields)
        while stack:
            f = stack.pop()
            stack.extend(f.subfields)
            if f.scale is None or f.scale.unit is None:
                continue
            for count in {0, 1, f.mask // 3, f.mask}:
                text = registers.format_value(f, count)
                if text.endswith("h"):
                    continue
                assert registers.parse_scalar(text, f, "t") == count, (reg.key, f.key, text)
                n += 1
    assert n > 100


# ---- parsing values -------------------------------------------------------------------------

def test_hex_and_range(data):
    sleep = data.register("70h").field("sleepconfig_sleeptime_1_2")
    assert registers.parse_scalar("2h", sleep, "t") == 2
    assert registers.parse_scalar("02h", sleep, "t") == 2
    with pytest.raises(RegisterError, match=r"sleepconfig_sleeptime_1_2.*does not fit 2 bits"):
        registers.parse_scalar("4h", sleep, "register 70h, field sleepconfig_sleeptime_1_2")
    for bad in ("12", 12, 1.5, None, "0x2", "2H", "3.00"):
        with pytest.raises(RegisterError):
            registers.parse_scalar(bad, sleep, "t")


def test_quantity_accepted(data):
    cur = data.register("32h").field("txsourcecaps_txsourcepdo4_120_32").subfields[1]
    assert registers.parse_scalar("3.00 A", cur, "t") == 0x12C
    assert registers.parse_scalar("3 A", cur, "t") == 0x12C
    assert registers.parse_scalar("0.01 A", cur, "t") == 1


def test_quantity_rejections(data):
    r = data.register("32h")
    cur = r.field("txsourcecaps_txsourcepdo4_120_32").subfields[1]
    with pytest.raises(RegisterError, match="whole number"):
        registers.parse_scalar("3.005 A", cur, "t")
    with pytest.raises(RegisterError, match="unit 'V'"):
        registers.parse_scalar("3.00 V", cur, "t")
    with pytest.raises(RegisterError, match="unit 'a'"):
        registers.parse_scalar("3.00 a", cur, "t")
    with pytest.raises(RegisterError, match="outside"):
        registers.parse_scalar("5.01 A", cur, "t")
    with pytest.raises(RegisterError, match="outside"):
        registers.parse_scalar("-0.01 A", cur, "t")


def test_quantity_on_values_table_field_rejected(data):
    reg = data.register("70h")
    with pytest.raises(RegisterError, match=r"register 70h, field sleepconfig_sleeptime_1_2.*no unit"):
        reg.parse_value(reg.field("sleepconfig_sleeptime_1_2"), "1000 ms")


def test_quantity_on_counter_with_step_but_no_unit_rejected(data):
    n = data.register("32h").field("txsourcecaps_numvalidpdos_0_3")
    assert n.scale is not None and n.scale.unit is None
    with pytest.raises(RegisterError, match="no unit"):
        registers.parse_scalar("4 PDOs", n, "t")


def test_quantity_never_uses_float(data):
    # 0.07 / 0.01 is 7.000000000000001 in float; Decimal gives exactly 7
    cur = data.register("32h").field("txsourcecaps_txsourcepdo4_120_32").subfields[1]
    assert registers.parse_scalar("0.07 A", cur, "t") == 7
    assert registers.parse_scalar("4.99 A", cur, "t") == 499


def test_quantity_count_must_fit_width(data):
    dc = data.register("95h").field("extdcdcparams_vlsbuv_0_32")
    assert registers.parse_scalar("10000 uV/code", dc, "t") == 0x2710
    with pytest.raises(RegisterError, match="does not fit 32 bits"):
        registers.parse_scalar("-5 uV/code", dc, "t")


def test_value_object_and_note(data):
    reg = data.register("70h")
    s = reg.setting(reg.field("sleepconfig_sleeptime_1_2"), {"value": "2h", "note": "n", "unlock": "r"})
    assert (s.value, s.note, s.unlock) == (2, "n", "r")
    with pytest.raises(RegisterError, match="unknown key"):
        reg.setting(reg.field("sleepconfig_sleeptime_1_2"), {"value": "2h", "why": "x"})
    with pytest.raises(RegisterError, match="no value"):
        reg.setting(reg.field("sleepconfig_sleeptime_1_2"), {"note": "x"})


# ---- completeness and records ------------------------------------------------------------

SLEEP = {"sleepconfig_reserved_3_5": "0h", "sleepconfig_sleeptime_1_2": "1h",
         "sleepconfig_sleepmodeallowed_0_1": "1h"}


def test_build_record(data):
    blob, _ = data.register("70h").build_record(SLEEP)
    assert blob == b"\x03"


def test_missing_field_names_register_and_field(data):
    fields = dict(SLEEP)
    del fields["sleepconfig_reserved_3_5"]
    with pytest.raises(RegisterError, match=r"70h.*'sleepconfig_reserved_3_5' is missing"):
        data.register("70h").build_record(fields)


def test_unknown_field_names_register_and_field(data):
    with pytest.raises(RegisterError, match=r"70h.*unknown field 'sleepconfig_bogus'"):
        data.register("70h").build_record({**SLEEP, "sleepconfig_bogus": "0h"})


def test_out_of_range_value_rejected_with_names(data):
    with pytest.raises(RegisterError, match=r"register 70h, field sleepconfig_sleeptime_1_2: '4h'"):
        data.register("70h").build_record({**SLEEP, "sleepconfig_sleeptime_1_2": "4h"})


def test_encode_rejects_out_of_range_and_missing(data):
    reg = data.register("70h")
    values = reg.decode(b"\x03")
    values["sleepconfig_sleeptime_1_2"] = 4
    with pytest.raises(RegisterError, match="does not fit 2 bits"):
        reg.encode(values)
    with pytest.raises(RegisterError, match="missing"):
        reg.encode({})


# ---- subfields ------------------------------------------------------------------------------

PDO4 = "txsourcecaps_txsourcepdo4_120_32"


def test_subfields_compose_and_decode(data):
    reg = data.register("32h")
    f = reg.field(PDO4)
    given = {"subfields": {"txsourcecaps_txsourcepdo4_150_2": "0h",
                           "txsourcecaps_maximumcurrent_120_10": "3.00 A",
                           "txsourcecaps_voltage_130_10": "20.00 V",
                           "txsourcecaps_peakcurrent_140_2": "0h"}}
    s = reg.setting(f, given)
    assert s.value == 0x12C | (0x190 << 10)
    assert registers.decode_subfields(f, s.value) == {
        "txsourcecaps_txsourcepdo4_150_2": 0, "txsourcecaps_maximumcurrent_120_10": 0x12C,
        "txsourcecaps_voltage_130_10": 0x190, "txsourcecaps_peakcurrent_140_2": 0}


def test_uncovered_subfield_bits_are_zero(data):
    reg = data.register("32h")
    s = reg.setting(reg.field(PDO4), {"subfields": {"txsourcecaps_maximumcurrent_120_10": "1.00 A"}})
    assert s.value == 100


def test_subfield_outside_selected_layout_rejected(data):
    reg = data.register("32h")
    # APDO layout selected: the Fixed-only Maximum Current is not in it
    with pytest.raises(RegisterError, match="not in the layout"):
        reg.setting(reg.field(PDO4), {"subfields": {"txsourcecaps_txsourcepdo4_150_2": "1h",
                                                    "txsourcecaps_voltage_130_10": "5.00 V"}})


def test_unknown_subfield_rejected(data):
    reg = data.register("32h")
    with pytest.raises(RegisterError, match="not a subfield"):
        reg.setting(reg.field(PDO4), {"subfields": {"nope": "0h"}})


PDO5 = "txsourcecaps_txsourcepdo5_152_32"


def test_apdo_type_selects_the_spr_avs_layout(data):
    reg = data.register("32h")
    f = reg.field(PDO5)
    # Supply Type 3h (APDO) and APDO Type 2h (SPR AVS): USB PD R3.3 Table 6.15
    assert registers.decode_subfields(f, 0xE004B12C) == {
        "txsourcecaps_txsourcepdo5_182_2": 3, "txsourcecaps_apdotype_180_2": 2,
        "txsourcecaps_maximumcurrentfor15v_20v_152_10": 0x12C,
        "txsourcecaps_maximumcurrentfor9v_15v_162_10": 0x12C, "txsourcecaps_peakcurrent_178_2": 0}
    given = {k: registers.format_value(next(s for s in f.subfields if s.key == k), v)
             for k, v in registers.decode_subfields(f, 0xE004B12C).items()}
    assert reg.setting(f, {"subfields": given}).value == 0xE004B12C


def test_apdo_type_zero_selects_pps_and_not_avs(data):
    reg = data.register("32h")
    f = reg.field(PDO5)
    with pytest.raises(RegisterError, match="not in the layout"):
        reg.setting(f, {"subfields": {"txsourcecaps_txsourcepdo5_182_2": "3h", "txsourcecaps_apdotype_180_2": "0h",
                                      "txsourcecaps_maximumcurrentfor15v_20v_152_10": "12Ch"}})


def test_apdo_type_without_a_layout_leaves_only_the_selectors(data):
    f = data.register("32h").field(PDO5)
    # APDO Type 1h (EPR AVS) has no layout in the data
    count = (3 << 30) | (1 << 28) | 0x12C
    assert set(registers.decode_subfields(f, count)) == {"txsourcecaps_txsourcepdo5_182_2",
                                                         "txsourcecaps_apdotype_180_2"}


def test_overlap_check_with_synthetic_layout():
    a = registers.Field("a", "A", 0, 3, "documented", {}, None, None, ())
    b = registers.Field("b", "B", 2, 5, "documented", {}, None, None, ())
    parent = registers.Field("p", "P", 0, 7, "documented", {}, None, None, (a, b))
    with pytest.raises(RegisterError, match=r"field p.*overlap"):
        registers.compose_subfields(parent, {"a": "1h"}, "field p")


VDO0 = "txidentity_producttypevdo0_104_32"
UFP, DFP = "txidentity_producttypeufp_35_3", "txidentity_producttypedfp_31_3"


def _record_47h(data, **values):
    reg = data.register("47h")
    record = reg.decode(bytes(reg.length))
    record.update(values)
    return reg, record


def test_derived_selector_needs_the_record(data):
    reg = data.register("47h")
    f = reg.field(VDO0)
    with pytest.raises(RegisterError, match="derived from the record's fields"):
        registers.decode_subfields(f, 0)


def test_derived_selector_uses_the_default_when_no_rule_matches(data):
    reg, record = _record_47h(data, **{UFP: 0, DFP: 0})
    f = reg.field(VDO0)
    active = registers.active_subfields(f, {}, "t", record)
    assert active and all(s.variant is None or 3 in s.variant.when for s in active)


def test_derived_selector_rules_that_disagree_are_an_error(data):
    # UFP 1 and DFP 1 match the rules for 0h and 2h; their order is not confirmed
    reg, record = _record_47h(data, **{UFP: 1, DFP: 1})
    with pytest.raises(RegisterError, match="disagree"):
        registers.decode_subfields(reg.field(VDO0), 0, record=record)


def test_derived_selector_rule_reads_decimal_ranges():
    rule = registers.Rule(2, (("f", ((1, 3),)),))
    assert rule.matches({"f": 3}) and not rule.matches({"f": 4})


# ---- the lock --------------------------------------------------------------------------------

def test_hidden_field_changed_needs_unlock(data):
    reg = data.register("27h")
    key = "globalsystemconfig_i2ctimeout_34_3"
    f = reg.field(key)
    assert f.hidden
    base = 7
    reg.check_lock(key, reg.setting(f, "7h"), base)  # unchanged: fine
    with pytest.raises(RegisterError, match=rf"{key} is tool_hidden"):
        reg.check_lock(key, reg.setting(f, "3h"), base)
    with pytest.raises(RegisterError, match="tool_hidden"):
        reg.check_lock(key, reg.setting(f, {"value": "3h", "unlock": "   "}), base)
    reg.check_lock(key, reg.setting(f, {"value": "3h", "unlock": "Shorter I2C timeout for the EC"}), base)


def test_visible_field_change_needs_no_unlock(data):
    reg = data.register("70h")
    key = "sleepconfig_sleeptime_1_2"
    assert not reg.field(key).hidden
    reg.check_lock(key, reg.setting(reg.field(key), "2h"), 1)


def test_hidden_lock_through_a_record(data):
    reg = data.register("95h")
    blob = bytes.fromhex(next(r["data"] for r in RECORDS if r["address"] == "95h"))
    values = {k: registers.format_value(reg.field(k), v) for k, v in reg.decode(blob).items()}
    fields = dict(values)
    fields["extdcdcparams_debouncetime_328_16"] = "2h"
    out, settings = reg.build_record(fields)
    base = reg.decode(blob)
    with pytest.raises(RegisterError, match="debouncetime_328_16 is tool_hidden"):
        for k, s in settings.items():
            reg.check_lock(k, s, base[k])
    fields["extdcdcparams_debouncetime_328_16"] = {"value": "2h", "unlock": "slower debounce"}
    out, settings = reg.build_record(fields)
    for k, s in settings.items():
        reg.check_lock(k, s, base[k])
    assert out != blob


# ---- YAML parsing ---------------------------------------------------------------------------

def test_yaml_duplicate_keys_rejected():
    y = YAML(typ="safe")
    y.allow_duplicate_keys = False
    with pytest.raises(Exception, match="duplicate"):
        y.load("a: 1h\na: 2h\n")

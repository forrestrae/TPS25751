"""TI's firmware template layout: every-device records, a register per port mask, partial records.

TI's file is not in the repository; these tests build images of the same layout from the
native fixture.
"""

from __future__ import annotations

import dataclasses
import hashlib

import pytest

from tps25751_appconfig import cli, registers as regs
from tps25751_appconfig.config import ConfigError, build, load_config
from tps25751_appconfig.image import AppConfigImage, EveryDeviceRecord, Record

from test_config import data, edit, fixture_image, load_yaml, work  # noqa: F401  (the fixtures)

pytestmark = pytest.mark.skipif(not regs.DEFAULT_DATA_PATH.exists(), reason="register data checkout missing")


def template_image(fill: int = 0xFF) -> bytes:
    """The fixture in the template's layout: 70h as an every-device record, 29h also for ports F0h,
    32h cut to its first 15 bytes, no bin table, and `fill` after the block."""
    image = AppConfigImage(fixture_image())
    sleep = image.find(0x70)
    image.records.remove(sleep)
    image.every_device = [EveryDeviceRecord(0x70, 0, sleep.data)]
    port = image.find(0x29)
    image.records.append(dataclasses.replace(port, ports=0xF0))
    pdo = image.find(0x32)
    pdo.data = pdo.data[:15]
    image.bin_table = b""
    head = bytearray(image.header)
    head[0x15] = 0
    head[0x16] = 0
    head[0x19] &= ~0x7C
    image.header = bytes(head)
    image.fill = fill
    return image.build()


def test_the_template_layout_parses_and_rebuilds_byte_for_byte():
    raw = template_image()
    image = AppConfigImage(raw)
    assert image.crc_ok and not image.simple
    assert [(r.address, len(r.data)) for r in image.every_device] == [(0x70, 1)]
    assert [r.ports for r in image.records if r.address == 0x29] == [0x0F, 0xF0]
    assert image.fill == 0xFF and image.build() == raw


def test_the_exports_keep_their_zero_fill():
    image = AppConfigImage(fixture_image())
    assert image.simple and image.fill == 0 and image.build() == fixture_image()


def test_decode_part_returns_the_fields_a_short_record_holds(data):  # noqa: F811
    register = data.register("32h")
    full = register.decode(AppConfigImage(fixture_image()).find(0x32).data)
    part = register.decode_part(AppConfigImage(fixture_image()).find(0x32).data[:15])
    assert part and set(part) < set(full)
    assert all(full[k] == v for k, v in part.items())
    assert all(register.field(k).hi < 15 * 8 for k in part)


def test_a_template_base_is_refused(work):  # noqa: F811
    (work / "base.bin").write_bytes(template_image())

    def change(doc):
        doc["base"]["sha256"] = hashlib.sha256((work / "base.bin").read_bytes()).hexdigest()
    with pytest.raises(ConfigError, match="TI's firmware template"):
        build(load_config(edit(work / "board.yaml", change)))


def test_decompile_refuses_a_template_and_show_and_diff_read_it(work, capsys):  # noqa: F811
    (work / "t.bin").write_bytes(template_image())
    assert cli.main(["decompile", str(work / "t.bin"), "-o", str(work / "t.yaml")]) == 1
    assert "show or diff" in capsys.readouterr().err
    assert cli.main(["show", str(work / "t.bin")]) == 0
    out = capsys.readouterr().out
    assert "1 every-device records" in out and "70h Sleep Control [1 bytes] every device" in out
    assert cli.main(["diff", str(work / "t.bin"), str(work / "base.bin")]) == 0
    out = capsys.readouterr().out
    assert "70h (every device): only in" in out
    assert "29h Port Control (ports F0h): only in" in out
    assert "32h Transmit Source Capabilities: 15 -> 63 bytes" in out


# ---- base.ti_firmware ----------------------------------------------------------------------

def with_code_patch(image: bytes, patch: bytes) -> bytes:
    """`image` with `patch` placed at its code patch pointer and its size word set."""
    at = int.from_bytes(image[8:12], "little")
    out = bytearray(image[:at]) + patch
    out[0x0C:0x10] = len(patch).to_bytes(4, "little")
    return bytes(out)


@pytest.fixture
def patched(work):  # noqa: F811
    """`work` whose base has a code patch, and TI's release file of it as ti.bin."""
    patch = bytes(range(256)) * 4
    base = with_code_patch(fixture_image(), patch)
    (work / "base.bin").write_bytes(base)
    (work / "ti.bin").write_bytes(with_code_patch(template_image(), patch))
    return work


def ti_entry(work, name="ti.bin"):  # noqa: F811
    def change(doc):
        doc["base"]["sha256"] = hashlib.sha256((work / "base.bin").read_bytes()).hexdigest()
        doc["base"]["ti_firmware"] = {"path": name,
                                      "sha256": hashlib.sha256((work / name).read_bytes()).hexdigest()}
    return edit(work / "board.yaml", change)


def test_ti_firmware_with_the_same_code_patch_builds(patched):
    assert build(load_config(ti_entry(patched))).low_region == (patched / "base.bin").read_bytes()


def test_ti_firmware_with_another_code_patch_is_an_error(patched):
    other = bytearray((patched / "ti.bin").read_bytes())
    other[-1] ^= 0xFF
    (patched / "other.bin").write_bytes(bytes(other))
    with pytest.raises(ConfigError, match="code patch differs from other.bin"):
        build(load_config(ti_entry(patched, "other.bin")))


def test_ti_firmware_hash_mismatch_is_an_error(patched):
    path = ti_entry(patched)
    (patched / "ti.bin").write_bytes((patched / "ti.bin").read_bytes() + b"\x00")
    with pytest.raises(ConfigError, match="base.ti_firmware.sha256"):
        build(load_config(path))

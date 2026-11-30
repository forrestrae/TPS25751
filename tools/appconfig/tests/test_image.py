"""The moved image format code, against the fixture the native suite uses."""

from __future__ import annotations

import re
import zlib
from pathlib import Path

import pytest

from tps25751_appconfig.image import AppConfigImage, describe, full_flash, regions, stored_form

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "test/test_native/test_TPS25751AppConfigImage/AppConfigFixture.h"

# Written by TI's tool into the fixture's block; see test_TPS25751AppConfigImage.cpp.
FIXTURE_CRC = 0x06961F6A
SLEEP_05_CRC = 0x7EEB66A8   # after 0x70 = 05; the native suite expects the same value
REMOVE_70_CRC = 0xDD222279  # after removing 0x70


@pytest.fixture(scope="module")
def image() -> bytes:
    """The fixture, zero-filled to the end of its 0x600-byte app config area."""
    body = re.search(r"kAppConfigFixture\[\] = \{(.*?)\};", FIXTURE.read_text(), re.S).group(1)
    data = bytes(int(t, 16) for t in re.findall(r"0x([0-9A-Fa-f]{2})", body))
    return data + bytes(0x680 - len(data))


def test_stored_form_of_the_check_value():
    assert zlib.crc32(b"123456789") == 0xCBF43926
    assert stored_form(0xCBF43926) == 0x9B63D02C


def test_fixture_crc_is_the_tools(image):
    img = AppConfigImage(image)
    assert img.stored_crc == FIXTURE_CRC
    assert img.crc_ok


def test_rebuild_without_edits_is_identical(image):
    assert AppConfigImage(image).build() == image


def test_set_and_remove_match_the_native_suite(image):
    img = AppConfigImage(image)
    img.set(0x70, bytes([0x05]))
    assert AppConfigImage(img.build()).stored_crc == SLEEP_05_CRC
    img = AppConfigImage(image)
    img.remove(0x70)
    assert AppConfigImage(img.build()).stored_crc == REMOVE_70_CRC


def test_set_rejects_bad_length(image):
    with pytest.raises(ValueError):
        AppConfigImage(image).set(0x70, b"")


def test_remove_missing_record_is_rejected(image):
    with pytest.raises(ValueError):
        AppConfigImage(image).remove(0xEE)


def test_rejects_a_foreign_image():
    with pytest.raises(ValueError):
        AppConfigImage(bytes(0x100))


def test_full_flash_round_trips_through_regions(image):
    flash = full_flash(image)
    parts = regions(flash)
    assert [data for _, data in parts] == [image, image]


def test_describe_lists_every_record(image):
    lines = describe("low region", image)
    img = AppConfigImage(image)
    assert len(lines) == 4 + len(img.records)
    assert "ok" in lines[2]


# ---- moved from scripts/tests/test_appconfig_image.py with scripts/appconfig_image.py -------

def test_customer_version_word_is_not_covered(image):
    data = bytearray(image)
    data[0x88] = 0x55
    assert AppConfigImage(bytes(data)).crc_ok
    data[0x8C] ^= 1
    assert not AppConfigImage(bytes(data)).crc_ok


def test_records_of_the_fixture(image):
    img = AppConfigImage(image)
    assert len(img.records) == 22
    assert (img.records[0].address, img.records[-1].address) == (0x16, 0x95)
    assert img.find(0x70).data == b"\x03"
    assert len(img.bin_table) == 314


def test_new_record_goes_in_address_order(image):
    img = AppConfigImage(image)
    img.set(0x06, bytes(range(1, 9)))
    out = AppConfigImage(img.build())
    assert [(r.address, r.ports) for r in out.records[:2]] == [(0x06, 0x0F), (0x16, 0x0F)]


def test_a_block_over_capacity_is_rejected(image):
    img = AppConfigImage(image)
    img.capacity = img.length
    img.set(0x06, b"\x01")
    with pytest.raises(ValueError, match="reserves"):
        img.build()


@pytest.mark.parametrize("at, value, message", [
    (0x80, 2, "version"),
    (0x99, None, "not supported"),
    (0x95, 0x39, "runs into the bin table"),
])
def test_bad_images_are_rejected(image, at, value, message):
    bad = bytearray(image)
    bad[at] = bad[at] | 0x80 if value is None else value
    with pytest.raises(ValueError, match=message):
        AppConfigImage(bytes(bad))
    with pytest.raises(ValueError):
        AppConfigImage(image[:0x40])


def test_full_flash_layout(image):
    ff = full_flash(image)
    assert len(ff) == 0x4400 + len(image)
    assert ff[0:4] == (0x800).to_bytes(4, "little") and ff[0x3FC:0x400] == bytes(4)
    assert ff[0x400:0x404] == (0x4400).to_bytes(4, "little") and ff[0x7FC:0x800] == bytes(4)
    assert ff[4:0x3FC] == b"\xFF" * (0x3FC - 4)
    assert ff[0x800:0x800 + len(image)] == image and ff[0x4400:] == image
    assert ff[0x800 + len(image):0x4400] == b"\xFF" * (0x4400 - 0x800 - len(image))
    assert [name for name, _ in regions(ff)] == ["full flash, low copy at 0x800", "full flash, high copy at 0x4400"]


def test_describe_marks_a_bad_crc(image):
    data = bytearray(image)
    data[0x100] ^= 1
    assert any("MISMATCH" in line for line in describe("low region", bytes(data)))

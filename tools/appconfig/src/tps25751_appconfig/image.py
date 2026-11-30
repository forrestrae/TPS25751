"""The app config block of a TPS25751 patch bundle: parse, edit, rebuild, and the CRCs.

The format and the CRC follow the tool's own code (AppConfigService and
LowRegionService, TI USBCPD Application Customization Tool 2.0.2);
TPS25751AppConfigImage.h documents them and implements the same editor in the
library. CONSTRAINTS.md, App config block, has the background.
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass

HEADER_ID = 0xACE00001
CODE_PATCH_POINTER = 0x08
CODE_PATCH_SIZE = 0x0C
CODE_PATCH_CRC = 0x10
FIRMWARE_VERSION = 0x34
APP_CONFIG_SIZE = 0x44
APP_CONFIG_POINTER = 0x48
MIN_IMAGE_SIZE = 0x4C

FIRST_RECORD = 0x1A
RECORD_HEADER = 4
MAX_RECORD_LENGTH = 64
DEFAULT_PORTS = 0x0F

FULL_FLASH_LOW = 0x0800
FULL_FLASH_HIGH = 0x4400
FULL_FLASH_POINTERS = {0x000: FULL_FLASH_LOW, 0x3FC: 0, 0x400: FULL_FLASH_HIGH, 0x7FC: 0}


def word(data: bytes, at: int) -> int:
    return int.from_bytes(data[at:at + 4], "little")


def stored_form(crc: int) -> int:
    """The tool's stored form of a CRC-32: complemented, then bit-reversed."""
    return int(f"{~crc & 0xFFFFFFFF:032b}"[::-1], 2)


def app_config_crc(block: bytes) -> int:
    """CRC of an app config block as stored at block offset 4 (little-endian word)."""
    return stored_form(zlib.crc32(block[0:4] + block[12:]))


def code_patch_crc(patch: bytes) -> int:
    return stored_form(zlib.crc32(patch))


@dataclass
class Record:
    ports: int
    address: int
    offset: int
    flags: int
    data: bytes

    def encode(self) -> bytes:
        return bytes([self.ports, self.address, self.offset,
                      (self.flags << 6) | (len(self.data) - 1)]) + self.data


@dataclass
class EveryDeviceRecord:
    """A record with no ports byte and no offset: `{register, (flags << 6) | (length - 1), data...}`.

    TI's firmware template (TPS2X7XX_F809.11.66.bin) starts its block with six of them,
    counted at block offset 0x17. The tool's exports have none. The layout was read from
    the template's bytes, which it accounts for to the last byte of the block.
    """
    address: int
    flags: int
    data: bytes

    def encode(self) -> bytes:
        return bytes([self.address, (self.flags << 6) | (len(self.data) - 1)]) + self.data


class AppConfigImage:
    """A low-region image whose app config block is parsed into records.

    `every_device` holds the records without a ports byte, which come first; `records`
    holds the others. TI's template also repeats a register for two port masks (0Fh and
    F0h), so an address can appear in `records` more than once. `simple` says whether the
    image has neither, the form the tool's exports take and the config build accepts.
    """

    def __init__(self, image: bytes):
        if len(image) < MIN_IMAGE_SIZE:
            raise ValueError(f"{len(image)} bytes is shorter than the 0x{MIN_IMAGE_SIZE:X}-byte image header")
        if word(image, 0) != HEADER_ID:
            raise ValueError(f"first word is 0x{word(image, 0):08X}, not Header_ID 0x{HEADER_ID:08X}; "
                             "not a low-region image")
        self.image = bytearray(image)
        self.offset = word(image, APP_CONFIG_POINTER)
        self.capacity = word(image, APP_CONFIG_SIZE)
        if self.offset < MIN_IMAGE_SIZE or self.offset + self.capacity > len(image) or self.capacity < FIRST_RECORD:
            raise ValueError(f"app config at 0x{self.offset:X}, 0x{self.capacity:X} bytes, does not fit the image")
        b = self.image[self.offset:self.offset + self.capacity]
        if b[0] != 1:
            raise ValueError(f"app config header version is {b[0]}, not 1")
        length = int.from_bytes(b[2:4], "little")
        if not FIRST_RECORD <= length <= self.capacity:
            raise ValueError(f"app config length {length} is outside {FIRST_RECORD}..{self.capacity}")
        field = int.from_bytes(b[0x18:0x1A], "little")
        if field & 0x8000 or field & 0x3FF != FIRST_RECORD:
            raise ValueError("app config layout not supported (four-byte ports)")
        self.length = length
        self.stored_crc = word(b, 4)
        self.computed_crc = app_config_crc(bytes(b[:length]))
        bin_length = b[0x15] | (((b[0x19] & 0x7C) >> 2) << 8)
        if bin_length > length - FIRST_RECORD:
            raise ValueError("bin table longer than the block")
        tail = set(b[length:])
        self.fill = tail.pop() if len(tail) == 1 else 0  # the exports pad with 00, TI's template with FF
        self.header = bytes(b[:FIRST_RECORD])
        self.bin_table = bytes(b[length - bin_length:length])
        self.records: list[Record] = []
        self.every_device: list[EveryDeviceRecord] = []
        at, end = FIRST_RECORD, length - bin_length
        for _ in range(b[0x17]):
            if end - at < 2:
                raise ValueError(f"every-device record at block offset 0x{at:X} runs into the bin table")
            n = (b[at + 1] & 0x3F) + 1
            if end - at - 2 < n:
                raise ValueError(f"every-device record 0x{b[at]:02X} at block offset 0x{at:X} runs into the "
                                 "bin table")
            self.every_device.append(EveryDeviceRecord(b[at], b[at + 1] >> 6, bytes(b[at + 2:at + 2 + n])))
            at += 2 + n
        while at < end:
            if end - at < RECORD_HEADER:
                raise ValueError(f"record header at block offset 0x{at:X} runs into the bin table")
            n = (b[at + 3] & 0x3F) + 1
            if end - at - RECORD_HEADER < n:
                raise ValueError(f"record 0x{b[at + 1]:02X} at block offset 0x{at:X} runs into the bin table")
            self.records.append(Record(b[at], b[at + 1], b[at + 2], b[at + 3] >> 6,
                                       bytes(b[at + RECORD_HEADER:at + RECORD_HEADER + n])))
            at += RECORD_HEADER + n

    @property
    def simple(self) -> bool:
        """No every-device record and no register listed twice."""
        addresses = [r.address for r in self.records]
        return not self.every_device and len(addresses) == len(set(addresses))

    @property
    def crc_ok(self) -> bool:
        return self.stored_crc == self.computed_crc

    def find(self, address: int) -> Record | None:
        return next((r for r in self.records if r.address == address), None)

    def set(self, address: int, data: bytes) -> None:
        if not 1 <= len(data) <= MAX_RECORD_LENGTH:
            raise ValueError(f"record 0x{address:02X}: {len(data)} data bytes, not 1 to {MAX_RECORD_LENGTH}")
        existing = self.find(address)
        if existing is not None:
            existing.data = data
            return
        ports = self.records[0].ports if self.records else DEFAULT_PORTS
        index = next((i for i, r in enumerate(self.records) if r.address > address), len(self.records))
        self.records.insert(index, Record(ports, address, 0, 0, data))

    def remove(self, address: int) -> None:
        existing = self.find(address)
        if existing is None:
            raise ValueError(f"no record for register 0x{address:02X}")
        self.records.remove(existing)

    def build(self) -> bytes:
        """The image with the block rebuilt from the records; length and CRC rewritten."""
        block = bytearray(self.header) + b"".join(r.encode() for r in self.every_device) \
            + b"".join(r.encode() for r in self.records) + self.bin_table
        block[0x17] = len(self.every_device)
        if len(block) > self.capacity:
            raise ValueError(f"app config would be {len(block)} bytes; the image reserves {self.capacity}")
        block[2:4] = len(block).to_bytes(2, "little")
        block[4:8] = app_config_crc(bytes(block)).to_bytes(4, "little")
        out = bytearray(self.image)
        out[self.offset:self.offset + self.capacity] = bytes(block) + bytes([self.fill]) * (self.capacity - len(block))
        return bytes(out)


def full_flash(low: bytes) -> bytes:
    """The full-flash image the tool exports for a low region."""
    if len(low) > FULL_FLASH_HIGH - FULL_FLASH_LOW:
        raise ValueError(f"{len(low)} bytes does not fit one 0x{FULL_FLASH_HIGH - FULL_FLASH_LOW:X}-byte region")
    out = bytearray(b"\xFF" * (FULL_FLASH_HIGH + len(low)))
    for at, value in FULL_FLASH_POINTERS.items():
        out[at:at + 4] = value.to_bytes(4, "little")
    out[FULL_FLASH_LOW:FULL_FLASH_LOW + len(low)] = low
    out[FULL_FLASH_HIGH:] = low
    return bytes(out)


def regions(data: bytes) -> list[tuple[str, bytes]]:
    """The low-region images in a file: the file itself, or both regions of a full-flash image."""
    if word(data, 0) == HEADER_ID:
        return [("low region", data)]
    if len(data) > FULL_FLASH_HIGH and word(data, 0) == FULL_FLASH_LOW and word(data, 0x400) == FULL_FLASH_HIGH:
        size = len(data) - FULL_FLASH_HIGH
        return [("full flash, low copy at 0x800", data[FULL_FLASH_LOW:FULL_FLASH_LOW + size]),
                ("full flash, high copy at 0x4400", data[FULL_FLASH_HIGH:])]
    raise ValueError("neither a low-region image (Header_ID at 0) nor a full-flash image (pointers 0x800, 0x4400)")


def describe(name: str, data: bytes) -> list[str]:
    img = AppConfigImage(data)
    lines = [f"{name}: firmware 0x{word(data, FIRMWARE_VERSION):08X}"]
    ptr, size, crc = word(data, CODE_PATCH_POINTER), word(data, CODE_PATCH_SIZE), word(data, CODE_PATCH_CRC)
    if ptr + size <= len(data):
        ok = "ok" if code_patch_crc(data[ptr:ptr + size]) == crc else "MISMATCH"
        lines.append(f"  code patch 0x{ptr:X}+0x{size:X}, CRC 0x{crc:08X} {ok}")
    else:
        lines.append(f"  code patch 0x{ptr:X}+0x{size:X} is outside the file")
    crc = "ok" if img.crc_ok else f"MISMATCH (computed 0x{img.computed_crc:08X})"
    lines.append(f"  app config 0x{img.offset:X}, {img.length} of 0x{img.capacity:X} bytes, "
                 f"CRC 0x{img.stored_crc:08X} {crc}")
    lines.append(f"  {len(img.records)} records, {len(img.every_device)} every-device records, "
                 f"bin table {len(img.bin_table)} bytes")
    for r in img.every_device:
        lines.append(f"    0x{r.address:02X} [{len(r.data):2}] {r.data.hex(' ')}  every device"
                     + (f", flags {r.flags}" if r.flags else ""))
    for r in img.records:
        extra = "" if (r.ports, r.offset, r.flags) == (DEFAULT_PORTS, 0, 0) else \
            f"  ports 0x{r.ports:02X} offset {r.offset} flags {r.flags}"
        lines.append(f"    0x{r.address:02X} [{len(r.data):2}] {r.data.hex(' ')}{extra}")
    return lines

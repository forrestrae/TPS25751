#!/usr/bin/env python3
"""Show and edit the app config block of a TPS25751 patch bundle.

Usage:
  scripts/appconfig_image.py show <lowRegion.bin | fullFlash.bin>
  scripts/appconfig_image.py edit <lowRegion.bin> -o <out_lowRegion.bin>
                                  [--set REG=HEX]... [--remove REG]...
                                  [--full-flash <out_fullFlash.bin>]
  scripts/appconfig_image.py full-flash <lowRegion.bin> -o <out_fullFlash.bin>

The input is a low-region binary from TI's USBCPD Application Customization
Tool. Its app config block holds one record per register the controller loads
at boot. `edit` replaces a record's data (or adds the record) with --set and
drops it with --remove, then rewrites the block length and CRC; the firmware
patch is not touched. The data of --set is the register's bytes as an I2C read
returns them after the length byte, in hex, for example `--set 0x70=05`.

`full-flash` builds the image for a blank 32 KB EEPROM: region pointers at
0x000 and 0x400, and the low region at 0x800 and again at 0x4400, as the tool
exports it.

The format and the CRC follow the tool's own code (AppConfigService and
LowRegionService, tool version 2.0.2); TPS25751AppConfigImage.h documents them
and implements the same editor in the library. CONSTRAINTS.md, App config
block, has the background.

Exits 0 on success, 1 on a rejected input or argument.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# The format code lives in tools/appconfig; this script is the original command line over it.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools" / "appconfig" / "src"))

from tps25751_appconfig.image import (  # noqa: E402,F401
    AppConfigImage, Record, app_config_crc, code_patch_crc, describe, full_flash, regions, stored_form, word,
)


def parse_address(text: str) -> int:
    value = int(text, 0)
    if not 0 <= value <= 0xFF:
        raise ValueError(f"register {text} is not 0x00 to 0xFF")
    return value


def parse_set(text: str) -> tuple[int, bytes]:
    if "=" not in text:
        raise ValueError(f"--set {text}: expected REG=HEX")
    reg, hexdata = text.split("=", 1)
    try:
        data = bytes.fromhex(hexdata.replace(":", " "))
    except ValueError:
        raise ValueError(f"--set {text}: data is not hex") from None
    return parse_address(reg), data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Show and edit the app config block of a TPS25751 patch bundle.")
    sub = parser.add_subparsers(dest="command", required=True)
    show = sub.add_parser("show", help="print the header, the CRCs, and every record")
    show.add_argument("input", type=Path)
    edit = sub.add_parser("edit", help="change records and write a new low region")
    edit.add_argument("input", type=Path)
    edit.add_argument("-o", "--output", type=Path, required=True)
    edit.add_argument("--set", action="append", default=[], metavar="REG=HEX")
    edit.add_argument("--remove", action="append", default=[], metavar="REG")
    edit.add_argument("--full-flash", type=Path)
    ff = sub.add_parser("full-flash", help="build the full-flash image of a low region")
    ff.add_argument("input", type=Path)
    ff.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        data = args.input.read_bytes()
    except OSError as error:
        print(f"appconfig_image: cannot read {args.input}: {error.strerror}", file=sys.stderr)
        return 1

    try:
        if args.command == "show":
            ok = True
            for name, region in regions(data):
                print("\n".join(describe(name, region)))
                ok = ok and AppConfigImage(region).crc_ok
            return 0 if ok else 1

        img = AppConfigImage(data)
        if not img.crc_ok:
            raise ValueError(f"stored CRC 0x{img.stored_crc:08X} is not the block's CRC 0x{img.computed_crc:08X}; "
                             "refusing to re-seal a damaged image")
        if args.command == "edit":
            for text in args.remove:
                img.remove(parse_address(text))
            for text in args.set:
                img.set(*parse_set(text))
        out = img.build()
        outputs = [(args.output, out if args.command == "edit" else full_flash(out))]
        if args.command == "edit" and args.full_flash is not None:
            outputs.append((args.full_flash, full_flash(out)))
    except ValueError as error:
        print(f"appconfig_image: {args.input.name}: {error}", file=sys.stderr)
        return 1

    for path, content in outputs:
        try:
            path.write_bytes(content)
        except OSError as error:
            print(f"appconfig_image: cannot write {path}: {error.strerror}", file=sys.stderr)
            return 1
        print(f"appconfig_image: wrote {path} ({len(content)} bytes)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

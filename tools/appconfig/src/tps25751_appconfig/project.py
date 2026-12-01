"""TI's project file, the `_raw.json` that TI's USBCPD Application Customization Tool exports.

The file holds the tool's questionnaire answers and, under
`configuration.data.selected_ace`, one entry per register the tool reads back: the
register address and the record bytes, the same bytes as the image's app config record.
The tool derives the tool_hidden registers (17h, 2Bh, 47h, 55h, 56h, 62h, 64h, 95h in the
4S_VAPCELL_F60 export) and does not store them, and it stores some registers the image
does not hold (06h, 7Ah, 7Eh, 98h).

A build writes the base's project file again with the configuration's records. The
questionnaire and the entries the configuration does not give are copied unchanged.

A project file can hold the questionnaire alone, as TI's tool saves one before any
register is set. The build then writes `selected_ace` itself: one entry per register the
register data marks as a tool CONFIG register it does not hide, in address order, with
the record's bytes, or zeros for a register the image does not hold. For the
4S_VAPCELL_F60 exports that gives TI's own list (06h, 16h, 27h, 28h, 29h, 32h, 33h, 37h,
42h, 5Ch, 70h, 77h, 78h, 7Ah, 7Bh, 7Dh, 7Eh, 98h) byte for byte. A
change the file cannot carry is an error: a record outside `selected_ace` that differs
from the base, which TI's tool would derive again, or a record the configuration drops.
The output is the tool's own layout, two-space JSON with no final newline, so a
configuration that equals its base writes the project file byte for byte.
"""

from __future__ import annotations

import copy
import json

from .image import AppConfigImage, Record


class ProjectError(ValueError):
    """A project file the tool cannot read, or a change it cannot carry."""


def parse_project(raw: bytes, name: str) -> dict:
    """The project file as JSON, with the shape this module relies on checked."""
    try:
        doc = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ProjectError(f"{name}: not JSON: {e}") from e
    try:
        device = doc["questionnaire"]["device"]
    except (KeyError, TypeError):
        raise ProjectError(f"{name}: no questionnaire.device") from None
    if "configuration" not in doc:
        if device != "TPS25751":
            raise ProjectError(f"{name}: the project is for {device}, not TPS25751")
        return doc
    try:
        entries = doc["configuration"]["data"]["selected_ace"]
    except (KeyError, TypeError):
        raise ProjectError(f"{name}: no configuration.data.selected_ace") from None
    if device != "TPS25751":
        raise ProjectError(f"{name}: the project is for {device}, not TPS25751")
    if not isinstance(entries, list):
        raise ProjectError(f"{name}: selected_ace is not a list")
    seen = set()
    for e in entries:
        ok = (isinstance(e, dict) and isinstance(e.get("register"), int) and isinstance(e.get("data"), list)
              and all(isinstance(b, int) and 0 <= b <= 255 for b in e["data"]))
        if not ok:
            raise ProjectError(f"{name}: a selected_ace entry is not {{register, data}} with byte data")
        if e["register"] in seen:
            raise ProjectError(f"{name}: register {e['register']:X}h is listed twice in selected_ace")
        seen.add(e["register"])
    return doc


def _same_header(a: Record, b: Record) -> bool:
    return (a.ports, a.offset, a.flags) == (b.ports, b.offset, b.flags)


def build_project(project: dict, base: AppConfigImage, built: AppConfigImage, name: str,
                  registers: tuple[tuple[int, int], ...] = ()) -> bytes:
    """The project file with the records of `built`; `base` is the image the project belongs to.

    `registers` is the (address, length) of each register a questionnaire-only project
    lists; the entries are made from them.
    """
    out = copy.deepcopy(project)
    if "configuration" not in out:
        if not registers:
            raise ProjectError(f"{name}: the project file has no configuration, and no register list to "
                               "write one from")
        out["configuration"] = {"data": {"selected_ace": [{"register": a, "data": [0] * n} for a, n in registers]}}
    base_records = {r.address: r for r in base.records}
    built_records = {r.address: r for r in built.records}
    entries = out["configuration"]["data"]["selected_ace"]
    carried = {e["register"] for e in entries}
    for e in entries:
        address = e["register"]
        record = built_records.get(address)
        if record is None:
            if address in base_records:
                raise ProjectError(f"{name}: register {address:X}h is in the project file and the "
                                   "configuration drops it; TI's tool would keep it")
            continue
        base_record = base_records.get(address)
        if base_record is not None and not _same_header(record, base_record):
            raise ProjectError(f"{name}: register {address:X}h changes ports, offset, or flags, which the "
                               "project file does not hold")
        e["data"] = list(record.data)
    for address, record in built_records.items():
        if address in carried:
            continue
        base_record = base_records.get(address)
        if base_record is None or base_record.data != record.data or not _same_header(record, base_record):
            raise ProjectError(f"{name}: register {address:X}h is not in the project file, because TI's tool "
                               "derives it, and the configuration changes it from the base; the project "
                               "file cannot carry that change")
    for address in base_records:
        if address not in built_records and address not in carried:
            raise ProjectError(f"{name}: register {address:X}h is derived by TI's tool and the configuration "
                               "drops it; the project file cannot carry that change")
    return json.dumps(out, indent=2).encode()

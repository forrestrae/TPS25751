"""Register data for the app config tool: load, decode, encode, parse values, lock.

The definitions come only from the merged register data of device-register-mcp-server
(`tps25751_registers_extracted.json`), checked against that server's own JSON Schema
before use. Registers are keyed by the data's offset form (`70h`), fields by `key`.
Record bytes are little-endian, bit 0 first, as in the server's acceptance test
(tests/test_appconfig_records.py) and TPS25751Register::extractBits*().

A field value in a config file has three forms (ADR-017): a count in hex (`12Ch`), a
quantity (`3.00 A`) on a field whose scale has a unit, or an object `{value, note,
unlock}`. A field with subfields may also be given as `{subfields: {...}, note}`.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field as dc_field
from decimal import Decimal, InvalidOperation
from pathlib import Path

import jsonschema

DATA_NAME = "tps25751_registers_extracted.json"
SCHEMA_NAME = "TPS25751-register-schema.json"
LIBRARY_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_DATA_PATH = LIBRARY_ROOT.parent / "device-register-mcp-server" / "devices" / "tps25751" / DATA_NAME

HEX_RE = re.compile(r"^[0-9A-F]+h$")
QUANTITY_RE = re.compile(r"^(-?[0-9]+(?:\.[0-9]+)?) ([A-Za-z%/]+)$")


class RegisterError(ValueError):
    """A value, field, or record that the register data does not allow."""


def register_key(address: int) -> str:
    """The data's offset form of a register address: 0x70 is `70h`, 0x06 is `6h`."""
    return f"{address:X}h"


def _span(bit_field: str) -> tuple[int, int]:
    hi, lo = bit_field.split("-")
    return int(lo), int(hi)


def _hex(text: str) -> int:
    return int(text[:-1], 16)


@dataclass(frozen=True)
class Scale:
    min: Decimal
    max: Decimal
    step: Decimal | None
    unit: str | None


@dataclass(frozen=True)
class Rule:
    """One `derived_from` rule: `value` when every (field, ranges) holds, ranges inclusive."""
    value: int
    when: tuple[tuple[str, tuple[tuple[int, int], ...]], ...]

    def matches(self, record: dict[str, int]) -> bool:
        return all(any(lo <= record[key] <= hi for lo, hi in ranges) for key, ranges in self.when)


@dataclass(frozen=True)
class Variant:
    selector: str
    when: tuple[int, ...]
    also: tuple[tuple[str, tuple[int, ...]], ...] = ()
    derived: tuple[Rule, ...] | None = None
    default: int | None = None


@dataclass(frozen=True)
class Field:
    key: str
    name: str
    lo: int
    hi: int
    exposure: str
    values: dict[int, str]
    scale: Scale | None
    variant: Variant | None
    subfields: tuple["Field", ...]

    @property
    def width(self) -> int:
        return self.hi - self.lo + 1

    @property
    def mask(self) -> int:
        return (1 << self.width) - 1

    @property
    def hidden(self) -> bool:
        return self.exposure == "tool_hidden"


@dataclass(frozen=True)
class FieldSetting:
    """A configured field: its count, and the note and unlock reason that came with it."""
    value: int
    note: str | None = None
    unlock: str | None = None


@dataclass(frozen=True)
class Register:
    key: str
    name: str
    width: int
    length: int
    fields: tuple[Field, ...]
    by_key: dict[str, Field] = dc_field(repr=False, compare=False, default_factory=dict)

    def field(self, key: str) -> Field:
        try:
            return self.by_key[key]
        except KeyError:
            raise RegisterError(f"register {self.key} {self.name}: no field {key!r}") from None

    # ---- bytes <-> values --------------------------------------------------------

    def decode(self, data: bytes) -> dict[str, int]:
        """The value of every top-level field of a record."""
        if len(data) != self.length:
            raise RegisterError(f"register {self.key}: record is {len(data)} bytes, expected {self.length}")
        word = int.from_bytes(data, "little")
        return {f.key: (word >> f.lo) & f.mask for f in self.fields}

    def decode_part(self, data: bytes, offset: int = 0) -> dict[str, int]:
        """The top-level fields wholly inside a record that holds `data` from byte `offset`.

        TI's firmware template writes records shorter than the register, such as the first
        15 of 63 bytes of 32h; the fields past the end are not in the record.
        """
        lo, hi = 8 * offset, 8 * (offset + len(data))
        word = int.from_bytes(data, "little") << lo
        return {f.key: (word >> f.lo) & f.mask for f in self.fields if lo <= f.lo and f.hi < hi}

    def encode(self, values: dict[str, int]) -> bytes:
        """A record from one value per top-level field; every field must be present."""
        self.check_complete(values)
        word = 0
        for f in self.fields:
            v = values[f.key]
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= f.mask:
                raise RegisterError(f"register {self.key}, field {f.key}: {v!r} does not fit {f.width} bits")
            if (v << f.lo) >> (8 * self.length):
                raise RegisterError(f"register {self.key}, field {f.key}: {v:X}h has bits past the "
                                    f"{self.length}-byte record")
            word |= v << f.lo
        return word.to_bytes(self.length, "little")

    def check_known(self, keys) -> None:
        """No key that is not a top-level field of this register."""
        unknown = sorted(set(keys) - self.by_key.keys())
        if unknown:
            raise RegisterError(f"register {self.key} {self.name}: unknown field {unknown[0]!r}"
                                + (f" (and {len(unknown) - 1} more)" if len(unknown) > 1 else ""))

    def overlay(self, values: dict[str, int], fields: dict) -> tuple[dict[str, int], dict[str, "FieldSetting"]]:
        """`values` with the given fields applied; returns the new values and the settings.

        Plain values apply first, so a layout whose selector is derived from them is chosen
        from the result. A field given by subfields keeps the bits of the subfields it
        does not list.
        """
        self.check_known(fields)
        out = dict(values)

        def by_subfields(f: Field) -> bool:
            return isinstance(fields[f.key], dict) and "subfields" in fields[f.key]

        given = [f for f in self.fields if f.key in fields]
        settings: dict[str, FieldSetting] = {}
        for f in given:
            if not by_subfields(f):
                settings[f.key] = self.setting(f, fields[f.key])
                out[f.key] = settings[f.key].value
        for f in given:
            if by_subfields(f):
                settings[f.key] = self.setting(f, fields[f.key], out, parent=out[f.key])
                out[f.key] = settings[f.key].value
        return out, settings

    def check_complete(self, keys) -> None:
        """Every top-level field present (RESERVED and tool_hidden included), no unknown key."""
        given = set(keys)
        missing = [f.key for f in self.fields if f.key not in given]
        unknown = sorted(given - self.by_key.keys())
        if unknown:
            raise RegisterError(f"register {self.key} {self.name}: unknown field {unknown[0]!r}"
                                + (f" (and {len(unknown) - 1} more)" if len(unknown) > 1 else ""))
        if missing:
            raise RegisterError(f"register {self.key} {self.name}: field {missing[0]!r} is missing"
                                + (f" (and {len(missing) - 1} more: {', '.join(missing[1:4])}"
                                   + (", ..." if len(missing) > 4 else "") + ")" if len(missing) > 1 else ""))

    # ---- config values -----------------------------------------------------------

    def parse_value(self, field: Field, raw) -> int:
        """A scalar (hex or quantity) as a count that fits the field."""
        return parse_scalar(raw, field, f"register {self.key}, field {field.key}")

    def setting(self, field: Field, raw, record: dict[str, int] | None = None,
                parent: int | None = None) -> FieldSetting:
        """Parse one field's configured value in any of the three forms (and subfields).

        `record` holds the other top-level fields' values, for selectors derived from them.
        `parent` is the field's inherited count, which subfields not listed keep.
        """
        where = f"register {self.key}, field {field.key}"
        if isinstance(raw, dict) and "subfields" in raw:
            unknown = set(raw) - {"subfields", "note"}
            if unknown:
                raise RegisterError(f"{where}: unknown key {sorted(unknown)[0]!r}")
            if not field.subfields:
                raise RegisterError(f"{where}: the register data defines no subfields for this field")
            value, unlock = compose_subfields(field, raw["subfields"], where, record, parent)
            return FieldSetting(value, _text(raw.get("note"), where, "note"), unlock)
        if isinstance(raw, dict):
            unknown = set(raw) - {"value", "note", "unlock"}
            if unknown:
                raise RegisterError(f"{where}: unknown key {sorted(unknown)[0]!r}")
            if "value" not in raw:
                raise RegisterError(f"{where}: object has no value")
            return FieldSetting(parse_scalar(raw["value"], field, where),
                                _text(raw.get("note"), where, "note"),
                                _text(raw.get("unlock"), where, "unlock"))
        return FieldSetting(parse_scalar(raw, field, where))

    def build_record(self, fields: dict) -> tuple[bytes, dict[str, FieldSetting]]:
        """Encode a `fields` record: completeness, parse, range. Returns the bytes and the settings."""
        self.check_complete(fields)

        def by_subfields(f: Field) -> bool:
            return isinstance(fields[f.key], dict) and "subfields" in fields[f.key]

        # Plain values first, so a layout whose selector is derived from them can be chosen.
        settings = {f.key: self.setting(f, fields[f.key]) for f in self.fields if not by_subfields(f)}
        plain = {k: s.value for k, s in settings.items()}
        for f in self.fields:
            if by_subfields(f):
                settings[f.key] = self.setting(f, fields[f.key], plain)
        settings = {f.key: settings[f.key] for f in self.fields}
        return self.encode({k: s.value for k, s in settings.items()}), settings

    def check_lock(self, key: str, setting: FieldSetting, base_value: int | None) -> None:
        check_lock(self, self.field(key), setting, base_value)


def _text(raw, where: str, what: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise RegisterError(f"{where}: {what} must be text")
    return raw


def parse_scalar(raw, field: Field, where: str) -> int:
    """Hex `12Ch` or quantity `3.00 A` as a count. Never rounds; never accepts a bare decimal."""
    if not isinstance(raw, str):
        raise RegisterError(f"{where}: {raw!r} is not a hex count or a quantity")
    if HEX_RE.match(raw):
        count = _hex(raw)
    else:
        m = QUANTITY_RE.match(raw)
        if not m:
            raise RegisterError(f"{where}: {raw!r} is neither hex such as 12Ch nor a quantity such as 3.00 A")
        count = _quantity_count(Decimal(m.group(1)), m.group(2), raw, field, where)
    if not 0 <= count <= field.mask:
        raise RegisterError(f"{where}: {raw!r} is count {count}, which does not fit {field.width} bits")
    return count


def _quantity_count(number: Decimal, unit: str, raw: str, field: Field, where: str) -> int:
    s = field.scale
    if s is None or s.unit is None:
        raise RegisterError(f"{where}: {raw!r} is a quantity, but this field has no unit; give a hex count")
    if unit != s.unit:
        raise RegisterError(f"{where}: {raw!r} has unit {unit!r}, the field's unit is {s.unit!r}")
    if s.step is None or s.step <= 0:
        raise RegisterError(f"{where}: {raw!r}: the register data gives this field no step")
    if not s.min <= number <= s.max:
        raise RegisterError(f"{where}: {raw!r} is outside {s.min} to {s.max} {s.unit}")
    steps, rem = divmod(number, s.step)
    if rem != 0:
        raise RegisterError(f"{where}: {raw!r} is not a whole number of {s.step} {s.unit} steps")
    return int(steps)


def format_value(field: Field, count: int) -> str:
    """The canonical text for a count: a quantity when the field has a unit, else hex.

    Hex when the field has no unit or no step, or when the quantity would lie outside
    the scale's min to max (the data's limit is a physical value, not a count).
    """
    s = field.scale
    if s is not None and s.unit is not None and s.step is not None and s.step > 0:
        physical = Decimal(count) * s.step
        if s.min <= physical <= s.max:
            places = max(0, -s.step.as_tuple().exponent)
            return f"{physical.quantize(Decimal(1).scaleb(-places)):f} {s.unit}"
    return f"{count:X}h"


# ---- subfields ---------------------------------------------------------------------

def derive_selector(variant: Variant, record: dict[str, int] | None, where: str) -> int:
    """The value of a selector that is a tool control, from its `derived_from` rules.

    Rules that match the record and give different values are an error: the order of the
    rules is not confirmed, so the tool does not choose between them.
    """
    if record is None:
        raise RegisterError(f"{where}: selector {variant.selector!r} is derived from the record's fields, "
                            "and they are not available here")
    for rule in variant.derived:
        for key, _ in rule.when:
            if key not in record:
                raise RegisterError(f"{where}: selector {variant.selector!r} is derived from field {key!r}, "
                                    "which the record does not give")
    values = sorted({rule.value for rule in variant.derived if rule.matches(record)})
    if len(values) > 1:
        raise RegisterError(f"{where}: the rules that derive selector {variant.selector!r} disagree "
                            f"({', '.join(f'{v:X}h' for v in values)}); give the field as one value")
    if values:
        return values[0]
    if variant.default is None:
        raise RegisterError(f"{where}: no rule derives selector {variant.selector!r} and it has no default")
    return variant.default


def active_subfields(field: Field, selector_values: dict[str, int], where: str,
                     record: dict[str, int] | None = None) -> list[Field]:
    """The subfields of the layout the selectors choose; one with no variant is always active.

    A variant holds when its selector's value is in `when` and every `and` condition holds.
    A selector is a sibling subfield, or a tool control derived from `record`, the values
    of the register's top-level fields.
    """
    keys = {s.key for s in field.subfields}

    def value_of(selector: str, variant: Variant | None, sub: str) -> int:
        if selector in keys:
            return selector_values.get(selector, 0)
        if variant is not None and variant.derived is not None:
            return derive_selector(variant, record, where)
        raise RegisterError(f"{where}: the register data names selector {selector!r} for "
                            f"subfield {sub!r}, and it is not a subfield of this field; "
                            "give the field as one value")

    out = []
    for s in field.subfields:
        v = s.variant
        if v is None:
            out.append(s)
            continue
        if value_of(v.selector, v, s.key) in v.when and \
                all(value_of(sel, None, s.key) in when for sel, when in v.also):
            out.append(s)
    return out


def _check_overlap(field: Field, active: list[Field], where: str) -> None:
    taken: dict[int, str] = {}
    for s in active:
        for bit in range(s.lo, s.hi + 1):
            if bit in taken:
                raise RegisterError(f"{where}: active subfields {taken[bit]!r} and {s.key!r} overlap at "
                                    f"bit {bit}; give the field as one value")
            taken[bit] = s.key


def compose_subfields(field: Field, given: dict, where: str,
                      record: dict[str, int] | None = None,
                      parent: int | None = None) -> tuple[int, str | None]:
    """A field's count from its subfields, and the unlock reasons they carry.

    Without `parent`, a subfield that is not listed counts as 0, and so do bits that no
    listed subfield covers. With `parent`, the field's inherited count, the listed
    subfields replace their bits of it and every other bit is kept. The selectors of the
    result give the layout. Active subfields that overlap are an error.
    """
    if not isinstance(given, dict) or not given:
        raise RegisterError(f"{where}: subfields must be a mapping with at least one entry")
    by_key = {s.key: s for s in field.subfields}
    parsed: dict[str, FieldSetting] = {}
    for key, raw in given.items():
        if key not in by_key:
            raise RegisterError(f"{where}: {key!r} is not a subfield of this field")
        sub_where = f"{where}, subfield {key}"
        if isinstance(raw, dict):
            unknown = set(raw) - {"value", "note", "unlock"}
            if unknown or "value" not in raw:
                raise RegisterError(f"{sub_where}: a value object takes value, note, and unlock")
            parsed[key] = FieldSetting(parse_scalar(raw["value"], by_key[key], sub_where),
                                       _text(raw.get("note"), sub_where, "note"),
                                       _text(raw.get("unlock"), sub_where, "unlock"))
        else:
            parsed[key] = FieldSetting(parse_scalar(raw, by_key[key], sub_where))
    if parent is not None:
        combined = parent
        for key, p in parsed.items():
            s = by_key[key]
            shift = s.lo - field.lo
            combined = (combined & ~(s.mask << shift)) | (p.value << shift)
        selectors = {s.key: (combined >> (s.lo - field.lo)) & s.mask for s in field.subfields}
    else:
        selectors = {k: p.value for k, p in parsed.items()}
    active = active_subfields(field, selectors, where, record)
    _check_overlap(field, active, where)
    active_keys = {s.key for s in active}
    for key in parsed:
        if key not in active_keys:
            sel = by_key[key].variant
            raise RegisterError(f"{where}: subfield {key!r} is not in the layout that "
                                f"{sel.selector!r} selects")
    if parent is not None:
        value = combined
    else:
        value = 0
        for key, p in parsed.items():
            s = by_key[key]
            value |= p.value << (s.lo - field.lo)
    reasons = [p.unlock for p in parsed.values() if p.unlock and p.unlock.strip()]
    return value, "; ".join(reasons) if reasons else None


def decode_subfields(field: Field, count: int, where: str | None = None,
                     record: dict[str, int] | None = None) -> dict[str, int]:
    """The active layout's subfield values of a field count, for a decompile.

    `record` is the register's top-level field values, for selectors derived from them.
    """
    where = where or f"field {field.key}"
    selectors = {s.key: (count >> (s.lo - field.lo)) & s.mask for s in field.subfields}
    active = active_subfields(field, selectors, where, record)
    _check_overlap(field, active, where)
    return {s.key: (count >> (s.lo - field.lo)) & s.mask for s in active}


# ---- the lock ----------------------------------------------------------------------

def check_lock(register: Register, field: Field, setting: FieldSetting, base_value: int | None) -> None:
    """A tool_hidden field that differs from the base image needs a non-empty `unlock` reason."""
    if not field.hidden or base_value is None or setting.value == base_value:
        return
    if setting.unlock is None or not setting.unlock.strip():
        raise RegisterError(f"register {register.key} {register.name}, field {field.key} is tool_hidden "
                            f"and differs from the base image ({base_value:X}h to {setting.value:X}h); "
                            "give it as {value, unlock} with the reason")


# ---- loading -----------------------------------------------------------------------

def _scale(raw: dict | None) -> Scale | None:
    if raw is None:
        return None
    step = raw.get("step")
    return Scale(Decimal(str(raw["min"])), Decimal(str(raw["max"])),
                 None if step is None else Decimal(str(step)), raw.get("unit"))


def _ranges(specs: list[str]) -> tuple[tuple[int, int], ...]:
    """The XML's decimal value specs: "2" or the inclusive range "1:3"."""
    out = []
    for spec in specs:
        lo, _, hi = str(spec).partition(":")
        out.append((int(lo), int(hi or lo)))
    return tuple(out)


def _variant(raw: dict | None) -> Variant | None:
    if raw is None:
        return None
    derived = raw.get("derived_from")
    default = raw.get("default_value")
    return Variant(
        selector=raw["selector"], when=tuple(_hex(w) for w in raw["when"]),
        also=tuple((c["selector"], tuple(_hex(w) for w in c["when"])) for c in raw.get("and", [])),
        derived=None if derived is None else tuple(
            Rule(_hex(r["value"]), tuple((c["field"], _ranges(c["values"])) for c in r["when"]))
            for r in derived),
        default=None if default is None else _hex(default),
    )


def _field(raw: dict) -> Field:
    lo, hi = _span(raw["bit_field"])
    return Field(
        key=raw["key"], name=raw["name"], lo=lo, hi=hi, exposure=raw["exposure"],
        values={_hex(k): v for k, v in raw.get("values", {}).items() if k.endswith("h")},
        scale=_scale(raw.get("scale")),
        variant=_variant(raw.get("variant")),
        subfields=tuple(_field(s) for s in raw.get("subfields", [])),
    )


def _register(raw: dict) -> Register:
    fields = tuple(_field(f) for f in raw["fields"])
    return Register(key=raw["offset"], name=raw["name"], width=raw["width"],
                    length=raw.get("record_bytes", raw["width"] // 8), fields=fields,
                    by_key={f.key: f for f in fields})


class RegisterData:
    """The merged register data: its SHA-256, its source ids, and its registers by offset."""

    def __init__(self, path: Path, sha256: str, sources: list[str], registers: dict[str, Register],
                 project_registers: tuple[str, ...] = ()):
        self.path = path
        self.sha256 = sha256
        self.sources = sources
        self.registers = registers
        # The registers TI's project file lists, in address order: the tool's CONFIG registers
        # it does not hide (tool.mode CONFIG, exposure not tool_hidden).
        self.project_registers = project_registers

    def register(self, key: str) -> Register:
        try:
            return self.registers[key]
        except KeyError:
            raise RegisterError(f"no register {key!r} in the register data {self.path.name}") from None


def load_register_data(path: str | Path | None = None, schema_path: str | Path | None = None) -> RegisterData:
    """Load the merged data and validate it against its own JSON Schema before use."""
    path = Path(path) if path is not None else DEFAULT_DATA_PATH
    schema_path = Path(schema_path) if schema_path is not None else path.with_name(SCHEMA_NAME)
    raw = path.read_bytes()
    try:
        doc = json.loads(raw)
        schema = json.loads(schema_path.read_bytes())
    except (OSError, json.JSONDecodeError) as e:
        raise RegisterError(f"cannot read register data {path} or its schema {schema_path}: {e}") from e
    try:
        jsonschema.validate(doc, schema)
    except jsonschema.ValidationError as e:
        at = "/".join(str(p) for p in e.absolute_path)
        raise RegisterError(f"register data {path.name} fails {schema_path.name} at {at}: {e.message}") from e
    registers = {}
    for r in doc["registers"]:
        reg = _register(r)
        registers[reg.key] = reg
    project = tuple(sorted((r["offset"] for r in doc["registers"]
                            if (r.get("tool") or {}).get("mode") == "CONFIG" and r.get("exposure") != "tool_hidden"),
                           key=lambda k: int(k[:-1], 16)))
    return RegisterData(path, hashlib.sha256(raw).hexdigest(), [s["id"] for s in doc.get("sources", [])],
                        registers, project)

"""The board config file: load, validate, and build the image (ADR-017).

A config is read with ruamel.yaml (safe loader, duplicate keys rejected), checked
against `schema/appconfig.schema.json` for shape, and then against the register data
for everything the schema does not define: register names, field keys, values, scale
limits, and the tool_hidden lock. Paths in the file are relative to the file.

A config changes the records of the image below it. The root names the base image in
`base`; another config names its parent in `extends` and inherits `base`, `firmware`,
and `register_data` from the nearest file that gives them. The build starts from the
base image's records and applies each file's `registers`, root first: a field replaces
the inherited value, a hex record replaces the record, and null drops the record.
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from . import registers as regs
from .project import ProjectError, build_project, parse_project
from .image import (CODE_PATCH_POINTER, CODE_PATCH_SIZE, DEFAULT_PORTS, FIRMWARE_VERSION, AppConfigImage, Record,
                    full_flash, regions, word)

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema" / "appconfig.schema.json"
LIBRARY_ROOT = Path(__file__).resolve().parents[4]


class ConfigError(ValueError):
    """A config file or input the tool rejects; the message names the file."""


def render_header(low: bytes, source: str, file_name: str) -> str:
    """The C header through scripts/bin_to_header.py, so its image checks apply."""
    scripts = str(LIBRARY_ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import bin_to_header  # noqa: PLC0415

    bin_to_header.check_bundle(low)
    return bin_to_header.render(low, source=source, file_name=file_name)


def sha256_file(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def format_hex_word(value: int) -> str:
    return f"{value:X}h"


@dataclass
class Config:
    path: Path
    doc: dict
    parent: "Config | None" = None

    @property
    def directory(self) -> Path:
        return self.path.parent

    def resolve(self, relative: str) -> Path:
        return self.directory / relative

    @property
    def chain(self) -> list["Config"]:
        """The files from the root to this one."""
        out = []
        c: Config | None = self
        while c is not None:
            out.append(c)
            c = c.parent
        return out[::-1]

    def base_entry(self, key: str) -> tuple[object, "Config"] | tuple[None, None]:
        """One key of `base` and the file that gives it, nearest first.

        `base` merges by key along the chain: a child can give `base.project` alone and
        inherit the image. `path` and `sha256` always come together from one file.
        """
        for c in reversed(self.chain):
            base = c.doc.get("base") or {}
            if key in base:
                return base[key], c
        return None, None

    def base_image(self) -> tuple[dict, "Config"]:
        """The `base` of the file that names the base image, and that file."""
        _, owner = self.base_entry("path")
        if owner is None:
            raise ConfigError(f"{self.path}: no file of the chain gives base.path")
        return owner.doc["base"], owner

    def inherited(self, key: str) -> tuple[dict | str, "Config"]:
        """A top-level value and the file that gives it, nearest first."""
        for c in reversed(self.chain):
            if key in c.doc:
                return c.doc[key], c
        raise ConfigError(f"{self.path}: no file of the chain gives {key}")


@dataclass
class Built:
    low_region: bytes
    full_flash: bytes
    header: str
    warnings: list[str] = field(default_factory=list)
    ti_project: bytes | None = None

    def contents(self) -> dict[str, bytes]:
        """Each output's bytes, keyed as in the config's `outputs`."""
        out = {"low_region": self.low_region, "full_flash": self.full_flash, "header": self.header.encode()}
        if self.ti_project is not None:
            out["ti_project"] = self.ti_project
        return out


def load_yaml(path: Path) -> dict:
    try:
        text = path.read_text()
    except OSError as e:
        raise ConfigError(f"{path}: cannot read: {e.strerror}") from e
    yaml = YAML(typ="safe", pure=True)
    yaml.allow_duplicate_keys = False
    try:
        doc = yaml.load(text)
    except YAMLError as e:
        raise ConfigError(f"{path}: {str(e).strip().splitlines()[0] if str(e).strip() else 'invalid YAML'}"
                          f" ({' '.join(str(e).split())[:300]})") from e
    if not isinstance(doc, dict):
        raise ConfigError(f"{path}: the top level is not a mapping")
    return doc


def _schema_location(error: jsonschema.ValidationError) -> str:
    return "/".join(str(p) for p in error.absolute_path) or "(top level)"


def load_config(path: str | Path, _seen: tuple[Path, ...] = ()) -> Config:
    """Read a config and its parents and check each against the JSON Schema. Raises ConfigError."""
    path = Path(path)
    if path.resolve() in _seen:
        raise ConfigError(f"{path}: extends forms a cycle: "
                          f"{' -> '.join(str(p) for p in (*_seen, path.resolve()))}")
    doc = load_yaml(path)
    schema = json.loads(SCHEMA_PATH.read_text())
    validator = jsonschema.Draft202012Validator(schema)
    errors = list(validator.iter_errors(doc))
    if errors:
        best = jsonschema.exceptions.best_match(errors)
        # A oneOf failure's own message is vague; its deepest context names the real problem.
        while best.context:
            best = jsonschema.exceptions.best_match(best.context)
        extra = f" (and {len(errors) - 1} more)" if len(errors) > 1 else ""
        raise ConfigError(f"{path}: schema: at {_schema_location(best)}: {best.message}{extra}")
    parent = None
    if "extends" in doc:
        target = path.parent / doc["extends"]
        if target.suffix.lower() not in (".yaml", ".yml"):
            raise ConfigError(f"{path}: extends {doc['extends']} is not a config; the root names the base "
                              "image in base")
        parent = load_config(target, (*_seen, path.resolve()))
    return Config(path, doc, parent)


def load_data(registers_path: str | Path | None = None) -> regs.RegisterData:
    try:
        return regs.load_register_data(registers_path)
    except regs.RegisterError as e:
        raise ConfigError(str(e)) from e


def _decode_or_none(register: regs.Register, data: bytes) -> dict[str, int] | None:
    try:
        return register.decode(data)
    except regs.RegisterError:
        return None


def _check_header(cfg: Config, data: regs.RegisterData) -> list[str]:
    warnings = []
    rd, owner = cfg.inherited("register_data")
    if list(rd["sources"]) != list(data.sources):
        warnings.append(f"{owner.path}: register_data.sources is {', '.join(rd['sources'])} in the file and "
                        f"{', '.join(data.sources)} in the data {data.path.name}")
    if rd["sha256"] != data.sha256:
        warnings.append(f"{owner.path}: register_data.sha256 is {rd['sha256']} in the file and {data.sha256} "
                        f"for {data.path.name}")
    return warnings


def read_base(cfg: Config) -> tuple[Path, bytes]:
    base, owner = cfg.base_image()
    cfg_firmware, firmware_owner = cfg.inherited("firmware")
    path = owner.resolve(base["path"])
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"{owner.path}: base.path {base['path']}: cannot read {path}: {e.strerror}") from e
    actual = sha256_file(raw)
    if actual != base["sha256"]:
        raise ConfigError(f"{owner.path}: base.sha256 is {base['sha256']} in the file and {actual} for {path}")
    expected = int(cfg_firmware[:-1], 16)
    if len(raw) < FIRMWARE_VERSION + 4:
        raise ConfigError(f"{path}: {len(raw)} bytes is too short for a low-region image")
    found = word(raw, FIRMWARE_VERSION)
    if found != expected:
        raise ConfigError(f"{firmware_owner.path}: firmware is {format_hex_word(expected)} in the file and "
                          f"{format_hex_word(found)} at offset 0x{FIRMWARE_VERSION:X} of {path}")
    return path, raw


def code_patch(image: bytes) -> bytes:
    """The code patch of a low-region image, from the pointer and size in its header."""
    at, size = word(image, CODE_PATCH_POINTER), word(image, CODE_PATCH_SIZE)
    if at + size > len(image):
        raise ConfigError(f"code patch at 0x{at:X}, 0x{size:X} bytes, runs past the {len(image)}-byte image")
    return image[at:at + size]


def check_ti_firmware(cfg: Config, base_raw: bytes) -> None:
    """With base.ti_firmware, the base's firmware version and code patch must equal TI's release file."""
    ti, owner = cfg.base_entry("ti_firmware")
    if ti is None:
        return
    path = owner.resolve(ti["path"])
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"{owner.path}: base.ti_firmware.path {ti['path']}: cannot read {path}: "
                          f"{e.strerror}") from e
    actual = sha256_file(raw)
    if actual != ti["sha256"]:
        raise ConfigError(f"{owner.path}: base.ti_firmware.sha256 is {ti['sha256']} in the file and {actual} "
                          f"for {path}")
    if word(raw, FIRMWARE_VERSION) != word(base_raw, FIRMWARE_VERSION):
        raise ConfigError(f"{owner.path}: the base's firmware is {word(base_raw, FIRMWARE_VERSION):08X}h and "
                          f"{path.name}'s is {word(raw, FIRMWARE_VERSION):08X}h")
    if code_patch(raw) != code_patch(base_raw):
        raise ConfigError(f"{owner.path}: the base's code patch differs from {path.name}'s; the base is not "
                          "built on that firmware release")


def read_project(cfg: Config) -> dict | None:
    """TI's project file named by base.project, checked against its SHA-256, or None."""
    project, owner = cfg.base_entry("project")
    wants = "ti_project" in cfg.doc["outputs"]
    if project is None:
        if wants:
            raise ConfigError(f"{cfg.path}: outputs.ti_project needs base.project, and no file of the chain "
                              "gives it")
        return None
    if not wants:
        raise ConfigError(f"{cfg.path}: {owner.path.name} gives base.project, so outputs needs ti_project")
    cfg, path = owner, owner.resolve(project["path"])
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"{cfg.path}: base.project.path {project['path']}: cannot read {path}: "
                          f"{e.strerror}") from e
    actual = sha256_file(raw)
    if actual != project["sha256"]:
        raise ConfigError(f"{cfg.path}: base.project.sha256 is {project['sha256']} in the file and "
                          f"{actual} for {path}")
    try:
        return parse_project(raw, str(path))
    except ProjectError as e:
        raise ConfigError(str(e)) from e


def _address(key: str) -> int:
    return int(key[:-1], 16)


@dataclass
class Setter:
    """Where a field's value came from: the file, and its setting (None for a hex record)."""
    path: Path
    setting: regs.FieldSetting | None


def _register_error(path: Path, e: regs.RegisterError) -> ConfigError:
    msg = str(e)
    return ConfigError(msg if msg.startswith(str(path)) else f"{path}: {msg}")


def resolve_records(cfg: Config, data: regs.RegisterData, base: AppConfigImage) \
        -> tuple[list[Record], dict[tuple[int, str], Setter]]:
    """The records of the chain over the base image, and who set each field.

    A field that no file sets keeps the base image's value and has no entry in the map.
    """
    records: dict[int, Record] = {r.address: r for r in base.records}
    setters: dict[tuple[int, str], Setter] = {}
    for c in cfg.chain:
        for key, entry in (c.doc.get("registers") or {}).items():
            try:
                register = data.register(key)
            except regs.RegisterError as e:
                raise ConfigError(f"{c.path}: {e}") from e
            address = _address(key)
            if entry is None:
                if address not in records:
                    raise ConfigError(f"{c.path}: register {key} {register.name}: null drops a record, and "
                                      "the image below this file has none")
                del records[address]
                setters = {k: v for k, v in setters.items() if k[0] != address}
                continue
            if entry["name"] != register.name:
                raise ConfigError(f"{c.path}: register {key}: name is {entry['name']!r} in the file and "
                                  f"{register.name!r} in the register data")
            current = records.get(address)
            try:
                if "hex" in entry:
                    payload = bytes.fromhex(entry["hex"].replace(" ", ""))
                    if len(payload) != register.length:
                        raise regs.RegisterError(f"register {key} {register.name}: hex is {len(payload)} "
                                                 f"bytes, the record is {register.length}")
                    for f in register.fields:
                        setters[(address, f.key)] = Setter(c.path, None)
                elif current is None:
                    payload, settings = register.build_record(entry["fields"])
                    for fkey, s in settings.items():
                        setters[(address, fkey)] = Setter(c.path, s)
                else:
                    try:
                        values = register.decode(current.data)
                    except regs.RegisterError as e:
                        raise regs.RegisterError(f"register {key} {register.name}: the record below this file "
                                                 f"does not decode ({str(e).split(': ', 1)[-1]}); give it as "
                                                 "hex") from e
                    values, settings = register.overlay(values, entry["fields"])
                    payload = register.encode(values)
                    for fkey, s in settings.items():
                        setters[(address, fkey)] = Setter(c.path, s)
            except regs.RegisterError as e:
                raise _register_error(c.path, e) from e
            if not 1 <= len(payload) <= 64:
                raise ConfigError(f"{c.path}: register {key} {register.name}: record is {len(payload)} bytes, "
                                  "not 1 to 64")
            old = current or Record(DEFAULT_PORTS, address, 0, 0, b"")
            ports = int(entry["ports"][:-1], 16) if "ports" in entry else old.ports
            record = Record(ports, address, entry.get("offset", old.offset), entry.get("flags", old.flags), payload)
            if current is None:
                # A record new to the image goes in address order, where TI's tool puts it.
                items = list(records.items())
                at = next((i for i, (a, _) in enumerate(items) if a > address), len(items))
                items.insert(at, (address, record))
                records = dict(items)
            else:
                records[address] = record
    _check_locks(records, setters, data, base)
    return list(records.values()), setters


def _check_locks(records: dict[int, Record], setters: dict[tuple[int, str], Setter],
                 data: regs.RegisterData, base: AppConfigImage) -> None:
    """A tool_hidden field that differs from the base image needs `unlock` where it was set."""
    for address, record in records.items():
        base_record = base.find(address)
        register = data.registers.get(regs.register_key(address))
        if base_record is None or register is None:
            continue
        old, new = _decode_or_none(register, base_record.data), _decode_or_none(register, record.data)
        if old is None or new is None:
            continue
        for f in register.fields:
            if not f.hidden or old[f.key] == new[f.key]:
                continue
            setter = setters.get((address, f.key))
            path = setter.path if setter else "(unknown)"
            if setter is None or setter.setting is None:
                raise ConfigError(
                    f"{path}: register {register.key} {register.name}, field {f.key} is tool_hidden and differs "
                    f"from the base image ({old[f.key]:X}h to {new[f.key]:X}h) in a record given as hex; give "
                    "the record by field with {value, unlock}")
            try:
                register.check_lock(f.key, setter.setting, old[f.key])
            except regs.RegisterError as e:
                raise _register_error(setter.path, e) from e


def build_records(cfg: Config, data: regs.RegisterData, base: AppConfigImage) -> list[Record]:
    return resolve_records(cfg, data, base)[0]


def build(cfg: Config, data: regs.RegisterData | None = None) -> Built:
    """The outputs of a config, in memory."""
    data = data or load_data()
    warnings = _check_header(cfg, data)
    _, raw = read_base(cfg)
    try:
        base = AppConfigImage(raw)
        original = AppConfigImage(raw)
    except ValueError as e:
        raise ConfigError(f"{cfg.path}: base {cfg.base_image()[0]['path']}: {e}") from e
    if not base.simple:
        raise ConfigError(f"{cfg.path}: base {cfg.base_image()[0]['path']} has every-device records or a "
                          "register listed for more than one port mask, the layout of TI's firmware template; "
                          "use a tool export as base, and the template as base.ti_firmware")
    check_ti_firmware(cfg, raw)
    base.records = build_records(cfg, data, base)
    try:
        low = base.build()
        flash = full_flash(low)
        header = render_header(low, Path(cfg.doc["outputs"]["low_region"]).name,
                               Path(cfg.doc["outputs"]["header"]).name)
    except ValueError as e:
        raise ConfigError(f"{cfg.path}: {e}") from e
    project = read_project(cfg)
    ti_project = None
    if project is not None:
        try:
            listed = tuple((int(k[:-1], 16), data.register(k).length) for k in data.project_registers)
            ti_project = build_project(project, original, AppConfigImage(low), str(cfg.path), listed)
        except ProjectError as e:
            raise ConfigError(str(e)) from e
    return Built(low, flash, header, warnings, ti_project)


def output_paths(cfg: Config) -> dict[str, Path]:
    return {k: cfg.resolve(v) for k, v in cfg.doc["outputs"].items()}


def low_region_of(raw: bytes, name: str) -> bytes:
    """The low-region image in a .bin file, either kind."""
    try:
        return regions(raw)[0][1]
    except ValueError as e:
        raise ConfigError(f"{name}: {e}") from e

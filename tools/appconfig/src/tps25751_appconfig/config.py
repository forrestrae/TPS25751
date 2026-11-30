"""The board config file: load, validate, and build the image (ADR-017).

A config is read with ruamel.yaml (safe loader, duplicate keys rejected), checked
against `schema/appconfig.schema.json` for shape, and then against the register data
for everything the schema does not define: register names, field keys, values, scale
limits, and the tool_hidden lock. Paths in the file are relative to the file.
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
from .image import DEFAULT_PORTS, FIRMWARE_VERSION, AppConfigImage, Record, full_flash, regions, word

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

    @property
    def directory(self) -> Path:
        return self.path.parent

    def resolve(self, relative: str) -> Path:
        return self.directory / relative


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


def load_config(path: str | Path) -> Config:
    """Read a config and check it against the JSON Schema. Raises ConfigError."""
    path = Path(path)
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
    return Config(path, doc)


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
    rd = cfg.doc["register_data"]
    if list(rd["sources"]) != list(data.sources):
        warnings.append(f"{cfg.path}: register_data.sources is {', '.join(rd['sources'])} in the file and "
                        f"{', '.join(data.sources)} in the data {data.path.name}")
    if rd["sha256"] != data.sha256:
        warnings.append(f"{cfg.path}: register_data.sha256 is {rd['sha256']} in the file and {data.sha256} "
                        f"for {data.path.name}")
    return warnings


def read_base(cfg: Config) -> tuple[Path, bytes]:
    base = cfg.doc["base"]
    path = cfg.resolve(base["path"])
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"{cfg.path}: base.path {base['path']}: cannot read {path}: {e.strerror}") from e
    actual = sha256_file(raw)
    if actual != base["sha256"]:
        raise ConfigError(f"{cfg.path}: base.sha256 is {base['sha256']} in the file and {actual} for {path}")
    expected = int(cfg.doc["firmware"][:-1], 16)
    if len(raw) < FIRMWARE_VERSION + 4:
        raise ConfigError(f"{path}: {len(raw)} bytes is too short for a low-region image")
    found = word(raw, FIRMWARE_VERSION)
    if found != expected:
        raise ConfigError(f"{cfg.path}: firmware is {format_hex_word(expected)} in the file and "
                          f"{format_hex_word(found)} at offset 0x{FIRMWARE_VERSION:X} of {path}")
    return path, raw


def read_project(cfg: Config) -> dict | None:
    """TI's project file named by base.project, checked against its SHA-256, or None."""
    project = cfg.doc["base"].get("project")
    if project is None:
        return None
    path = cfg.resolve(project["path"])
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


def build_records(cfg: Config, data: regs.RegisterData, base: AppConfigImage) -> list[Record]:
    records = []
    for key, entry in cfg.doc["registers"].items():
        try:
            register = data.register(key)
        except regs.RegisterError as e:
            raise ConfigError(f"{cfg.path}: {e}") from e
        where = f"{cfg.path}: register {key} {register.name}"
        if entry["name"] != register.name:
            raise ConfigError(f"{cfg.path}: register {key}: name is {entry['name']!r} in the file and "
                              f"{register.name!r} in the register data")
        address = _address(key)
        base_record = base.find(address)
        base_values = _decode_or_none(register, base_record.data) if base_record else None
        try:
            if "fields" in entry:
                payload, settings = register.build_record(entry["fields"])
                for fkey, setting in settings.items():
                    register.check_lock(fkey, setting, None if base_values is None else base_values[fkey])
            else:
                payload = bytes.fromhex(entry["hex"].replace(" ", ""))
                if len(payload) != register.length:
                    raise regs.RegisterError(f"register {key} {register.name}: hex is {len(payload)} bytes, "
                                             f"the record is {register.length}")
                if base_values is not None and base_record.data != payload:
                    new_values = _decode_or_none(register, payload)
                    for f in register.fields:
                        if f.hidden and new_values is not None and new_values[f.key] != base_values[f.key]:
                            raise regs.RegisterError(
                                f"register {key} {register.name}, field {f.key} is tool_hidden and differs "
                                f"from the base image ({base_values[f.key]:X}h to {new_values[f.key]:X}h) in "
                                "a record given as hex; give the record by field with {value, unlock}")
        except regs.RegisterError as e:
            msg = str(e)
            raise ConfigError(msg if msg.startswith(str(cfg.path)) else f"{cfg.path}: {msg}") from e
        if not 1 <= len(payload) <= 64:
            raise ConfigError(f"{where}: record is {len(payload)} bytes, not 1 to 64")
        ports = int(entry["ports"][:-1], 16) if "ports" in entry else DEFAULT_PORTS
        records.append(Record(ports, address, entry.get("offset", 0), entry.get("flags", 0), payload))
    return records


def build(cfg: Config, data: regs.RegisterData | None = None) -> Built:
    """The outputs of a config, in memory."""
    data = data or load_data()
    warnings = _check_header(cfg, data)
    _, raw = read_base(cfg)
    try:
        base = AppConfigImage(raw)
        original = AppConfigImage(raw)
    except ValueError as e:
        raise ConfigError(f"{cfg.path}: base {cfg.doc['base']['path']}: {e}") from e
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
            ti_project = build_project(project, original, AppConfigImage(low), str(cfg.path))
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

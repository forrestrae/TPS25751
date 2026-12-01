"""The `appconfig` command: decompile, build, check, upload, resolve, diff, and show.

Exit 0 on success, 1 on a rejected input. Errors name the file, the register, and the
field where they apply. Warnings (register data that differs from the one a config was
written against) go to standard error and do not change the exit code.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import registers as regs
from . import upload
from .config import (Config, ConfigError, build, format_hex_word, load_config, load_data, low_region_of,
                     output_paths, resolve_records, sha256_file)
from .image import DEFAULT_PORTS, FIRMWARE_VERSION, AppConfigImage, Record, regions, word

LOCKED_HEADING = ("# Locked: tool_hidden fields. A value that differs from the base image",
                  "# needs {value, unlock} with the reason for the change.")


def warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


# ---- decompile ---------------------------------------------------------------------

def yq(text: str) -> str:
    """A YAML scalar for free text: plain when it is plainly safe, else double-quoted."""
    plain = text and text[0].isalnum() and all(c.isalnum() or c in " _()/.,+-" for c in text)
    return text if plain and text.lower() not in {"true", "false", "null", "yes", "no", "on", "off"} \
        else json.dumps(text)


def meaning(f: regs.Field, count: int, text: str) -> str:
    """`Name: meaning` from the values table, `Name: <count>h` for a quantity, or the name."""
    if count in f.values:
        return f"{f.name}: {f.values[count]}"
    if text != f"{count:X}h":
        return f"{f.name}: {count:X}h"
    return f.name


@dataclass
class Stats:
    records: int = 0
    fields: int = 0
    one_value: int = 0
    hex_records: int = 0
    notes: list[str] = None

    def __post_init__(self):
        self.notes = []


def field_lines(register: regs.Register, f: regs.Field, count: int, stats: Stats, indent: str,
                record: dict[str, int] | None = None, origin: str | None = None) -> list[tuple[str, str | None]]:
    lines = _field_lines(register, f, count, stats, indent, record)
    if origin is not None:
        text, comment = lines[0]
        lines[0] = (text, f"{comment}; from {origin}" if comment else f"from {origin}")
    return lines


def _field_lines(register: regs.Register, f: regs.Field, count: int, stats: Stats, indent: str,
                 record: dict[str, int] | None = None) -> list[tuple[str, str | None]]:
    text = regs.format_value(f, count)
    stats.fields += 1
    if not f.subfields:
        return [(f"{indent}{f.key}: {text}", meaning(f, count, text))]
    where = f"register {register.key}, field {f.key}"
    try:
        sub = regs.decode_subfields(f, count, where, record)
        given = {s.key: regs.format_value(s, sub[s.key]) for s in f.subfields if s.key in sub}
        if register.setting(f, {"subfields": given}, record).value != count:
            raise regs.RegisterError("bits outside the selected layout are set")
    except regs.RegisterError as e:
        reason = str(e).split(": ", 1)[-1]
        stats.one_value += 1
        stats.notes.append(f"{register.key} {f.key}: {reason}")
        return [(f"{indent}{f.key}: {text}", f"{f.name}: one value, {reason}")]
    lines: list[tuple[str, str | None]] = [(f"{indent}{f.key}:", f"{f.name}, by subfields"),
                                           (f"{indent}  subfields:", None)]
    for s in f.subfields:
        if s.key in sub:
            lines.append((f"{indent}    {s.key}: {given[s.key]}", meaning(s, sub[s.key], given[s.key])))
    return lines


def aligned(lines: list[tuple[str, str | None]]) -> list[str]:
    width = max((len(t) for t, c in lines if c), default=0)
    return [t if c is None else f"{t.ljust(width)}  # {c}" for t, c in lines]


def record_text(register: regs.Register | None, key: str, name: str | None, record: Record, stats: Stats,
                only: set[str] | None = None, below: Record | None = None,
                origins: dict[str, str] | None = None) -> list[str]:
    """A record's YAML: every field, or with `only` the fields named. `below` is the record the
    file changes, whose ports, offset, and flags are not repeated; `origins` names the file
    that set each field, for a comment."""
    stats.records += 1
    out = [f"  {key}:", f"    name: {yq(name)}" if name else "    name: UNKNOWN"]
    ref = below or Record(DEFAULT_PORTS, record.address, 0, 0, b"")
    if record.ports != ref.ports:
        out.append(f"    ports: {format_hex_word(record.ports)}")
    if record.offset != ref.offset:
        out.append(f"    offset: {record.offset}")
    if record.flags != ref.flags:
        out.append(f"    flags: {record.flags}")
    if only is not None and not only:
        stats.hex_records += 1
        return out + [f'    hex: "{record.data.hex(" ").upper()}"']
    reason = None
    if register is None:
        reason = "the register data has no register with this offset"
    elif not register.fields:
        reason = "the register data defines no fields"
    else:
        try:
            values = register.decode(record.data)
        except regs.RegisterError as e:
            reason, values = str(e).split(": ", 1)[-1], None
    if reason is None:
        scratch = Stats()
        editable, locked = [], []
        for f in register.fields:
            if only is not None and f.key not in only:
                continue
            origin = None if origins is None else origins.get(f.key, "base")
            (locked if f.hidden else editable).extend(
                field_lines(register, f, values[f.key], scratch, "      ", values, origin))
        plain = {}
        # Verify the text rebuilds the record before committing to it.
        for f in register.fields:
            count = values[f.key]
            plain[f.key] = regs.format_value(f, count)
        try:
            ok = register.encode({f.key: register.parse_value(f, plain[f.key]) for f in register.fields}) \
                == record.data
        except regs.RegisterError:
            ok = False
        if not ok:
            reason = "the register's fields do not cover every bit of the record"
        else:
            stats.fields += scratch.fields
            stats.one_value += scratch.one_value
            stats.notes += scratch.notes
            out.append("    fields:")
            body = aligned(editable)
            if locked:
                if editable:
                    body.append("")
                body += [f"      {h}" for h in LOCKED_HEADING] + aligned(locked)
                # Align the locked group on its own column.
                body = aligned(editable) + ([""] if editable else []) \
                    + [f"      {h}" for h in LOCKED_HEADING] + aligned(locked)
            return out + body
    stats.hex_records += 1
    stats.notes.append(f"{key}: hex, {reason}")
    out.append(f'    hex: "{record.data.hex(" ").upper()}"  # not given by field: {reason}')
    return out


def decompile_text(low: bytes, data: regs.RegisterData, base_path: str | None, input_name: str, title: str,
                   base_sha: str | None, project: tuple[str, str] | None = None, *,
                   extends: str | None = None, below: AppConfigImage | None = None,
                   ti_project: bool | None = None, description: str | None = None,
                   origins: dict[tuple[int, str], str] | None = None,
                   outputs: dict[str, str] | None = None) -> tuple[str, Stats]:
    """A config for the low region `low`.

    With `below`, the image the config changes, only the records and fields that differ
    from it are written, and a record `low` lacks is written as null. A root names the base
    in `base`; with `extends` the file names its parent instead and inherits the rest.
    `origins` adds the file that set each field to its comment, for `resolve`.
    """
    image = AppConfigImage(low)
    stats = Stats()
    stem = title
    lines = [
        "# yaml-language-server: $schema=<path to tools/appconfig/schema/appconfig.schema.json>",
        "# TPS25751 app config, written by `appconfig decompile`. Field keys are the register",
        "# data's `key`; a value is <hex>h, a quantity such as 3.00 A for a field whose scale has a",
        "# unit, or {value, note, unlock}. Comments give the display name and the meaning.",
        "schema_version: 1",
        f"title: {yq(title)}",
        f"description: {json.dumps(description or f'Decompiled from {input_name}.')}",
        "device: TPS25751",
    ]
    if extends is not None:
        lines.append(f"extends: {extends}")
    else:
        lines += [
            "register_data:",
            f"  sources: [{', '.join(data.sources)}]",
            f"  sha256: {data.sha256}",
            f"firmware: {format_hex_word(word(low, FIRMWARE_VERSION))}",
            "base:",
            f"  path: {base_path}",
            f"  sha256: {base_sha}",
        ]
        if project is not None:
            lines += ["  project:", f"    path: {project[0]}", f"    sha256: {project[1]}"]
    if outputs is not None:
        lines += ["outputs:"] + [f"  {k}: {v}" for k, v in outputs.items()]
    else:
        lines += [
            "outputs:",
            f"  low_region: build/{stem}_lowRegion.bin",
            f"  full_flash: build/{stem}_fullFlash.bin",
            f"  header: build/{stem}_patch_bundle.h",
        ]
        if (project is not None) if ti_project is None else ti_project:
            lines.append(f"  ti_project: build/{stem}_raw.json")
    body: list[str] = []
    for record in image.records:
        key = regs.register_key(record.address)
        register = data.registers.get(key)
        name = register.name if register else None
        ref = below.find(record.address) if below is not None else None
        only = None
        if ref is not None:
            if ref.data == record.data and (ref.ports, ref.offset, ref.flags) == \
                    (record.ports, record.offset, record.flags):
                continue
            try:
                old, new = register.decode(ref.data), register.decode(record.data)
                only = {f.key for f in register.fields if old[f.key] != new[f.key]}
            except (AttributeError, regs.RegisterError):
                only = None
        record_origins = None
        if origins is not None:
            record_origins = {f: o for (a, f), o in origins.items() if a == record.address}
        body += record_text(register, key, name, record, stats, only, ref, record_origins)
    if below is not None:
        for record in below.records:
            if image.find(record.address) is None:
                key = regs.register_key(record.address)
                body.append(f"  {key}: null")
    lines += ["registers:"] + body if body else ["registers: {}"]
    return "\n".join(lines) + "\n", stats


def relative_path(target: Path, start: Path) -> str:
    return os.path.relpath(target.resolve(), start.resolve())


def same_but_records(base: bytes, low: bytes) -> bool:
    """Whether `low` is `base` with other app config records: the base with low's records rebuilds it."""
    try:
        image = AppConfigImage(base)
        image.records = AppConfigImage(low).records
        return image.build() == low
    except ValueError:
        return False


def cmd_decompile(args) -> int:
    data = load_data(args.registers)
    raw = args.input.read_bytes()
    try:
        low = regions(raw)[0][1]
    except ValueError as e:
        raise ConfigError(f"{args.input}: {e}") from e
    if not AppConfigImage(low).simple:
        raise ConfigError(f"{args.input}: has every-device records or a register listed for more than one port "
                          "mask, the layout of TI's firmware template; a config cannot hold it. Read it with "
                          "show or diff")
    out_dir = args.output.parent
    base_sha = sha256_file(low)
    if args.extends is not None:
        if args.base is not None or args.project is not None:
            raise ConfigError("--extends inherits the base and the project; give neither --base nor --project")
        base_path = None
    elif args.base is not None:
        base_path = args.base
        existing = out_dir / base_path
        if existing.exists():
            base_raw = existing.read_bytes()
            if base_raw != low and not same_but_records(base_raw, low):
                raise ConfigError(f"{existing}: --base differs from the low region of {args.input} outside "
                                  "the app config records (code patch, header, or bin table)")
            base_sha = sha256_file(base_raw)
    elif low == raw:
        base_path = relative_path(args.input, out_dir)
    else:
        raise ConfigError(f"{args.input}: a full-flash image needs --base, the path of its low region "
                          "to write in the file")
    project = None
    if args.project is not None:
        existing = out_dir / args.project
        try:
            project_raw = existing.read_bytes()
        except OSError as e:
            raise ConfigError(f"{existing}: --project: cannot read: {e.strerror}") from e
        project = (args.project, sha256_file(project_raw))
    if args.extends is not None:
        parent = load_config(out_dir / args.extends)
        parent_built = build(parent, data)
        below = AppConfigImage(parent_built.low_region)
        if not same_but_records(parent_built.low_region, low):
            raise ConfigError(f"{args.input}: differs from {args.extends} outside the app config records "
                              "(code patch, header, or bin table)")
        text, stats = decompile_text(low, data, None, args.input.name, args.output.stem, None, extends=args.extends,
                                     below=below, ti_project=parent_built.ti_project is not None)
    else:
        below = None
        if args.changes_only:
            below = AppConfigImage((out_dir / base_path).read_bytes() if (out_dir / base_path).exists() else low)
        text, stats = decompile_text(low, data, base_path, args.input.name, args.output.stem, base_sha, project,
                                     below=below)
    args.output.write_text(text)
    # The file must rebuild the input's low region, or it is not written as correct.
    try:
        rebuilt = build(load_config(args.output), data).low_region
    except ConfigError as e:
        raise ConfigError(f"decompiled file does not load: {e}") from e
    if rebuilt != low:
        first = next(i for i, (a, b) in enumerate(zip(rebuilt, low)) if a != b) if len(rebuilt) == len(low) else 0
        raise ConfigError(f"{args.output}: the decompiled file does not rebuild {args.input} "
                          f"(first difference at byte 0x{first:X}, sizes {len(rebuilt)} and {len(low)})")
    print(f"wrote {args.output}: {stats.records} records, {stats.fields} fields, "
          f"{stats.one_value} fields as one value, {stats.hex_records} records as hex "
          f"({len(text.splitlines())} lines)")
    for note in stats.notes:
        print(f"  {note}")
    return 0


# ---- resolve -----------------------------------------------------------------------

def cmd_resolve(args) -> int:
    """Print the config with its chain applied: every record and field, each marked with its file."""
    cfg = load_config(args.config)
    data = load_data(args.registers)
    built = build(cfg, data)
    for w in built.warnings:
        warn(w)
    base, owner = cfg.base_image()
    base_image = AppConfigImage(owner.resolve(base["path"]).read_bytes())
    _, setters = resolve_records(cfg, data, base_image)
    origins = {key: relative_path(s.path, cfg.directory) for key, s in setters.items()}
    project, project_owner = cfg.base_entry("project")
    if project is not None:
        project = (relative_path(project_owner.resolve(project["path"]), cfg.directory), project["sha256"])
    text, _ = decompile_text(built.low_region, data, relative_path(owner.resolve(base["path"]), cfg.directory),
                             cfg.path.name, cfg.doc["title"], base["sha256"], project,
                             description=cfg.doc.get("description"), origins=origins,
                             outputs=dict(cfg.doc["outputs"]))
    lines = text.splitlines()
    chain = " -> ".join(relative_path(c.path, cfg.directory) for c in cfg.chain)
    lines.insert(4, f"# Resolved from {chain}. A field marked \"from base\" keeps the base image's value.")
    print("\n".join(lines))
    return 0


# ---- build and check ---------------------------------------------------------------

def _load_and_build(args) -> tuple[Config, "object"]:
    cfg = load_config(args.config)
    data = load_data(args.registers)
    built = build(cfg, data)
    for w in built.warnings:
        warn(w)
    return cfg, built


def cmd_build(args) -> int:
    cfg, built = _load_and_build(args)
    paths = output_paths(cfg)
    contents = built.contents()
    for kind, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents[kind])
        print(f"wrote {path} ({len(contents[kind])} bytes)")
    return 0


def stale_outputs(cfg: Config, built) -> list[str]:
    contents = built.contents()
    stale = []
    for kind, path in output_paths(cfg).items():
        if not path.exists():
            stale.append(f"{path}: missing ({kind})")
        elif path.read_bytes() != contents[kind]:
            stale.append(f"{path}: stale, differs from a build of {cfg.path} ({kind})")
    return stale


def cmd_check(args) -> int:
    cfg, built = _load_and_build(args)
    stale = stale_outputs(cfg, built)
    for s in stale:
        print(s, file=sys.stderr)
    if not stale:
        print(f"{cfg.path}: outputs are current")
    return 1 if stale else 0


# ---- upload ------------------------------------------------------------------------

def cmd_upload(args) -> int:
    cfg, built = _load_and_build(args)
    stale = stale_outputs(cfg, built)
    if stale:
        for s in stale:
            print(s, file=sys.stderr)
        print(f"appconfig: run appconfig build {cfg.path} first; upload flashes the built header",
              file=sys.stderr)
        return 1
    p = upload.plan(output_paths(cfg)["header"], args.target, port=args.port,
                    compile_only=args.compile_only, monitor=args.monitor, no_led=args.no_led)
    if args.target == "eeprom" and not args.compile_only:
        warn("example-eeprom-auto-update writes the configuration EEPROM at power-up, without asking, "
             "when the region the controller boots differs from the image")
    for command in p.commands:
        print(f"appconfig: in {p.cwd}: {' '.join(command)}")
        print(f"appconfig: PLATFORMIO_BUILD_FLAGS={p.env['PLATFORMIO_BUILD_FLAGS']}", flush=True)
        code = subprocess.run(command, cwd=p.cwd, env=p.env, check=False).returncode
        if code != 0:
            print(f"appconfig: {command[0]} exited {code}", file=sys.stderr)
            return 1
    return 0


# ---- diff and show -----------------------------------------------------------------

def tool_defaults(data: regs.RegisterData) -> dict[tuple[str, str], int]:
    out = {}
    for r in json.loads(data.path.read_bytes())["registers"]:
        stack = list(r.get("fields", []))
        for f in stack:
            text = f.get("tool_default")
            if isinstance(text, str) and text.endswith("h"):
                try:
                    out[(r["offset"], f["key"])] = int(text[:-1], 16)
                except ValueError:
                    pass
    return out


def load_image(path: Path, data: regs.RegisterData, registers_path) -> AppConfigImage:
    """The parsed low region of a config (built in memory) or of an image file."""
    if path.suffix.lower() in (".yaml", ".yml"):
        built = build(load_config(path), data)
        for w in built.warnings:
            warn(w)
        return AppConfigImage(built.low_region)
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"{path}: cannot read: {e.strerror}") from e
    return AppConfigImage(low_region_of(raw, str(path)))


def describe_value(f: regs.Field, count: int) -> str:
    text = regs.format_value(f, count)
    return f"{text} ({f.values[count]})" if count in f.values else text


def cmd_diff(args) -> int:
    data = load_data(args.registers)
    a, b = (load_image(p, data, args.registers) for p in (args.a, args.b))
    lines = []
    if word(a.image, FIRMWARE_VERSION) != word(b.image, FIRMWARE_VERSION):
        lines.append(f"firmware: {word(a.image, FIRMWARE_VERSION):X}h -> {word(b.image, FIRMWARE_VERSION):X}h")
    if a.bin_table != b.bin_table:
        lines.append("bin table differs")
    ea = {r.address: r for r in a.every_device}
    eb = {r.address: r for r in b.every_device}
    for address in sorted(ea.keys() | eb.keys()):
        key = regs.register_key(address)
        ra, rb = ea.get(address), eb.get(address)
        if ra is None or rb is None:
            lines.append(f"{key} (every device): only in {args.b if ra is None else args.a}")
        elif ra.data != rb.data or ra.flags != rb.flags:
            lines.append(f"{key} (every device): {ra.data.hex(' ').upper()} -> {rb.data.hex(' ').upper()}")
    by_a = {(r.ports, r.address): r for r in a.records}
    by_b = {(r.ports, r.address): r for r in b.records}
    for ports, address in sorted(by_a.keys() | by_b.keys(), key=lambda k: (k[1], k[0])):
        key = regs.register_key(address)
        ra, rb = by_a.get((ports, address)), by_b.get((ports, address))
        register = data.registers.get(key)
        label = f"{key} {register.name}" if register else key
        if ports != DEFAULT_PORTS:
            label += f" (ports {ports:X}h)"
        if ra is None or rb is None:
            lines.append(f"{label}: only in {args.b if ra is None else args.a}")
            continue
        for what in ("offset", "flags"):
            if getattr(ra, what) != getattr(rb, what):
                lines.append(f"{label}: {what} {getattr(ra, what)} -> {getattr(rb, what)}")
        if ra.data == rb.data:
            continue
        va = vb = None
        if register is not None:
            va, vb = register.decode_part(ra.data, ra.offset), register.decode_part(rb.data, rb.offset)
        if not va or not vb:
            lines.append(f"{label}: {ra.data.hex(' ').upper()} -> {rb.data.hex(' ').upper()}")
            continue
        if len(ra.data) != len(rb.data):
            lines.append(f"{label}: {len(ra.data)} -> {len(rb.data)} bytes; the fields both hold:")
        for f in register.fields:
            if f.key in va and f.key in vb and va[f.key] != vb[f.key]:
                lines.append(f"{label}, {f.key} ({f.name}){' [locked]' if f.hidden else ''}: "
                             f"{describe_value(f, va[f.key])} -> {describe_value(f, vb[f.key])}")
    print("\n".join(lines) if lines else "no differences")
    return 0


def cmd_show(args) -> int:
    data = load_data(args.registers)
    image = load_image(args.file, data, args.registers)
    defaults = tool_defaults(data)
    cfg_base = None
    if args.file.suffix.lower() in (".yaml", ".yml"):
        cfg = load_config(args.file)
        base, owner = cfg.base_image()
        cfg_base = AppConfigImage(owner.resolve(base["path"]).read_bytes())
    extra_count = f", {len(image.every_device)} every-device records" if image.every_device else ""
    print(f"{args.file}: firmware {word(image.image, FIRMWARE_VERSION):X}h, {len(image.records)} records"
          f"{extra_count}")
    items = [(Record(DEFAULT_PORTS, r.address, 0, r.flags, r.data), " every device") for r in image.every_device]
    items += [(r, "") for r in image.records]
    for record, kind in items:
        key = regs.register_key(record.address)
        register = data.registers.get(key)
        head = f"{key} {register.name if register else '(not in the register data)'} [{len(record.data)} bytes]"
        extra = "" if (record.ports, record.offset, record.flags) == (DEFAULT_PORTS, 0, 0) or kind else \
            f" ports {record.ports:X}h offset {record.offset} flags {record.flags}"
        print(head + kind + extra)
        values = register.decode_part(record.data, record.offset) if register is not None else None
        if not values:
            print(f"  hex: {record.data.hex(' ').upper()}")
            continue
        base_rec = cfg_base.find(record.address) if cfg_base else None
        base_values = None
        if base_rec is not None:
            try:
                base_values = register.decode(base_rec.data)
            except regs.RegisterError:
                pass
        for f in register.fields:
            if f.key not in values:
                continue
            count = values[f.key]
            marks = []
            if f.hidden:
                marks.append("locked")
            if (key, f.key) in defaults and defaults[(key, f.key)] != count:
                marks.append(f"differs from tool_default {regs.format_value(f, defaults[(key, f.key)])}")
            if base_values is not None and f.key in base_values and base_values[f.key] != count:
                marks.append(f"changed from base {regs.format_value(f, base_values[f.key])}")
            tail = f"  [{'; '.join(marks)}]" if marks else ""
            print(f"  {f.key} = {describe_value(f, count)}{tail}")
            if f.subfields:
                try:
                    for s_key, s_val in regs.decode_subfields(f, count, record=values).items():
                        s = next(x for x in f.subfields if x.key == s_key)
                        print(f"      {s_key} = {describe_value(s, s_val)}")
                except regs.RegisterError:
                    pass
    return 0


# ---- entry point -------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="appconfig", description=__doc__.split("\n\n")[0])
    p.add_argument("--registers", type=Path, default=None,
                   help="register data JSON (default: the sibling device-register-mcp-server checkout)")
    sub = p.add_subparsers(dest="command", required=True)
    d = sub.add_parser("decompile", help="write a config from a low-region or full-flash image")
    d.add_argument("input", type=Path, help="low-region or full-flash image (.bin) to decompile")
    d.add_argument("-o", "--output", type=Path, required=True,
                   help="config file to write (.yaml); paths in it are relative to its folder, and its name "
                        "gives the title and the output file names")
    d.add_argument("--base", help="base path to write in the file, relative to the output "
                                  "(default: the input, for a low-region image)")
    d.add_argument("--project", help="TI project file (_raw.json) of the base, relative to the output; "
                                     "the config then also builds outputs.ti_project")
    d.add_argument("--extends", help="parent config, relative to the output; write only what differs from it")
    d.add_argument("--changes-only", action="store_true",
                   help="write only the records and fields that differ from the base")
    d.set_defaults(run=cmd_decompile)
    for name, run, help_ in (("build", cmd_build, "write the low region, full flash, header, and TI project file"),
                             ("check", cmd_check, "exit 1 if an output file is stale")):
        c = sub.add_parser(name, help=help_)
        c.add_argument("config", type=Path, help="config file (.yaml)")
        c.set_defaults(run=run)
    u = sub.add_parser("upload", help="flash the built image through an example sketch with PlatformIO")
    u.add_argument("config", type=Path, help="config file (.yaml) whose built header to flash")
    u.add_argument("--target", required=True, choices=sorted(upload.ENVIRONMENTS),
                   help="tps25751: load it into the controller (example-load-patch-bundle); "
                        "eeprom: write the configuration EEPROM at power-up (example-eeprom-auto-update)")
    u.add_argument("--port", help="upload port, and monitor port with --monitor (default: PlatformIO's choice)")
    u.add_argument("--monitor", action="store_true", help="open the serial monitor after the upload")
    u.add_argument("--no-led", action="store_true",
                   help="with --target eeprom: leave LED_BUILTIN alone; the serial log is the only status")
    u.add_argument("--compile-only", action="store_true", help="compile the sketch with the image; do not upload")
    u.set_defaults(run=cmd_upload)
    r = sub.add_parser("resolve", help="print a config with its chain applied, each field marked with its file")
    r.add_argument("config", type=Path, help="config file (.yaml)")
    r.set_defaults(run=cmd_resolve)
    df = sub.add_parser("diff", help="field-level differences between two configs or images")
    df.add_argument("a", type=Path, help="config (.yaml) or image (.bin) to compare from")
    df.add_argument("b", type=Path, help="config (.yaml) or image (.bin) to compare to")
    df.set_defaults(run=cmd_diff)
    s = sub.add_parser("show", help="decoded view of a config or image")
    s.add_argument("file", type=Path, help="config (.yaml) or image (.bin) to show")
    s.set_defaults(run=cmd_show)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    # --registers may come before the command only; copy it onto subcommand namespaces.
    try:
        return args.run(args)
    except (ConfigError, regs.RegisterError, ValueError, OSError) as e:
        text = e.strerror if isinstance(e, OSError) and e.strerror else str(e)
        print(f"appconfig: {text}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

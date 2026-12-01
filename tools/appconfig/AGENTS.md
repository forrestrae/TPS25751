# appconfig: agent guide

`tools/appconfig` builds a TPS25751 EEPROM image from YAML config files, byte for byte on
a TI export, and uploads it through the library's example sketches. `CLAUDE.md` is a
symlink to this file; edit `AGENTS.md`. The commands, the file format, and the reasons
are in [README.md](README.md) and ADR-017 in
[ARCHITECTURE.md](../../docs/engineering/ARCHITECTURE.md). This file holds the rules an
agent needs to use the tool safely.

## Running the tool

Run `uv run --locked appconfig <command>` from this directory. From anywhere else, add
`--project <path to tools/appconfig>`. The `--registers` option goes before the command.

| Command | Use |
|---|---|
| `build <config>` | Write the config's outputs |
| `check <config>` | Exit 1 when an output is missing or stale |
| `resolve <config>` | Print the whole configuration a chain builds, each field marked with its file |
| `diff <a> <b>` | Compare configs or images field by field |
| `show <file>` | Decode a config or an image |
| `decompile <bin> -o <yaml>` | Write a config from an image; `--extends` or `--changes-only` writes only differences |
| `upload <config> --target {eeprom,tps25751}` | Flash the built image through an example sketch |

Register and field definitions come only from the sibling `device-register-mcp-server`
checkout. Never write a field key, a bit range, or a value table from memory; take it from
`show`, `resolve`, or the register data.

## Rules for config files

- Change a configuration in its YAML file, then run `build` and `check`. Never edit a file
  under a config's `build/` folder; `build` writes it again.
- A config holds only what it changes. A root names its base image in `base`; any other
  config names its parent in `extends` and inherits `base`, `firmware`, and
  `register_data`, with `base` merged key by key. Run `resolve` to see the result, not
  the file alone.
- A `tool_hidden` field needs `{value, unlock}` with the reason for the change. Do not add
  an unlock reason the user did not give; ask for it.
- To make a variant from an existing image, use `decompile <bin> -o <yaml> --extends
  <parent.yaml>`, which writes only the differences and checks that the file rebuilds the
  image. Then add notes and the description by hand.
- A base must be a TI export. `build` refuses TI's firmware template
  (`TPS2X7XX_F809.11.66.bin`); name the template in `base.ti_firmware` instead.
- After a change, confirm the result: `check` exits 0, and `diff` between the old and new
  build shows only the intended fields.

## Actions that need the user's approval

- `upload` writes hardware. `--target eeprom` flashes a sketch that rewrites the EEPROM at
  power-up, without asking, when the booted region differs. Run it only when the user asks
  for that upload, and say which config and target first. `--compile-only` is safe.
- Writing, moving, or deleting files in `workspace/`. It is the user's board folder,
  outside this repository and not under its git. Read
  [workspace/AGENTS.md](workspace/AGENTS.md) first when the link exists.
- Downloading anything from TI. The firmware template came from TI's tool on the user's
  request.

## Changing the tool

- Code is in `src/tps25751_appconfig/`: `image.py` (block format), `registers.py` (fields,
  subfields, lock), `config.py` (chain and build), `project.py` (TI's `_raw.json`),
  `upload.py`, and `cli.py`.
- Run the tests with `uv run --locked pytest` here. The gate runs them on every branch.
  Tests that need the register data checkout or a linked `workspace` are skipped without
  them; with the workspace linked, each of its configs must build its outputs byte for
  byte.
- Check the schema with `uvx check-jsonschema --schemafile schema/appconfig.schema.json
  examples/*.yaml`; every file in `schema/bad/` must fail.
- Keep TI's files out of the repository. Tests build their images from the library's
  native fixture, `test/test_native/test_TPS25751AppConfigImage/AppConfigFixture.h`.
- `build` writes each header through `scripts/bin_to_header.py`, so its image checks
  apply. A change to that script changes every header; its tests are in `scripts/tests/`
  (scripts/AGENTS.md).

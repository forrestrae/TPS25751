# tps25751-appconfig

Builds the TPS25751 app config image, the block of the patch bundle that sets a board's
boot configuration, from a YAML file per board configuration. The file is the source of
truth: the tool writes the low-region image, the full-flash image, the C header, and
optionally TI's project file from it, byte for byte, on top of the base image that TI's
customization tool exported. It uploads the image to a board through the library's
example sketches. It
also decompiles an existing image into a file, shows and diffs configurations, and checks
that built outputs are current. The design and its reasons are in ADR-017 in
[ARCHITECTURE.md](../../docs/engineering/ARCHITECTURE.md).

The tool reads register and field definitions only from the merged register data of the
sibling `device-register-mcp-server` checkout, not from memory. Its schema checks the
shape of the config file; the tool checks names, keys, bit ranges, value tables, scale
limits, and locks against the data. The config records the data's sources and SHA-256,
and a build against different data prints a warning.

## The config file

A config is YAML, checked against `schema/appconfig.schema.json`. `examples/example.yaml`
shows the format on the library's native test image. It is not a board configuration, so
do not build an EEPROM image for hardware from it. Its top level holds the schema
version, the title, the device, the register data it was written against, the firmware
version, the base image, the outputs, and the registers. Paths in the file are relative
to the file.

A config holds only what it changes. A root names the base image in `base`, and its
`registers` change the base image's records. Any other config names its parent in
`extends`, inherits `base`, `firmware`, and `register_data`, and changes the parent's
records. The build starts from the base image and applies each file, root first:

- A field replaces the inherited value. A field given by subfields keeps the bits of the
  subfields it does not list.
- A `hex` record replaces the record's bytes.
- `null` drops the record.
- A record the image below does not hold lists every field of the register. It goes in
  address order among the others, where TI's tool puts it.

`base` is inherited key by key, so a child can give `base.project` alone, its own TI
project file, and inherit the image; `path` and `sha256` always come together. Each file
gives its own `title` and `outputs`. A variant of a board configuration is then
a short file:

```yaml
schema_version: 1
title: 4S_VAPCELL_F60_SLEEP1000
device: TPS25751
extends: 4S_VAPCELL_F60.yaml
outputs:
  low_region: build/4S_VAPCELL_F60_SLEEP1000_lowRegion.bin
  full_flash: build/4S_VAPCELL_F60_SLEEP1000_fullFlash.bin
  header: build/4S_VAPCELL_F60_SLEEP1000_patch_bundle.h
  ti_project: build/4S_VAPCELL_F60_SLEEP1000_raw.json
registers:
  70h:
    name: Sleep Control
    fields:
      sleepconfig_sleeptime_1_2: {value: 2h, note: "1000 ms sleep time for this variant."}
```

`appconfig resolve` prints the whole configuration a file builds, every record and field,
each marked with the file that set it.

A register is keyed by its offset in the data's hex form, such as `70h`. A record can be
given two ways: as `hex`, the raw bytes, or by `fields`, which lists the field values.
Fields are keyed by the data's `key`. A value takes one of three forms:

- A hex count in the data's form, such as `12Ch`.
- A quantity such as `3.00 A`, for a field whose scale has a unit. The unit must match
  the scale, and the value must be a whole number of steps within the field's limits.
- An object with `value` and optional `note` and `unlock` keys.

The tool writes a quantity for every field with a scale unit and hex for the others, with
the meaning from the data's value table in a trailing comment.

A field marked `tool_hidden` in the data keeps the value of the base image. Changing it,
in any file of the chain, needs an `unlock` reason beside the new value; without one the
build fails and names the file and the field.

## Commands

Run the commands from `tools/appconfig` with `uv run --locked appconfig`. Paths in angle
brackets are placeholders. The `--registers` option, when given, goes before the command.
Without it the tool uses the sibling register data.

Decompile a low-region image into a config. Without `--base`, the base path written in the
file is the input path, relative to the output file:

```bash
uv run --locked appconfig decompile <board>/base/F8091166_lowRegion.bin -o <board>/4S_VAPCELL_F60.yaml
```

Decompile a full-flash image. The file needs `--base`, the path of the low region to write
in the config, because a full-flash image does not name it:

```bash
uv run --locked appconfig decompile <board>/F8091166_fullFlash.bin -o <board>/4S_VAPCELL_F60.yaml --base base/F8091166_lowRegion.bin
```

Decompile a variant against a shared base. When the `--base` file exists, its records may
differ from the input's; its code patch, header, and bin table must match, and the config
records the base's SHA-256. A `tool_hidden` field that differs from the base stops the
decompile and names the field:

```bash
uv run --locked appconfig decompile <board>/4S_VAPCELL_F60_SLEEP1000_lowRegion.bin -o <board>/4S_VAPCELL_F60_SLEEP1000.yaml --base base/F8091166_lowRegion.bin
```

Decompile with TI's project file, the `_raw.json` of the same export. The config then
also builds `outputs.ti_project`, the project file with the config's records:

```bash
uv run --locked appconfig decompile <board>/base/F8091166_lowRegion.bin -o <board>/4S_VAPCELL_F60.yaml --project base/4S_VAPCELL_F60_TPS25751_F8091166_raw.json
```

Decompile only what differs. `--changes-only` writes the records and fields that differ
from the base, and `--extends` writes a config that changes the parent config named,
with only what differs from the parent's build:

```bash
uv run --locked appconfig decompile <board>/base/F8091166_lowRegion.bin -o <board>/4S_VAPCELL_F60.yaml --changes-only --project base/4S_VAPCELL_F60_TPS25751_F8091166_raw.json
```

```bash
uv run --locked appconfig decompile <board>/4S_VAPCELL_F60_SLEEP1000_lowRegion.bin -o <board>/4S_VAPCELL_F60_SLEEP1000.yaml --extends 4S_VAPCELL_F60.yaml
```

Print the whole configuration a config builds, with the file that set each field:

```bash
uv run --locked appconfig resolve <board>/4S_VAPCELL_F60_SLEEP1000.yaml
```

Build the outputs named in the config's `outputs` section:

```bash
uv run --locked appconfig build <board>/4S_VAPCELL_F60.yaml
```

Check that the outputs are current. The command exits 1 and names each missing or stale file:

```bash
uv run --locked appconfig check <board>/4S_VAPCELL_F60.yaml
```

Flash the built image with PlatformIO, from the library root. The config's outputs must be
current, so run `build` first. `--target tps25751` uploads `example-load-patch-bundle`,
which loads the image into the controller's RAM through Patch Burst Mode, for a board with
no configuration EEPROM and the controller in PTCH. `--target eeprom` uploads
`example-eeprom-auto-update`, which at power-up writes the image to the configuration
EEPROM, without asking, when the region the controller boots differs from it:

```bash
uv run --locked appconfig upload <board>/4S_VAPCELL_F60.yaml --target eeprom --monitor
```

The sketch reads the config's built header through the `TPS25751_PATCH_BUNDLE_HEADER`
macro, passed in `PLATFORMIO_BUILD_FLAGS`, so no library file is edited. `--port` names the
upload and monitor port, and `--compile-only` builds the sketch with the image and uploads
nothing. With `--target eeprom`, `--no-led` builds the sketch without its LED status
(`TPS25751_AUTO_UPDATE_NO_LED`), for a board that uses the pin; the serial log is then the
only status.

Compare two configs or images field by field, with the locked fields marked:

```bash
uv run --locked appconfig diff <board>/base/F8091166_lowRegion.bin <board>/4S_VAPCELL_F60.yaml
```

Show the decoded view of a config or image, with the values that differ from the tool
defaults or the base marked:

```bash
uv run --locked appconfig show <board>/4S_VAPCELL_F60.yaml
```

## TI's project file

TI's tool stores a configuration as a `_raw.json` project file: its questionnaire answers
and one `selected_ace` entry per register it reads back, with the same bytes as the
image's record. Load the built project file into TI's tool to finish a configuration
there, for example to export the VIF. The build copies the questionnaire and the entries
the config does not give from `base.project`. It stops with an error for a change the
project file cannot carry:

- A record of a register the tool derives and does not store, such as 95h, that differs
  from the base. TI's tool would derive the base's value again.
- A record the config drops.
- A changed ports, offset, or flags byte.

A project file that holds only the questionnaire, as TI's tool saves one before any
register is set, works too. The build then writes `selected_ace` itself: the tool's CONFIG
registers the register data does not hide, in address order, with zeros for a register
the image does not hold. That is TI's own list; for the 4S_VAPCELL_F60 exports the result
equals TI's project file byte for byte.

TI's tool takes the records as written. The project file built for
4S_VAPCELL_F60_SLEEP1000, which changes 70h, was loaded into TI's tool 2.0.2 and exported
again. The exported low region, full flash, and project file equal the build byte for
byte, and the exported VIF has the same content as the base export's.

## TI's firmware release

TI's tool builds every export from a firmware file in its `src/assets/fw-assets/` folder;
for the TPS25751 that is `TPS2X7XX_F809.11.66.bin`. Name it in `base.ti_firmware`, with its
SHA-256, and the build checks that the base's firmware version and code patch equal the
file's, so the configuration is known to run that release:

```yaml
base:
  path: base/F8091166_lowRegion.bin
  sha256: 18cc3352eb720c21a3f5a2c4e34c718436821df8b1d2f0f287f11af5766da98a
  ti_firmware:
    path: ../ti-base/TPS2X7XX_F809.11.66.bin
    sha256: dbf4a936f3e6835c165bf1f2a24bda589fc7b842296a0a68791844df546f469c
```

The file is not a base. Its app config block is TI's template, which the tool replaces
on every export: every-device records, most registers twice for port masks 0Fh and F0h,
records shorter than their register, and no bin table. `show` and `diff` read it, and
`diff` of the file against a config lists what the configuration changes from TI's
template. `build` and `decompile` refuse it.

Errors name the file, the register, and the field. Warnings, such as register data that
differs from the one a config was written against, go to standard error and do not change
the exit code.

## Board workspace

Keep the base image and one config per board configuration in the board's own repository,
with the built outputs next to them:

```
<board>/
  base/F8091166_lowRegion.bin    TI export, never edited
  base/<name>_raw.json           TI project file of the same export, never edited
../ti-base/TPS2X7XX_F809.11.66.bin  TI firmware release, for base.ti_firmware
  4S_VAPCELL_F60.yaml            one config per configuration
  4S_VAPCELL_F60_SLEEP1000.yaml
  build/                         written by build, compared by check
```

A change to a configuration is then a reviewed diff of its YAML file, with the reason
beside the change.

To run the commands and the tests against your own workspace, link it as `workspace` in
this directory. The link can point at a board folder or at a folder of board folders. Git
ignores the link:

```bash
ln -s <board or folder of boards> workspace
```

## Tests

```bash
uv run --locked pytest
```

The tests use the example config, the library's native test image, and the files in
`schema/bad/`, one invalid case per file. When `workspace` links to a board workspace,
each config there must build its outputs byte for byte. The tests that need the register
data checkout or a workspace are skipped when it is missing.

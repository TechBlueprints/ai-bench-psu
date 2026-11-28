# Driver `owon-scpi`

OWON SP/SPE/SPS-family SCPI over a USB serial line. Tested on one **Kiprim DC620S** (0–60 V,
0–20 A, 400 W), firmware **V2.3.0**, which speaks this dialect over a CH340 bridge (`1a86:7523`).
Other members of the family may answer differently: run `benchctl probe` first.

## Options (`[psu]`, or `[serial]` in a bench-psu 0.2/0.3 config)

| Key | Default | Meaning |
|---|---|---|
| `device` | `/dev/kiprim` | the tty, by the installer's udev link (from the USB port path) |
| `baud` | `115200` | |
| `reply_timeout` | `0.5` | seconds to wait for a query reply |
| `setter_error_window` | `0.15` | seconds to wait for a possible `ERR` after a setter |
| `lost_after` | `3` | consecutive timeouts before the link counts as lost |
| `expect_idn_prefix` | `KIPRIM,DC620S` | `*IDN?` must start with this, or nothing else is sent |
| `expect_serial` | `""` | when set, `*IDN?` must carry this serial number |

Capabilities: 60 V / 20 A, 10 mV / 1 mA steps, OVP up to 63 V and OCP up to 21 A (the factory
readback), a front-panel lock that cannot be read back, and the output cycle for current and
limit changes (safety rule 5 in the README).

## Transport

`TtyPort` opens the tty by path, takes an exclusive `flock` and `TIOCEXCL`, sets raw 115200 8N1,
and clears `TIOCEXCL` again before closing. `Transport` frames one `\n`-terminated command out
and at most one line back, flushes stale input before every command, treats `ERR` as an
exception, and declares the link lost after `lost_after` consecutive timeouts.

## Protocol (DC620S, firmware V2.3.0)

115200 8N1, commands end in `\n`, one-line replies. Setters answer nothing on success and `ERR`
on a rejected command.

| Command | Reply on V2.3.0 |
|---|---|
| `*IDN?` | `KIPRIM,DC620S,<serial>,FV:V2.3.0` |
| `OUTP?` | `ON` / `OFF` |
| `VOLT?` / `CURR?` | `13.800` / `4.000` |
| `VOLT:LIM?` / `CURR:LIM?` | `63.000` / `21.000` (factory) |
| `MEAS:VOLT?` / `MEAS:CURR?` / `MEAS:POW?` | `13.800` / `0.000` / `0.000` |
| `MEAS:ALL?` | `V,I` (two fields; some family firmware sends three, space-separated) |
| `MEAS:ALL:INFO?` | `V,I,P,<ovp>,<ocp>,<otp>,<mode>`, flags `ON`/`OFF`, mode 0 standby, 1 CV, 2 CC, 3 fault |
| `SYST:STAT?` | `ERR` |
| `VOLT`, `CURR`, `VOLT:LIM`, `CURR:LIM`, `OUTP ON\|OFF`, `SYST:LOCK ON\|OFF`, `SYST:REM`, `SYST:LOC` | silent on success, read back exactly (lock: no query exists, `SYST:LOCK?` → `ERR`) |
| `VOLT:LIM 63` | accepted (the manual says OVP 0–61 V) |

The driver polls with `MEAS:ALL:INFO?` + `OUTP?` and falls back to `MEAS:ALL?` (+ `MEAS:POW?`)
on firmware that answers `ERR` to it. The parsers accept two or three fields, comma- or
space-separated, `ON`/`OFF` or `1`/`0`, and a trailing unit letter.

## Quirks

- **OCP and `CURR:LIM`**: reported by the bench drivers for this family
  ([Wajalot/lab_Kiprim](https://github.com/Wajalot/lab_Kiprim),
  [kibarra-esp32](https://github.com/Wajalot/kibarra-esp32)) as one register whose write with
  current flowing near the new value trips OCP. Not reproduced on the DC620S with open terminals;
  untested with current flowing; hence the output cycle. `benchctl probe --level ocp_quirk`
  checks it on a resistive load.
- **No lock query**: `SYST:LOCK` writes cannot be verified on V2.3.0.
- **`*RST` is never sent.**

## References

- OWON SP/SPE/SPS SCPI programming manual
- [robbederks/owon-psu-control](https://github.com/robbederks/owon-psu-control) (MIT)
- [tiwut/Kiprim-DC310S-Power-Studio](https://github.com/tiwut/Kiprim-DC310S-Power-Studio) (MIT)
- [Wajalot/lab_Kiprim](https://github.com/Wajalot/lab_Kiprim)

No code was copied from these projects; they informed the command table and the quirk list.

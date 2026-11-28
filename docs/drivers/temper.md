# Driver `temper`

PCsensor-type **TEMPer** USB thermometers, read over Linux hidraw with the standard library. The
first target is a **TEMPer2**: one sensor inside the stick (room air) and one on a probe at the
end of a lead. Channels: `internal` and `probe`.

> **Status:** written from the protocol as the open-source readers document it. It has not yet
> read a stick of our own. Bring-up steps are at the end of this page; until then the tests use
> replies written by hand from the published layouts.

## Options (`[[sensor]]`)

| Key | Default | Meaning |
|---|---|---|
| `device` | `auto` | `auto`: the one TEMPer data interface found by USB id; or a path (`/dev/temper1`, `/dev/hidraw1`) |
| `interface` | `-1` | the USB interface number to use; `-1`: the one that is not a keyboard |
| `timeout` | `1.0` | seconds to wait for the first report of a reply |
| `firmware_retries` | `5` | tries at the firmware query until both of its reports arrive |

```toml
[[sensor]]
name = "temper"
driver = "temper"
interval = 1.0
channels = { internal = "air", probe = "pack" }
```

## Protocol facts used

- The sticks enumerate as USB HID with two interfaces: a **keyboard** (boot protocol 1) and a
  **vendor data** interface. Known ids: `3553:a001`, `413d:2107`, `1a86:e025`. The driver finds
  the data interface through `/sys/class/hidraw/*/device` (`HID_ID` in the HID device's
  `uevent`, `bInterfaceNumber` and `bInterfaceProtocol` on the USB interface above it) and
  never opens a keyboard interface.
- Commands are 8-byte output reports, written to the hidraw node as they are (the leading `01`
  is part of the command).
- `01 86 ff 01 00 00 00 00` asks for the **firmware name**: ASCII in two 8-byte input reports
  (e.g. `TEMPer2_V3.7`). A single report is a partial answer; ask again.
- `01 80 33 01 00 00 00 00` asks for a **reading**: one or two 8-byte reports.
- Temperatures are **signed 16-bit big-endian**; the raw value `4e 20` means "no sensor here"
  (e.g. no probe plugged in).

Layouts by firmware name prefix ([`LAYOUTS`](../../src/ai_bench_psu/drivers/sensor/temper.py)):

| Firmware | Internal | Probe | Scale | Reply |
|---|---|---|---|---|
| `TEMPer2_V3.7`, `TEMPer2_V3.9` | bytes 2–3 | bytes 10–11 (second report) | 1/100 °C | 16 bytes |
| `TEMPer2_M12_V1.3` | bytes 2–3 | bytes 4–5 | 1/256 °C | 8 bytes |

A firmware not in the table is refused as `unsupported firmware '<name>' (raw <hex>)`, never
guessed. A value outside −55…125 °C is reported as `None` (a decode that is wrong, not a
temperature), and so is `4e 20`; an interlock on that channel then trips as stale.

## Traps

- **Typing mode.** Some sticks have a mode (toggled with a button or a key sequence) in which
  they type readings as keystrokes. On a host with a console login those keystrokes land on the
  console. In that mode the stick presents only its keyboard interface; the driver refuses it
  (`the TEMPer shows only a keyboard interface: it is in its typing mode …`). To be checked on our
  stick: what that mode looks like in sysfs, and whether the keyboard interface also types in
  normal mode.
- **Another libusb user** (a vendor tool, `temper-python` with libusb) detaching the kernel
  driver makes the hidraw node disappear; the daemon reports the sensor `absent` and retries.
- **Two sticks**: `device = "auto"` refuses to pick; name the `/dev/temperN` link.

## udev

`install/70-bench-psu.rules.in` gives the data interface (interface `01` on `3553:a001` and
`413d:2107`; any interface on `1a86:e025`, not checked yet) to group `bench-psu`, mode 0660, with
a `/dev/temperN` link, and `bench-psud.service` allows `char-hidraw`.

## Bring-up on a real stick

1. Plug it in: `udevadm info /dev/hidraw*` shows `ID_VENDOR_ID`, `ID_MODEL_ID` and
   `ID_USB_INTERFACE_NUM` for each interface; `ls -l /dev/temper*` shows the link and group.
2. With the daemon stopped or the sensor not yet configured, capture the firmware name and a
   reply at room temperature and with the probe warmed in a hand.
3. Turn the capture into the fixture in `tests/test_temper.py` (replacing the hand-written
   samples), add the firmware to `LAYOUTS` if it is new, and correct this page.
4. Add the `[[sensor]]` table, restart `bench-psud`, and check `benchctl temps`.

## References

- [urwen/temper](https://github.com/urwen/temper) (MIT): the firmware query, the read command,
  the per-firmware offsets and scales, and the `4e 20` sentinel.
- Other open-source TEMPer readers (some GPL) describe the same commands.

No code was copied from these projects; the driver uses only the facts above.

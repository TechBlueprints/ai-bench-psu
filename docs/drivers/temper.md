# Driver `temper`

PCsensor-type **TEMPer** USB thermometers, read over Linux hidraw with the standard library. The
first target is a **TEMPer2**: one sensor inside the stick (room air) and one on a probe at the
end of a lead. Channels: `internal` and `probe`.

> **Status:** written from the protocol as the open-source readers document it, then checked on
> one real stick on 2026-11-30: a PCsensor TEMPer2, USB id `3553:a001`, firmware
> **`TEMPer2_V4.1`** (a firmware the references do not list). Its replies are the test fixture.
> Which of the two readings is the probe comes from the published layout and from the readings
> at rest (the stick next to a warm host read about 1 °C above the probe in room air); it has
> not yet been confirmed by warming the probe alone. The other layouts are still untested on
> hardware.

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
| `TEMPer2_V4.1` (read on hardware) | bytes 2–3 | bytes 10–11 (second report) | 1/100 °C | 16 bytes |
| `TEMPer2_M12_V1.3` | bytes 2–3 | bytes 4–5 | 1/256 °C | 8 bytes |

What the `TEMPer2_V4.1` stick sent (2026-11-30, about 23 °C):

```
firmware query  54454d506572325f 56342e3100000000   "TEMPer2_" "V4.1" (always both reports, 3 of 3 tries)
read query      808009344e200000 800108ca4e200000   internal 0x0934 = 23.56 °C, probe 0x08ca = 22.50 °C
```

Each report's bytes 4–5 are `4e 20` (no second sensor in that report). Over 2.5 minutes of reads
every 2 s, all 74 replies were complete; both channels move in steps of 1/16 °C (0.06 °C), sent
rounded to hundredths.

A firmware not in the table is refused as `unsupported firmware '<name>' (raw <hex>)`, never
guessed. A value outside −55…125 °C is reported as `None` (a decode that is wrong, not a
temperature), and so is `4e 20`; an interlock on that channel then trips as stale.

## Traps

- **Typing mode.** Some sticks have a mode (toggled with a button or a key sequence) in which
  they type readings as keystrokes. On a host with a console login those keystrokes land on the
  console. In that mode the stick presents only its keyboard interface; the driver refuses it
  (`the TEMPer shows only a keyboard interface: it is in its typing mode …`). On the
  `TEMPer2_V4.1` stick in normal mode the keyboard interface (interface `00`) sent no reports in
  5 s of listening, so it does not type. What typing mode looks like in sysfs is not checked yet.
- **Another libusb user** (a vendor tool, `temper-python` with libusb) detaching the kernel
  driver makes the hidraw node disappear; the daemon reports the sensor `absent` and retries.
- **Two sticks**: `device = "auto"` refuses to pick; name the `/dev/temperN` link.

## udev

`install/70-bench-psu.rules.in` gives the data interface (interface `01` on `3553:a001` and
`413d:2107`; any interface on `1a86:e025`, not checked yet) to group `bench-psu`, mode 0660, with
a `/dev/temperN` link, and `bench-psud.service` allows `char-hidraw`. Checked on `3553:a001`:
interface `01` became `/dev/hidraw1`, group `bench-psu`, mode 0660, link `/dev/temper1`; the
keyboard interface stayed `root`, mode 0600.

## Bring-up on a real stick

Done for the `TEMPer2_V4.1` stick on 2026-11-30, except the warmed-probe capture in step 2.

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

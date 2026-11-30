# SPDX-License-Identifier: Apache-2.0
"""``temper``: PCsensor-type TEMPer USB thermometers over Linux hidraw.

Written from the protocol as the open-source TEMPer readers document it (see
``docs/drivers/temper.md`` for the references); no code was taken from them.
A ``TEMPer2_V4.1`` stick has been read on real hardware; the other layouts are
from the references. The facts used:

* The sticks enumerate as USB HID, with a keyboard interface and a vendor
  data interface. Known ids: ``3553:a001``, ``413d:2107``, ``1a86:e025``.
* Commands are 8-byte output reports, written as-is to the data interface.
  ``01 86 ff 01 00 00 00 00`` asks for the firmware name, which comes back as
  ASCII in two 8-byte input reports. ``01 80 33 01 00 00 00 00`` asks for a
  reading, which comes back in one or two 8-byte reports.
* Temperatures are signed 16-bit big-endian; ``4e 20`` means no sensor there.
  Where they sit and their scale depend on the firmware, so the driver reads
  the firmware name first and picks a layout from :data:`LAYOUTS`. A firmware
  not in the table is refused with its name and raw reply, never guessed.

Some sticks also have a mode in which they type readings as keystrokes. In
that mode they show only a keyboard interface; on a host with a console login
the keystrokes would land on the console. The driver never uses a keyboard
interface and says so when that is all there is.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass

from ...model import Identity, ReplyTimeout, SensorDriver, TransportError, Unsupported
from ...transport import hidraw

KNOWN_IDS = ((0x3553, 0xA001), (0x413D, 0x2107), (0x1A86, 0xE025))
FIRMWARE_QUERY = bytes([0x01, 0x86, 0xFF, 0x01, 0x00, 0x00, 0x00, 0x00])
READ_QUERY = bytes([0x01, 0x80, 0x33, 0x01, 0x00, 0x00, 0x00, 0x00])
NO_SENSOR = 0x4E20
PLAUSIBLE_C = (-55.0, 125.0)  # outside this a decode is wrong, not a temperature


@dataclass(frozen=True)
class Layout:
    prefix: str  # firmware name prefix
    scale: float  # raw / scale = degrees C
    offsets: dict  # channel -> byte offset in the reply
    length: int  # bytes in a complete reply


LAYOUTS = (
    Layout("TEMPer2_V3.7", 100.0, {"internal": 2, "probe": 10}, 16),
    Layout("TEMPer2_V3.9", 100.0, {"internal": 2, "probe": 10}, 16),
    # Read from a real stick (3553:a001, 2026-11-30): two 8-byte reports,
    # 80 80 <internal> 4e 20 00 00 and 80 01 <probe> 4e 20 00 00, in hundredths.
    Layout("TEMPer2_V4.1", 100.0, {"internal": 2, "probe": 10}, 16),
    Layout("TEMPer2_M12_V1.3", 256.0, {"internal": 2, "probe": 4}, 8),
)
CHANNELS = ("internal", "probe")


def firmware_name(raw: bytes) -> str:
    return raw.decode("latin-1").replace("\x00", "").strip()


def layout_for(firmware: str) -> Layout | None:
    for layout in LAYOUTS:
        if firmware.startswith(layout.prefix):
            return layout
    return None


def decode(layout: Layout, data: bytes) -> dict[str, float | None]:
    """Degrees C per channel from one reply; None where there is no valid value."""
    out: dict[str, float | None] = {}
    for channel, offset in layout.offsets.items():
        if len(data) < offset + 2:
            out[channel] = None
            continue
        raw = struct.unpack_from(">h", data, offset)[0]
        if raw == NO_SENSOR:
            out[channel] = None
            continue
        value = round(raw / layout.scale, 2)
        out[channel] = value if PLAUSIBLE_C[0] <= value <= PLAUSIBLE_C[1] else None
    return out


class TemperDriver(SensorDriver):
    NAME = "temper"
    CHANNELS = CHANNELS
    OPTIONS = {
        "device": (str, "auto"),  # "auto": the one TEMPer data interface found by vid:pid; or a /dev path
        "interface": (int, -1),  # USB interface number; -1: the non-keyboard one
        "timeout": (float, 1.0),  # seconds to wait for the first report of a reply
        "firmware_retries": (int, 5),
    }

    def __init__(self, options: dict | None = None, port_factory=None, sysfs: str = hidraw.SYSFS_HIDRAW,
                 dev: str = "/dev"):
        super().__init__(options)
        self._port_factory = port_factory or (lambda path: hidraw.HidrawPort(path))
        self._sysfs, self._dev = sysfs, dev
        self.port = None
        self.node_path: str | None = None
        self.layout: Layout | None = None
        self.firmware: str | None = None
        self.last_raw: bytes | None = None

    # ---- finding the stick ---------------------------------------------------
    def _resolve(self) -> str:
        want_if = self.options["interface"]
        nodes = hidraw.find(KNOWN_IDS, self._sysfs, self._dev)
        device = self.options["device"]
        if device != "auto":
            path = os.path.realpath(device)
            for n in hidraw.list_nodes(self._sysfs, self._dev):
                if n.path == path and n.keyboard:
                    raise Unsupported(f"{device} is a keyboard interface; the driver uses only the "
                                      "data interface (see docs/drivers/temper.md)")
            return path
        if not nodes:
            raise TransportError("no TEMPer found (USB ids "
                                 + ", ".join(f"{v:04x}:{p:04x}" for v, p in KNOWN_IDS) + ")")
        data = [n for n in nodes if not n.keyboard and (want_if < 0 or n.interface == want_if)]
        if not data:
            raise Unsupported(
                "the TEMPer shows only a keyboard interface: it is in its typing mode, in which it "
                "types readings as keystrokes (onto the console of a host with a login there). "
                "Switch it back to its normal mode; this driver will not use that one")
        if len(data) > 1:
            raise TransportError(f"found {len(data)} TEMPer data interfaces "
                                 f"({', '.join(n.path for n in data)}); set device in the config")
        return data[0].path

    # ---- contract --------------------------------------------------------------
    def open(self) -> None:
        self.node_path = self._resolve()
        self.port = self._port_factory(self.node_path)

    def close(self) -> None:
        if self.port is not None:
            try:
                self.port.close()
            finally:
                self.port = None

    def _p(self):
        if self.port is None:
            raise TransportError("the TEMPer is not open")
        return self.port

    def identify(self) -> Identity:
        p = self._p()
        raw = b""
        for _ in range(max(1, self.options["firmware_retries"])):
            p.drain()
            p.write(FIRMWARE_QUERY)
            raw = p.read_reports(gap=0.2, first=self.options["timeout"])
            if len(raw) > 8:  # the name spans two reports; one alone is a partial answer
                break
        if not raw:
            raise ReplyTimeout("no answer to the firmware query")
        fw = firmware_name(raw)
        layout = layout_for(fw)
        if layout is None:
            raise Unsupported(f"unsupported firmware {fw!r} (raw {raw.hex()}); a capture of its "
                              "reply is needed to add its layout (docs/drivers/temper.md)")
        self.firmware, self.layout = fw, layout
        return Identity("TEMPer", fw.split("_", 1)[0], "", fw, raw.hex())

    def channels(self) -> list[str]:
        return list(self.layout.offsets) if self.layout else list(CHANNELS)

    def read(self) -> dict[str, float | None]:
        p = self._p()
        if self.layout is None:
            self.identify()
        p.drain()
        p.write(READ_QUERY)
        data = p.read_reports(gap=0.1, want=self.layout.length, first=self.options["timeout"])
        self.last_raw = data
        if len(data) < self.layout.length:
            raise ReplyTimeout(f"reading: {len(data)} of {self.layout.length} bytes ({data.hex() or 'nothing'})")
        return decode(self.layout, data)

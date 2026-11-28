# SPDX-License-Identifier: Apache-2.0
"""``sim-temp``: a simulated thermometer for tests and ``bench-psud --simulate``.

Its values are set from outside (``thermometer.values[channel] = 46.0``), it
can be unplugged (``absent = True``) or made to fail its reads
(``fail = True``), and it logs every read.
"""

from __future__ import annotations

import threading

from ...model import Identity, LinkLost, SensorDriver, TransportError


class SimThermometer:
    def __init__(self, values: dict | None = None, firmware: str = "SIMTEMP_V1.0"):
        self.values: dict = dict(values or {"internal": 21.0, "probe": 22.0})
        self.firmware = firmware
        self.absent = False
        self.fail = False
        self.reads = 0
        self.lock = threading.Lock()


_shared: SimThermometer | None = None
_shared_lock = threading.Lock()


def shared_thermometer() -> SimThermometer:
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = SimThermometer()
        return _shared


class SimTempDriver(SensorDriver):
    NAME = "sim-temp"
    OPTIONS = {"channels": (list, ["internal", "probe"])}

    @classmethod
    def channel_ids(cls, options: dict) -> tuple:
        return tuple(options.get("channels") or cls.OPTIONS["channels"][1])

    def __init__(self, options: dict | None = None, thermometer: SimThermometer | None = None):
        super().__init__(options)
        self.thermo = thermometer or shared_thermometer()
        self._open = False

    def open(self) -> None:
        if self.thermo.absent:
            raise TransportError("simulated thermometer is unplugged")
        self._open = True

    def close(self) -> None:
        self._open = False

    def identify(self) -> Identity:
        return Identity("sim", "thermometer", "SIM00001", self.thermo.firmware, self.thermo.firmware)

    def channels(self) -> list[str]:
        return list(self.options["channels"])

    def read(self) -> dict[str, float | None]:
        with self.thermo.lock:
            self.thermo.reads += 1
            if not self._open or self.thermo.absent or self.thermo.fail:
                raise LinkLost("simulated thermometer stopped answering")
            return {ch: self.thermo.values.get(ch) for ch in self.options["channels"]}
